// =============================================================================
// uart_rx.sv - 8N1 UART receiver (laptop -> FPGA), same baud as uart_tx.sv.
//
// rxd is synchronised with two flip-flops, the start bit is confirmed at its
// middle, then each data bit is sampled in the middle of its bit time.
// out_valid pulses for one clock with each received byte. frame_err pulses
// instead when the stop bit is not 1 (the byte is dropped).
// =============================================================================
`timescale 1ns / 1ps

module uart_rx #(
    parameter int CLKS_PER_BIT = 136
)(
    input  logic       clk,
    input  logic       rst,
    input  logic       rxd,
    output logic [7:0] out_data,
    output logic       out_valid,
    output logic       frame_err
);
    localparam int CW = $clog2(CLKS_PER_BIT);

    logic [2:0]    rx_s;                       // synchroniser, rx_s[2] is safe
    always_ff @(posedge clk) rx_s <= {rx_s[1:0], rxd};
    logic          r;
    assign r = rx_s[2];

    typedef enum logic [1:0] {R_IDLE, R_START, R_DATA, R_STOP} rstate_t;
    rstate_t       st;
    logic [CW-1:0] cnt;
    logic [2:0]    bitn;
    logic [7:0]    sh;

    always_ff @(posedge clk) begin
        if (rst) begin
            st <= R_IDLE; cnt <= '0; bitn <= '0; sh <= '0;
            out_data <= '0; out_valid <= 1'b0; frame_err <= 1'b0;
        end else begin
            out_valid <= 1'b0;
            frame_err <= 1'b0;
            case (st)
                R_IDLE: if (!r) begin                     // falling edge: start bit?
                    cnt <= '0;
                    st  <= R_START;
                end
                R_START: if (cnt == CW'(CLKS_PER_BIT / 2 - 1)) begin
                    cnt  <= '0;
                    bitn <= '0;
                    st   <= r ? R_IDLE : R_DATA;          // glitch -> back to idle
                end else cnt <= cnt + 1'b1;
                R_DATA: if (cnt == CW'(CLKS_PER_BIT - 1)) begin
                    cnt <= '0;
                    sh  <= {r, sh[7:1]};                  // LSB first
                    if (bitn == 3'd7) st <= R_STOP;
                    else              bitn <= bitn + 3'd1;
                end else cnt <= cnt + 1'b1;
                R_STOP: if (cnt == CW'(CLKS_PER_BIT - 1)) begin
                    st <= R_IDLE;
                    if (r) begin out_data <= sh; out_valid <= 1'b1; end
                    else   frame_err <= 1'b1;
                end else cnt <= cnt + 1'b1;
            endcase
        end
    end
endmodule
