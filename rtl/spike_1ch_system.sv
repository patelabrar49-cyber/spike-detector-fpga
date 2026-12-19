// =============================================================================
// spike_1ch_system.sv - everything except the clock input buffer.
//
//   block RAM recording --(24 kHz tick)--> spike_core --> tx_framer --> uart_tx --> USB-UART
//                                               |
//                                               +--> LEDs
//
// The recording and the trained settings can be replaced from the laptop
// (python/switch_dataset.py or the dashboard's dataset menu): see loader.sv.
//
// DIP switch SW13:
//   [3:0] threshold multiplier C from C_TABLE (all OFF = value chosen by train.py)
//   [7]   ON = also stream the raw samples to the laptop ("raw mode")
//   [6:4] unused
//
// LEDs: [0] heartbeat (1 Hz)   [1] detector armed      [2] raw mode
//       [3] overflow           [4] neuron A spike      [5] neuron B spike
//       [6] neuron C spike     [7] any spike detected
// =============================================================================
`timescale 1ns / 1ps

module spike_1ch_system #(
    parameter int    TICK_DIV     = 5208,        // 125 MHz / 5208 = 24,001.5 Hz
    parameter int    BAUD_DIV     = 136,         // 125 MHz / 136  = 919,118 baud (921,600 nominal)
    parameter int    STATUS_EVERY = 6000,        // 0.25 s
    parameter int    LED_HOLD     = 6_250_000,   // 50 ms LED flash
    parameter string MEMFILE      = "samples.mem"
)(
    input  logic       clk,
    input  logic       rst,         // synchronous, active-high
    input  logic [7:0] dip_sw,
    input  logic       uart_rxd,    // from the laptop (recording uploads)
    output logic       uart_txd,
    output logic [7:0] led
);
    `include "params.svh"

    // ---------------- DIP switches (2-flop synchroniser) ----------------
    logic [7:0] dip_m, dip_s;
    always_ff @(posedge clk) begin
        dip_m <= dip_sw;
        dip_s <= dip_m;
    end
    logic [7:0] c_q;
    logic       raw_en;
    assign raw_en = dip_s[7];

    // ---------------- laptop -> FPGA: uploads of recording + settings ----------------
    localparam int MAX_SAMPLES = 480000;       // 20 s at 24 kHz
    localparam int RAM_AW      = 19;

    logic [7:0]   rx_data;
    logic         rx_valid, rx_ferr;
    logic         ld_we, loading, restart;
    logic [RAM_AW-1:0] ld_addr;
    logic [15:0]  ld_din, ld_dout;
    logic [23:0]  rec_len;
    logic [2:0]   cfg_nk;
    logic [1:0]   cfg_cq_frac;
    logic [4:0]   cfg_psi_shift, cfg_w_vpp, cfg_w_width, cfg_w_psi;
    logic [63:0]  cfg_mu_vpp, cfg_mu_width, cfg_mu_psi;
    logic [127:0] cfg_c_table;
    logic         rep_valid, rep_taken;
    logic [135:0] rep_msg;

    uart_rx #(.CLKS_PER_BIT(BAUD_DIV)) u_rx (
        .clk(clk), .rst(rst), .rxd(uart_rxd),
        .out_data(rx_data), .out_valid(rx_valid), .frame_err(rx_ferr)
    );

    loader #(.AW(RAM_AW), .DEPTH(MAX_SAMPLES)) u_loader (
        .clk(clk), .rst(rst), .rx_data(rx_data), .rx_valid(rx_valid),
        .ram_we(ld_we), .ram_addr(ld_addr), .ram_din(ld_din), .ram_dout(ld_dout),
        .loading(loading), .restart(restart), .rec_len(rec_len),
        .cfg_nk(cfg_nk), .cfg_cq_frac(cfg_cq_frac), .cfg_psi_shift(cfg_psi_shift),
        .cfg_w_vpp(cfg_w_vpp), .cfg_w_width(cfg_w_width), .cfg_w_psi(cfg_w_psi),
        .cfg_mu_vpp(cfg_mu_vpp), .cfg_mu_width(cfg_mu_width), .cfg_mu_psi(cfg_mu_psi),
        .cfg_c_table(cfg_c_table),
        .rep_valid(rep_valid), .rep_msg(rep_msg), .rep_taken(rep_taken)
    );

    assign c_q = cfg_c_table[dip_s[3:0]*8 +: 8];

    // ---------------- 24 kHz sample tick ----------------
    localparam int TW = $clog2(TICK_DIV);
    logic [TW-1:0] tick_cnt;
    logic          tick;
    always_ff @(posedge clk) begin
        if (rst) begin
            tick_cnt <= '0;
            tick     <= 1'b0;
        end else begin
            tick <= (tick_cnt == TW'(TICK_DIV - 1));
            tick_cnt <= (tick_cnt == TW'(TICK_DIV - 1)) ? '0 : tick_cnt + 1'b1;
        end
    end

    // ---------------- replay the recording (loops forever) ----------------
    logic [RAM_AW-1:0] addr;
    logic [15:0]       rom_q;
    logic              smp_valid;
    logic [15:0]       smp_x;
    logic [23:0]       smp_idx, smp_next;

    sample_ram #(.DEPTH(MAX_SAMPLES), .AW(RAM_AW), .MEMFILE(MEMFILE)) u_ram (
        .clk(clk), .a_addr(addr), .a_dout(rom_q),
        .b_we(ld_we), .b_addr(ld_addr), .b_din(ld_din), .b_dout(ld_dout)
    );

    always_ff @(posedge clk) begin
        if (rst || restart) begin
            addr      <= '0;
            smp_valid <= 1'b0;
            smp_x     <= '0;
            smp_idx   <= '0;
            smp_next  <= '0;
        end else begin
            smp_valid <= 1'b0;
            if (tick && !loading) begin     // rom_q has been stable for thousands of clocks
                smp_valid <= 1'b1;
                smp_x     <= rom_q;
                smp_idx   <= smp_next;
                smp_next  <= smp_next + 24'd1;
                addr      <= (24'(addr) >= rec_len - 24'd1) ? '0 : addr + 1'b1;
            end
        end
    end

    // ---------------- detector ----------------
    logic               ev_valid, trig_pulse, armed;
    logic [63:0]        ev_data;
    logic signed [39:0] thr;

    spike_core u_core (
        .clk(clk), .rst(rst || loading),
        .in_valid(smp_valid), .in_x(signed'(smp_x)), .c_q(c_q),
        .cfg_cq_frac(cfg_cq_frac), .cfg_psi_shift(cfg_psi_shift),
        .cfg_w_vpp(cfg_w_vpp), .cfg_w_width(cfg_w_width), .cfg_w_psi(cfg_w_psi),
        .cfg_nk(cfg_nk), .cfg_mu_vpp(cfg_mu_vpp), .cfg_mu_width(cfg_mu_width),
        .cfg_mu_psi(cfg_mu_psi),
        .ev_valid(ev_valid), .ev_data(ev_data),
        .trig_pulse(trig_pulse), .armed(armed), .thr_out(thr)
    );

    // ---------------- UART link ----------------
    logic [7:0] tx_data;
    logic       tx_valid, tx_ready, ev_ovf, raw_ovf;

    tx_framer #(.STATUS_EVERY(STATUS_EVERY)) u_framer (
        .clk(clk), .rst(rst),
        .ev_valid(ev_valid), .ev_data(ev_data),
        .smp_valid(smp_valid), .smp_x(smp_x), .smp_idx(smp_idx), .raw_en(raw_en), .restart(restart),
        .armed(armed), .thr(thr), .c_q(c_q),
        .rep_valid(rep_valid), .rep_msg(rep_msg), .rep_taken(rep_taken),
        .tx_data(tx_data), .tx_valid(tx_valid), .tx_ready(tx_ready),
        .ev_ovf(ev_ovf), .raw_ovf(raw_ovf)
    );

    uart_tx #(.CLKS_PER_BIT(BAUD_DIV)) u_uart (
        .clk(clk), .rst(rst),
        .data(tx_data), .valid(tx_valid), .ready(tx_ready), .txd(uart_txd)
    );

    // ---------------- LEDs ----------------
    localparam int LW = $clog2(LED_HOLD + 1);
    logic [LW-1:0] hold [0:3];              // 0..2 = clusters, 3 = any spike
    logic [14:0]   hb_cnt;
    logic          hb;

    always_ff @(posedge clk) begin
        if (rst) begin
            for (int i = 0; i < 4; i++) hold[i] <= '0;
            hb_cnt <= '0;
            hb     <= 1'b0;
        end else begin
            for (int i = 0; i < 4; i++)
                if (hold[i] != '0) hold[i] <= hold[i] - 1'b1;
            if (ev_valid && ev_data[2:0] < 3'd3) hold[ev_data[1:0]] <= LW'(LED_HOLD);
            if (trig_pulse)                      hold[3]            <= LW'(LED_HOLD);
            if (smp_valid) begin
                if (hb_cnt == 15'd11999) begin hb_cnt <= '0; hb <= ~hb; end
                else hb_cnt <= hb_cnt + 15'd1;
            end
        end
    end

    assign led = {hold[3] != '0, hold[2] != '0, hold[1] != '0, hold[0] != '0,
                  ev_ovf | raw_ovf, raw_en, armed, hb};
endmodule
