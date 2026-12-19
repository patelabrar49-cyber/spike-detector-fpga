// =============================================================================
// spike_1ch_top.sv - ZCU102 top level for the single-channel spike detector.
//
// Board connections (see constraints/spike_1ch.xdc):
//   clk_p/clk_n  G21/F21  125 MHz differential system clock
//   rst          AM13     CPU_RESET pushbutton SW20 (restarts the replay)
//   dip_sw[7:0]  SW13     threshold select [3:0], raw mode [7]
//   uart_txd     F13      PL-side USB-UART (CP2108 channel 2, connector J83)
//   uart_rxd     E13      same USB-UART, laptop -> FPGA (recording uploads)
//   led[7:0]     DS38..DS44
// =============================================================================
`timescale 1ns / 1ps

module spike_1ch_top (
    input  logic       clk_p,
    input  logic       clk_n,
    input  logic       rst,
    input  logic [7:0] dip_sw,
    input  logic       uart_rxd,
    output logic       uart_txd,
    output logic [7:0] led
);
    logic clk;
    IBUFDS u_ibufds_clk (.O(clk), .I(clk_p), .IB(clk_n));

    // reset: synchronise the pushbutton, then hold for 16 clocks
    logic [1:0] rst_m;
    logic [3:0] rst_hold;
    logic       rst_s;
    always_ff @(posedge clk) begin
        rst_m <= {rst_m[0], rst};
        if (rst_m[1])               rst_hold <= '1;
        else if (rst_hold != 4'd0)  rst_hold <= rst_hold - 4'd1;
        rst_s <= rst_m[1] || (rst_hold != 4'd0);
    end

    spike_1ch_system u_sys (
        .clk(clk), .rst(rst_s),
        .dip_sw(dip_sw), .uart_rxd(uart_rxd), .uart_txd(uart_txd), .led(led)
    );
endmodule
