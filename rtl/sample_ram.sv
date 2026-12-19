// =============================================================================
// sample_ram.sv - the recording, in block RAM, now WRITABLE from the laptop.
//
// Port A (read only)  : replay at 24 kHz, read latency 2 clocks
// Port B (read/write) : loader.sv - writes uploaded samples, and reads them
//                       back to compute the check sum after an upload
//
// The contents at power-on still come from rtl/generated/samples.mem, so the
// board works straight after programming, with no upload needed.
// =============================================================================
`timescale 1ns / 1ps

module sample_ram #(
    parameter int    DEPTH   = 480000,
    parameter int    AW      = 19,
    parameter string MEMFILE = "samples.mem"
)(
    input  logic          clk,
    // port A: replay
    input  logic [AW-1:0] a_addr,
    output logic [15:0]   a_dout,
    // port B: loader
    input  logic          b_we,
    input  logic [AW-1:0] b_addr,
    input  logic [15:0]   b_din,
    output logic [15:0]   b_dout
);
    (* ram_style = "block" *) logic [15:0] mem [0:DEPTH-1];

    initial $readmemh(MEMFILE, mem);

    logic [15:0] a_q0, b_q0;

    always_ff @(posedge clk) begin           // port A
        a_q0   <= mem[a_addr];
        a_dout <= a_q0;
    end

    always_ff @(posedge clk) begin           // port B
        if (b_we) mem[b_addr] <= b_din;
        b_q0   <= mem[b_addr];
        b_dout <= b_q0;
    end
endmodule
