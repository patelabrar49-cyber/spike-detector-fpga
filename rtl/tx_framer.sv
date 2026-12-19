// =============================================================================
// tx_framer.sv - packs spike events, raw samples and status into UART messages.
//
// Every message ends with an 8-bit sum of all its earlier bytes, so the laptop
// can detect errors and re-synchronise (python/spike_model.py StreamParser).
//
//   0xA5 event  : A5 | 64-bit spike packet (MSB first)                 | sum  10 B
//   0xA6 raw    : A6 | index of first sample (24 b) | 16 samples x 16 b | sum  37 B
//   0xA7 status : A7 | sample index (24 b) | threshold (32 b, saturated)
//                    | C_q (8 b) | flags (8 b)                          | sum  11 B
//   flags: bit0 armed, bit1 raw mode, bit2 event FIFO overflowed,
//          bit3 raw block overflowed (both sticky until reset)
//
//   0xA8 report : upload / query report from loader.sv                  | sum  18 B
//
// Priority when the UART is free: report > raw block > status > event.
// Link budget at 921,600 baud (92,160 bytes/s): raw mode 55,500 B/s,
// events 10 B each (~600 B/s at 60 spikes/s), status 44 B/s.
// =============================================================================
`timescale 1ns / 1ps

module tx_framer #(
    parameter int STATUS_EVERY = 6000       // samples between status messages
)(
    input  logic               clk,
    input  logic               rst,
    // spike events
    input  logic               ev_valid,
    input  logic [63:0]        ev_data,
    // sample stream (every sample)
    input  logic               smp_valid,
    input  logic [15:0]        smp_x,
    input  logic [23:0]        smp_idx,
    input  logic               raw_en,
    input  logic               restart,     // replay restarted: drop part-filled raw block / status count
    // status
    input  logic               armed,
    input  logic signed [39:0] thr,
    input  logic [7:0]         c_q,
    // upload report from loader.sv (17 bytes, checksum added here)
    input  logic               rep_valid,
    input  logic [135:0]       rep_msg,
    output logic               rep_taken,
    // to uart_tx
    output logic [7:0]         tx_data,
    output logic               tx_valid,
    input  logic               tx_ready,
    output logic               ev_ovf,
    output logic               raw_ovf
);
    // ---------------- event FIFO (16 x 64 bit) ----------------
    logic [63:0] fifo [0:15];
    logic [4:0]  wp, rp;
    logic        fifo_empty, fifo_full, fifo_pop;

    assign fifo_empty = (wp == rp);
    assign fifo_full  = (wp[3:0] == rp[3:0]) && (wp[4] != rp[4]);

    always_ff @(posedge clk)
        if (ev_valid && !fifo_full) fifo[wp[3:0]] <= ev_data;

    always_ff @(posedge clk) begin
        if (rst) begin
            wp <= '0; rp <= '0; ev_ovf <= 1'b0;
        end else begin
            if (ev_valid) begin
                if (!fifo_full) wp <= wp + 5'd1;
                else            ev_ovf <= 1'b1;
            end
            if (fifo_pop) rp <= rp + 5'd1;
        end
    end

    // ---------------- raw sample blocks (double buffered) ----------------
    logic [255:0] raw_sh, raw_rdy_data;
    logic [23:0]  raw_idx0, raw_rdy_idx;
    logic [3:0]   raw_cnt;
    logic         raw_rdy, raw_take;

    always_ff @(posedge clk) begin
        if (rst) begin
            raw_sh <= '0; raw_rdy_data <= '0; raw_idx0 <= '0; raw_rdy_idx <= '0;
            raw_cnt <= '0; raw_rdy <= 1'b0; raw_ovf <= 1'b0;
        end else begin
            if (raw_take) raw_rdy <= 1'b0;
            if (!raw_en || restart) begin
                raw_cnt <= '0;
            end else if (smp_valid) begin
                raw_sh <= {raw_sh[239:0], smp_x};
                if (raw_cnt == 4'd0) raw_idx0 <= smp_idx;
                raw_cnt <= raw_cnt + 4'd1;
                if (raw_cnt == 4'd15) begin
                    raw_rdy_data <= {raw_sh[239:0], smp_x};
                    raw_rdy_idx  <= raw_idx0;
                    raw_rdy      <= 1'b1;
                    if (raw_rdy && !raw_take) raw_ovf <= 1'b1;
                end
            end
        end
    end

    // ---------------- status snapshot every STATUS_EVERY samples ----------------
    localparam int SW = $clog2(STATUS_EVERY);
    logic [SW-1:0] st_cnt;
    logic          st_pend, st_take;
    logic [79:0]   st_msg;
    logic [31:0]   thr_sat;

    assign thr_sat = thr[39] ? 32'd0 : (|thr[38:32] ? 32'hFFFF_FFFF : thr[31:0]);

    always_ff @(posedge clk) begin
        if (rst) begin
            st_cnt <= '0; st_pend <= 1'b0; st_msg <= '0;
        end else begin
            if (st_take) st_pend <= 1'b0;
            if (restart) st_cnt <= '0;
            else if (smp_valid) begin
                if (st_cnt == SW'(STATUS_EVERY - 1)) begin
                    st_cnt  <= '0;
                    st_pend <= 1'b1;
                    st_msg  <= {8'hA7, smp_idx, thr_sat, c_q,
                                4'd0, raw_ovf, ev_ovf, raw_en, armed};
                end else begin
                    st_cnt <= st_cnt + 1'b1;
                end
            end
        end
    end

    // ---------------- message sender ----------------
    typedef enum logic {F_IDLE, F_SEND} fstate_t;
    fstate_t       fstate;
    logic [295:0]  msg;          // byte 0 in msg[295:288]
    logic [5:0]    len, bcnt;    // len = bytes before the checksum
    logic [7:0]    sum;

    assign tx_valid = (fstate == F_SEND);
    assign tx_data  = (bcnt == len) ? sum : msg[295:288];

    always_comb begin
        raw_take  = 1'b0;
        st_take   = 1'b0;
        fifo_pop  = 1'b0;
        rep_taken = 1'b0;
        if (fstate == F_IDLE) begin
            if (rep_valid)        rep_taken = 1'b1;
            else if (raw_rdy)     raw_take = 1'b1;
            else if (st_pend)     st_take  = 1'b1;
            else if (!fifo_empty) fifo_pop = 1'b1;
        end
    end

    always_ff @(posedge clk) begin
        if (rst) begin
            fstate <= F_IDLE; msg <= '0; len <= '0; bcnt <= '0; sum <= '0;
        end else begin
            case (fstate)
                F_IDLE: begin
                    bcnt <= '0;
                    sum  <= '0;
                    if (rep_taken) begin
                        msg    <= {rep_msg, 160'd0};
                        len    <= 6'd17;
                        fstate <= F_SEND;
                    end else if (raw_take) begin
                        msg    <= {8'hA6, raw_rdy_idx, raw_rdy_data, 8'h00};
                        len    <= 6'd36;
                        fstate <= F_SEND;
                    end else if (st_take) begin
                        msg    <= {st_msg, 216'd0};
                        len    <= 6'd10;
                        fstate <= F_SEND;
                    end else if (fifo_pop) begin
                        msg    <= {8'hA5, fifo[rp[3:0]], 224'd0};
                        len    <= 6'd9;
                        fstate <= F_SEND;
                    end
                end
                F_SEND: if (tx_ready) begin
                    if (bcnt == len) begin
                        fstate <= F_IDLE;              // checksum byte sent
                    end else begin
                        sum  <= sum + msg[295:288];
                        msg  <= {msg[287:0], 8'h00};
                        bcnt <= bcnt + 6'd1;
                    end
                end
            endcase
        end
    end
endmodule
