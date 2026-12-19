// =============================================================================
// tb_system.sv - whole board design (ROM replay -> detector -> UART) with a
// UART receiver model. Dividers are scaled down so it runs quickly:
//   TICK_DIV 400 clocks per sample, BAUD_DIV 10 clocks per bit
//   (same bytes-per-sample budget as the board: 40 bit-times per sample here,
//    38 on the board).
// Raw mode is ON (DIP SW13[7]) so the heaviest traffic case is tested.
// Writes every received byte to uart_bytes.txt; python/check_uart.py then
// decodes it with the dashboard's own parser and checks every message.
// =============================================================================
`timescale 1ns / 1ps

module tb_system;
    localparam int TICK_DIV = 400;
    localparam int BAUD_DIV = 10;
    localparam int SAMPLES  = 60000;         // samples to run

    logic clk = 1'b0;
    always #4 clk = ~clk;

    logic       rst = 1'b1;
    logic [7:0] dip = 8'b1000_0000;           // raw mode on, C table entry 0
    logic       txd;
    logic [7:0] led;

    spike_1ch_system #(
        .TICK_DIV(TICK_DIV), .BAUD_DIV(BAUD_DIV),
        .STATUS_EVERY(600), .LED_HOLD(1000)
    ) dut (
        .clk(clk), .rst(rst), .dip_sw(dip), .uart_rxd(1'b1), .uart_txd(txd), .led(led)
    );

    // ---------------- UART receiver model ----------------
    int fd, nbytes = 0, framing_err = 0;
    initial begin
        fd = $fopen("uart_bytes.txt", "w");
        forever begin
            logic [7:0] b;
            @(negedge txd);                              // start bit
            repeat (BAUD_DIV / 2) @(posedge clk);        // middle of start bit
            for (int i = 0; i < 8; i++) begin
                repeat (BAUD_DIV) @(posedge clk);
                b[i] = txd;
            end
            repeat (BAUD_DIV) @(posedge clk);
            if (txd !== 1'b1) framing_err++;              // stop bit must be 1
            $fwrite(fd, "%02x\n", b);
            nbytes++;
        end
    end

    initial begin
        repeat (20) @(posedge clk);
        rst <= 1'b0;
        repeat (SAMPLES * TICK_DIV) @(posedge clk);
        repeat (200 * BAUD_DIV) @(posedge clk);
        $fclose(fd);
        $display("tb_system: %0d samples, %0d UART bytes, %0d framing errors, LEDs=%b",
                 SAMPLES, nbytes, framing_err, led);
        $finish;
    end
endmodule
