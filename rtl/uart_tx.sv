// =============================================================================
// uart_tx.sv - 8N1 UART transmitter with a valid/ready byte interface.
//
// A byte is taken when valid && ready are both high on a clock edge.
// CLKS_PER_BIT = 125e6 / 921600 = 135.6 -> 136  (actual 919,118 baud, -0.27 %,
// well inside the +-2 % a UART tolerates).
// =============================================================================
`timescale 1ns / 1ps

module uart_tx #(
    parameter int CLKS_PER_BIT = 136
)(
    input  logic       clk,
    input  logic       rst,
    input  logic [7:0] data,
    input  logic       valid,
    output logic       ready,
    output logic       txd
);
    localparam int CW = $clog2(CLKS_PER_BIT);

    logic [9:0]    sh;       // {stop, data[7:0], start}, sent LSB first
    logic [3:0]    bitn;
    logic [CW-1:0] cnt;
    logic          busy;

    assign ready = !busy;

    always_ff @(posedge clk) begin
        if (rst) begin
            busy <= 1'b0;
            sh   <= '1;
            bitn <= '0;
            cnt  <= '0;
            txd  <= 1'b1;
        end else begin
            txd <= busy ? sh[0] : 1'b1;
            if (!busy) begin
                if (valid) begin
                    sh   <= {1'b1, data, 1'b0};
                    busy <= 1'b1;
                    bitn <= '0;
                    cnt  <= '0;
                end
            end else if (cnt == CW'(CLKS_PER_BIT - 1)) begin
                cnt <= '0;
                sh  <= {1'b1, sh[9:1]};
                if (bitn == 4'd9) busy <= 1'b0;
                else              bitn <= bitn + 4'd1;
            end else begin
                cnt <= cnt + 1'b1;
            end
        end
    end
endmodule
