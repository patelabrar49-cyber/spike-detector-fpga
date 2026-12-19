// =============================================================================
// tb_upload.sv - whole board design + a laptop model that uploads a DIFFERENT
// recording through the UART receiver while the design is running.
//
//   1. runs the built-in recording for a while
//   2. drives upload_bytes.mem into uart_rxd (QUERY, BEGIN, PARAMS, one block
//      with a corrupted checksum, all blocks, END), exactly as datasets.py does
//   3. keeps running on the new recording
// Every byte the FPGA sends is written to uart_bytes_upload.txt; then
// python/check_upload.py checks the reports and every spike packet against
// the Python model of the NEW recording.
// Dividers scaled down: 400 clocks per sample, 10 clocks per UART bit.
// =============================================================================
`timescale 1ns / 1ps

module tb_upload;
    `include "tb_upload_params.svh"            // UP_BYTES, UP_AFTER
    localparam int TICK_DIV = 400;
    localparam int BAUD_DIV = 10;

    logic clk = 1'b0;
    always #4 clk = ~clk;

    logic       rst = 1'b1;
    logic [7:0] dip = 8'b0000_0000;            // events only, C table entry 0
    logic       rxd = 1'b1, txd;
    logic [7:0] led;

    spike_1ch_system #(
        .TICK_DIV(TICK_DIV), .BAUD_DIV(BAUD_DIV), .STATUS_EVERY(600), .LED_HOLD(1000)
    ) dut (
        .clk(clk), .rst(rst), .dip_sw(dip), .uart_rxd(rxd), .uart_txd(txd), .led(led)
    );

    // ---------------- receiver model (FPGA -> laptop) ----------------
    int fd, nbytes = 0, framing_err = 0;
    initial begin
        fd = $fopen("uart_bytes_upload.txt", "w");
        forever begin
            logic [7:0] b;
            @(negedge txd);
            repeat (BAUD_DIV / 2) @(posedge clk);
            for (int i = 0; i < 8; i++) begin
                repeat (BAUD_DIV) @(posedge clk);
                b[i] = txd;
            end
            repeat (BAUD_DIV) @(posedge clk);
            if (txd !== 1'b1) framing_err++;
            $fwrite(fd, "%02x\n", b);
            nbytes++;
        end
    end

    // ---------------- laptop model (laptop -> FPGA) ----------------
    logic [7:0] up [0:UP_BYTES-1];
    task automatic send_byte(input logic [7:0] b);
        rxd <= 1'b0;                                   // start
        repeat (BAUD_DIV) @(posedge clk);
        for (int i = 0; i < 8; i++) begin
            rxd <= b[i];
            repeat (BAUD_DIV) @(posedge clk);
        end
        rxd <= 1'b1;                                   // stop
        repeat (BAUD_DIV) @(posedge clk);
    endtask

    initial begin
        $readmemh("upload_bytes.mem", up);
        repeat (20) @(posedge clk);
        rst <= 1'b0;
        repeat (30000 * TICK_DIV) @(posedge clk);      // 30,000 samples of the built-in recording
        $display("tb_upload: sending %0d bytes to the FPGA ...", UP_BYTES);
        for (int i = 0; i < UP_BYTES; i++) begin
            send_byte(up[i]);
            if (i == 1) repeat (600000) @(posedge clk);  // QUERY sent: wait for the answer, as the laptop does
            if (i % 200000 == 0 && i > 0) $display("  ... %0d bytes", i);
        end
        repeat (UP_AFTER * TICK_DIV) @(posedge clk);   // run the new recording
        repeat (300 * BAUD_DIV) @(posedge clk);
        $fclose(fd);
        $display("tb_upload: done, %0d UART bytes back, %0d framing errors", nbytes, framing_err);
        $finish;
    end
endmodule
