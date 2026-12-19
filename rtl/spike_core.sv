// =============================================================================
// spike_core.sv - single-channel spike detector, feature extractor and
//                 nearest-centroid classifier.
//
// Golden model: python/spike_model.py  run_detector()  (bit-exact).
//
//   in_x --> [sample buffer 64] ---------------------------+
//        \                                                 |
//         -> [neo_detector] -> psi -> [adaptive threshold  |
//                                      + 1 ms lockout] --> trigger
//                                                          |
//            psi_max over psi[n .. n+POST-1] <-------------+
//                                                          v
//            [scan x[n-PRE .. n+POST-1]: max, min, positions]  (32 clocks)
//            features: Vpp = max-min, width = pos(min)-pos(max) (SIGNED: + peak
//            first, - trough first; this is what separates neurons whose
//            spikes are mirror images), psi10 = psi_max >> PSI_SHIFT
//                                                          v
//            [classifier: d_k = sum (f-mu)^2 << W, 4 clocks per cluster]
//                                                          v
//            ev_data = {chan, timestamp, Vpp, width, psi10, cluster}
//
// Timing: the threshold FSM needs 4 clocks per psi value and the scan +
// classifier about 50 clocks per spike. At 125 MHz and 24 kHz there are
// 5,208 clocks per sample, so the logic is idle >99% of the time.
// Requirement: in_valid must be at least 8 clocks apart.
// =============================================================================
`timescale 1ns / 1ps

module spike_core (
    input  logic               clk,
    input  logic               rst,          // synchronous, active-high
    input  logic               in_valid,
    input  logic signed [15:0] in_x,
    input  logic [7:0]         c_q,          // threshold multiplier C = c_q / 2^cfg_cq_frac
    // per-recording settings (from train.py; loaded by the laptop, see loader.sv)
    input  logic [1:0]         cfg_cq_frac,  // fractional bits of c_q
    input  logic [4:0]         cfg_psi_shift,// psi10 = psi_max >> cfg_psi_shift
    input  logic [4:0]         cfg_w_vpp,    // classifier weights = 2^w
    input  logic [4:0]         cfg_w_width,
    input  logic [4:0]         cfg_w_psi,
    input  logic [2:0]         cfg_nk,       // number of clusters, 1..4
    input  logic [63:0]        cfg_mu_vpp,   // 4 x 16-bit centres, cluster k in [k*16 +: 16]
    input  logic [63:0]        cfg_mu_width, //   (signed)
    input  logic [63:0]        cfg_mu_psi,

    output logic               ev_valid,     // one-clock pulse per spike
    output logic [63:0]        ev_data,
    output logic               trig_pulse,   // one clock at the moment of detection
    output logic               armed,        // warm-up finished
    output logic signed [39:0] thr_out       // current threshold (psi units)
);
    `include "params.svh"

    localparam int PW = 33;                  // psi width
    localparam int AW = PW + K_MEAN;         // running-mean accumulator width

    // -------------------------------------------------------------------------
    // 1. circular buffer of the last 64 samples (LUT RAM)
    // -------------------------------------------------------------------------
    logic signed [15:0] sbuf [0:63];
    logic [23:0]        m_cnt;               // index of the next sample written

    always_ff @(posedge clk)
        if (in_valid) sbuf[m_cnt[5:0]] <= in_x;

    always_ff @(posedge clk)
        if (rst)           m_cnt <= '0;
        else if (in_valid) m_cnt <= m_cnt + 24'd1;

    // -------------------------------------------------------------------------
    // 2. NEO energy (existing, verified module)
    // -------------------------------------------------------------------------
    logic                 psi_valid;
    logic signed [PW-1:0] psi;
    logic                 unused_flag;

    neo_detector #(.XW(16), .PW(PW)) u_neo (
        .clk(clk), .rst(rst),
        .in_valid(in_valid), .in_x(in_x),
        .thresh('0),
        .out_valid(psi_valid), .out_psi(psi), .out_flag(unused_flag)
    );

    // -------------------------------------------------------------------------
    // 3. adaptive threshold + refractory lockout (4-state FSM per psi value)
    // -------------------------------------------------------------------------
    typedef enum logic [1:0] {T_IDLE, T_MUL, T_THR, T_DEC} tstate_t;
    tstate_t tstate;

    logic signed [AW-1:0]   acc;             // mean = acc >>> K_MEAN
    logic signed [PW-1:0]   mean_r, psi_r;
    logic signed [PW+8:0]   prod_r;          // 33 x 9 bit product
    logic signed [39:0]     thr_r;
    logic [23:0]            n_cnt, n_r;      // psi index (first psi is n = 1)
    logic [4:0]             lock;
    logic [14:0]            warm_cnt;

    // decision for the current psi (used in state T_DEC)
    logic                   armed_now, trig_now;
    logic signed [PW-1:0]   psi_pos;
    logic signed [39:0]     psi_u;

    assign armed_now = (warm_cnt == 15'(WARM));
    assign trig_now  = armed_now && (lock == 5'd0) && (40'(psi_r) > thr_r);
    assign psi_pos   = psi_r[PW-1] ? '0 : psi_r;                          // max(psi, 0)
    assign psi_u     = (armed_now && (40'(psi_pos) > thr_r)) ? thr_r : 40'(psi_pos);

    logic                   dec_valid, dec_trig;
    logic [23:0]            dec_n;
    logic signed [PW-1:0]   dec_psi;

    always_ff @(posedge clk) begin
        if (rst) begin
            tstate    <= T_IDLE;
            acc       <= '0;
            mean_r    <= '0;
            psi_r     <= '0;
            prod_r    <= '0;
            thr_r     <= '0;
            n_cnt     <= 24'd1;
            n_r       <= '0;
            lock      <= '0;
            warm_cnt  <= '0;
            dec_valid <= 1'b0;
            dec_trig  <= 1'b0;
            dec_n     <= '0;
            dec_psi   <= '0;
        end else begin
            dec_valid <= 1'b0;
            case (tstate)
                T_IDLE: if (psi_valid) begin
                    psi_r  <= psi;
                    n_r    <= n_cnt;
                    n_cnt  <= n_cnt + 24'd1;
                    mean_r <= PW'(acc >>> K_MEAN);
                    tstate <= T_MUL;
                end
                T_MUL: begin
                    prod_r <= mean_r * $signed({1'b0, c_q});
                    tstate <= T_THR;
                end
                T_THR: begin
                    thr_r  <= 40'(prod_r >>> cfg_cq_frac);
                    tstate <= T_DEC;
                end
                T_DEC: begin
                    if (lock == 5'd0)                      // mean frozen during lockout
                        acc <= acc + AW'(psi_u) - (acc >>> K_MEAN);
                    if (trig_now)          lock <= 5'(LOCK);
                    else if (lock != 5'd0) lock <= lock - 5'd1;
                    if (!armed_now)        warm_cnt <= warm_cnt + 15'd1;
                    dec_valid <= 1'b1;
                    dec_trig  <= trig_now;
                    dec_n     <= n_r;
                    dec_psi   <= psi_r;
                    tstate    <= T_IDLE;
                end
            endcase
        end
    end

    assign trig_pulse = dec_valid & dec_trig;
    assign armed      = armed_now;
    assign thr_out    = thr_r;

    // -------------------------------------------------------------------------
    // 4. capture: psi_max over psi[n_t .. n_t+POST-1]
    // -------------------------------------------------------------------------
    logic                 cap_active, scan_go;
    logic [23:0]          cap_n, scan_n;
    logic signed [PW-1:0] cap_pmax, scan_pmax, pmax_next;

    assign pmax_next = (dec_psi > cap_pmax) ? dec_psi : cap_pmax;

    always_ff @(posedge clk) begin
        if (rst) begin
            cap_active <= 1'b0;
            cap_n      <= '0;
            cap_pmax   <= '0;
            scan_go    <= 1'b0;
            scan_n     <= '0;
            scan_pmax  <= '0;
        end else begin
            scan_go <= 1'b0;
            if (dec_valid) begin
                if (dec_trig) begin
                    cap_active <= 1'b1;
                    cap_n      <= dec_n;
                    cap_pmax   <= dec_psi;
                end else if (cap_active) begin
                    cap_pmax <= pmax_next;
                    if (dec_n == cap_n + 24'(POST - 1)) begin   // window complete
                        cap_active <= 1'b0;
                        scan_go    <= 1'b1;
                        scan_n     <= cap_n;
                        scan_pmax  <= pmax_next;
                    end
                end
            end
        end
    end

    // -------------------------------------------------------------------------
    // 5. feature scan + 6. classifier (sequential FSM)
    // -------------------------------------------------------------------------
    typedef enum logic [3:0] {S_IDLE, S_SCAN, S_FEAT, S_CL0, S_CL1, S_CL2, S_CL2B, S_CL3, S_OUT} sstate_t;
    sstate_t sstate;

    logic [4:0]          si;                 // window position 0..31
    logic [23:0]         base;               // n_t - PRE
    logic signed [15:0]  sval, vmax, vmin;
    logic [4:0]          imax, imin;
    logic [15:0]         vpp;
    logic signed [5:0]   width;              // pos(min) - pos(max), -31..+31
    logic [9:0]          psi10;
    logic signed [PW-1:0] psi_sh;

    logic [1:0]          k, bestk;
    logic signed [17:0]  dv, dw, dp;
    logic [35:0]         sqv, sqw, sqp;
    logic [63:0]         dsum, best, shv, shw, shp;

    logic [5:0]          raddr;
    assign raddr  = 6'(base + 24'(si));
    assign sval   = sbuf[raddr];             // asynchronous LUT-RAM read
    assign psi_sh = scan_pmax >>> cfg_psi_shift;

    always_ff @(posedge clk) begin
        if (rst) begin
            sstate   <= S_IDLE;
            ev_valid <= 1'b0;
            ev_data  <= '0;
            si <= '0; base <= '0; vmax <= '0; vmin <= '0; imax <= '0; imin <= '0;
            vpp <= '0; width <= '0; psi10 <= '0;
            k <= '0; bestk <= '0; dv <= '0; dw <= '0; dp <= '0;
            sqv <= '0; sqw <= '0; sqp <= '0; dsum <= '0; best <= '0;
            shv <= '0; shw <= '0; shp <= '0;
        end else begin
            ev_valid <= 1'b0;
            case (sstate)
                S_IDLE: if (scan_go) begin
                    base   <= scan_n - 24'(PRE);
                    si     <= '0;
                    sstate <= S_SCAN;
                end
                S_SCAN: begin
                    if (si == 5'd0) begin
                        vmax <= sval; imax <= '0;
                        vmin <= sval; imin <= '0;
                    end else begin
                        if (sval > vmax) begin vmax <= sval; imax <= si; end
                        if (sval < vmin) begin vmin <= sval; imin <= si; end
                    end
                    si <= si + 5'd1;
                    if (si == 5'd31) sstate <= S_FEAT;
                end
                S_FEAT: begin
                    vpp    <= 16'(17'(vmax) - 17'(vmin));
                    width  <= 6'($signed({1'b0, imin}) - $signed({1'b0, imax}));
                    psi10  <= (psi_sh > 33'sd1023) ? 10'd1023 : 10'(psi_sh);
                    k      <= '0;
                    sstate <= S_CL0;
                end
                S_CL0: begin                                       // differences
                    dv <= $signed({2'b00, vpp})         - $signed({2'b00, cfg_mu_vpp[k*16 +: 16]});
                    dw <= $signed({{12{width[5]}}, width}) - $signed({{2{cfg_mu_width[k*16 + 15]}}, cfg_mu_width[k*16 +: 16]});
                    dp <= $signed({8'd0, psi10})        - $signed({2'b00, cfg_mu_psi[k*16 +: 16]});
                    sstate <= S_CL1;
                end
                S_CL1: begin                                       // squares (DSP)
                    sqv <= 36'(dv * dv);
                    sqw <= 36'(dw * dw);
                    sqp <= 36'(dp * dp);
                    sstate <= S_CL2;
                end
                S_CL2: begin                                       // weights (shifts)
                    shv <= 64'(sqv) << cfg_w_vpp;
                    shw <= 64'(sqw) << cfg_w_width;
                    shp <= 64'(sqp) << cfg_w_psi;
                    sstate <= S_CL2B;
                end
                S_CL2B: begin                                      // weighted sum
                    dsum <= shv + shw + shp;
                    sstate <= S_CL3;
                end
                S_CL3: begin                                       // keep the nearest
                    if (k == 2'd0 || dsum < best) begin
                        best  <= dsum;
                        bestk <= k;
                    end
                    if ({1'b0, k} == cfg_nk - 3'd1) sstate <= S_OUT;
                    else begin
                        k      <= k + 2'd1;
                        sstate <= S_CL0;
                    end
                end
                S_OUT: begin
                    ev_valid <= 1'b1;
                    ev_data  <= {5'd0, scan_n, vpp, width, psi10, 1'b0, bestk};
                    sstate   <= S_IDLE;
                end
                default: sstate <= S_IDLE;
            endcase
        end
    end

endmodule
