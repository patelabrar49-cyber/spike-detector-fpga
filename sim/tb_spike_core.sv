// =============================================================================
// tb_spike_core.sv - self-checking testbench: RTL vs Python golden model.
//
// Feeds the same samples the board replays (samples.mem, looped) into
// spike_core and compares every 64-bit spike packet with
// expected_events.mem written by python/train.py.
// Prints  "PASS: N of N spike packets bit-exact"  or the first mismatches.
// Also writes rtl_events.txt (one packet per line) for python/evaluate.py.
// =============================================================================
`timescale 1ns / 1ps

module tb_spike_core;
    `include "params.svh"
    `include "tb_params.svh"

    localparam int GAP = 16;                 // clocks between samples (board: 5208)
    localparam int NEXP = (TB_NUM_EXPECTED > 0) ? TB_NUM_EXPECTED : 1;

    logic clk = 1'b0;
    always #4 clk = ~clk;                    // 125 MHz

    logic               rst = 1'b1;
    logic               in_valid = 1'b0;
    logic signed [15:0] in_x = '0;
    logic               ev_valid, trig_pulse, armed;
    logic [63:0]        ev_data;
    logic signed [39:0] thr;

    logic [15:0] rom  [0:NUM_SAMPLES-1];
    logic [63:0] expv [0:NEXP-1];

    spike_core dut (
        .clk(clk), .rst(rst), .in_valid(in_valid), .in_x(in_x), .c_q(TB_C_Q),
        .cfg_cq_frac(2'(CQ_FRAC)), .cfg_psi_shift(5'(PSI_SHIFT)),
        .cfg_w_vpp(5'(W_VPP)), .cfg_w_width(5'(W_WIDTH)), .cfg_w_psi(5'(W_PSI)),
        .cfg_nk(3'(NK)), .cfg_mu_vpp(MU_VPP), .cfg_mu_width(MU_WIDTH), .cfg_mu_psi(MU_PSI),
        .ev_valid(ev_valid), .ev_data(ev_data), .trig_pulse(trig_pulse),
        .armed(armed), .thr_out(thr)
    );

    int got = 0, bad = 0, fd;

    always @(posedge clk) begin
        if (ev_valid) begin
            $fwrite(fd, "%016x\n", ev_data);
            if (got >= TB_NUM_EXPECTED) begin
                bad++;
                if (bad <= 10) $display("EXTRA packet #%0d: %016x", got, ev_data);
            end else if (ev_data !== expv[got]) begin
                bad++;
                if (bad <= 10)
                    $display("MISMATCH packet #%0d: rtl=%016x python=%016x", got, ev_data, expv[got]);
            end
            got++;
        end
    end

    initial begin
        $readmemh("samples.mem", rom);
        $readmemh("expected_events.mem", expv);
        fd = $fopen("rtl_events.txt", "w");
        $display("tb_spike_core: %0d samples (%0d stored, looped), C_q=%0d, expecting %0d packets",
                 TB_NUM_SAMPLES, NUM_SAMPLES, TB_C_Q, TB_NUM_EXPECTED);
        repeat (5) @(posedge clk);
        rst <= 1'b0;
        for (int m = 0; m < TB_NUM_SAMPLES; m++) begin
            @(posedge clk);
            in_valid <= 1'b1;
            in_x     <= signed'(rom[m % NUM_SAMPLES]);
            @(posedge clk);
            in_valid <= 1'b0;
            repeat (GAP - 2) @(posedge clk);
            if (m % 100000 == 0 && m > 0) $display("  ... %0d samples, %0d packets", m, got);
        end
        repeat (200) @(posedge clk);
        $fclose(fd);
        if (got == TB_NUM_EXPECTED && bad == 0)
            $display("PASS: %0d of %0d spike packets bit-exact with the Python model", got, TB_NUM_EXPECTED);
        else
            $display("FAIL: got %0d packets, expected %0d, %0d errors", got, TB_NUM_EXPECTED, bad);
        $finish;
    end
endmodule
