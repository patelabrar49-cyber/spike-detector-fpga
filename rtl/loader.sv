// =============================================================================
// loader.sv - lets the laptop replace the recording and the trained settings
//             over the USB-UART, so a new dataset needs no new bitstream.
//
// Laptop -> FPGA messages (every message ends with an 8-bit sum of its bytes,
// exactly like the FPGA -> laptop messages; a bad sum drops the message):
//
//   C0 BEGIN  : C0 | length (24 b)                                   | sum   5 B
//               stops the detector and the replay, clears the counters
//   C1 DATA   : C1 | start address (24 b) | 32 samples x 16 b        | sum  69 B
//   C2 PARAMS : C2 | nk | cq_frac | psi_shift | w_vpp | w_width | w_psi
//                  | 4 clusters x (Vpp, width, psi) x 16 b
//                  | C table 16 x 8 b | tag (32 b)                    | sum  52 B
//   C3 END    : C3                                                    | sum   2 B
//               adds up the recording in RAM, sends a report, then
//               restarts the replay from sample 0 with the new data
//   C4 QUERY  : C4                                                    | sum   2 B
//               sends a report without changing anything
//
// FPGA -> laptop report (sent by tx_framer.sv):
//   A8 REPORT : A8 | tag (32 b) | length (24 b) | good blocks (16 b)
//                  | bad blocks (16 b) | sum of all samples (32 b) | flags | sum  18 B
//   flags: bit0 = loading (detector stopped), bit1 = report after END
//
// The sum of all samples lets the laptop prove the whole upload arrived
// exactly; the tag says which recording is on the board.
// =============================================================================
`timescale 1ns / 1ps

module loader #(
    parameter int AW      = 19,
    parameter int DEPTH   = 480000,
    parameter int TIMEOUT = 1_000_000          // clocks of silence that abandon a message
)(
    input  logic          clk,
    input  logic          rst,
    // from uart_rx
    input  logic [7:0]    rx_data,
    input  logic          rx_valid,
    // to sample_ram port B
    output logic          ram_we,
    output logic [AW-1:0] ram_addr,
    output logic [15:0]   ram_din,
    input  logic [15:0]   ram_dout,
    // state
    output logic          loading,           // hold detector and replay
    output logic          restart,           // one clock: restart replay at 0
    output logic [23:0]   rec_len,           // samples in the recording
    // settings for spike_core / system
    output logic [2:0]    cfg_nk,
    output logic [1:0]    cfg_cq_frac,
    output logic [4:0]    cfg_psi_shift,
    output logic [4:0]    cfg_w_vpp,
    output logic [4:0]    cfg_w_width,
    output logic [4:0]    cfg_w_psi,
    output logic [63:0]   cfg_mu_vpp,
    output logic [63:0]   cfg_mu_width,
    output logic [63:0]   cfg_mu_psi,
    output logic [127:0]  cfg_c_table,
    // report to tx_framer
    output logic          rep_valid,
    output logic [135:0]  rep_msg,           // 17 bytes, checksum added by the framer
    input  logic          rep_taken
);
    `include "params.svh"

    // ---------------- message parser ----------------
    logic [7:0]  mbuf [0:67];                // payload bytes after the header
    logic [7:0]  hdr;
    logic [6:0]  need, got;                  // payload bytes incl. checksum
    logic [7:0]  sum;
    logic        in_msg;
    logic [19:0] quiet;

    logic        msg_ok;                     // one clock: complete, good message
    logic        msg_bad;

    function automatic logic [6:0] payload_len(input logic [7:0] h);
        case (h)
            8'hC0:   return 7'd4;            // 3 + sum
            8'hC1:   return 7'd68;           // 3 + 64 + sum
            8'hC2:   return 7'd51;           // 6 + 24 + 16 + 4 + sum
            8'hC3:   return 7'd1;
            8'hC4:   return 7'd1;
            default: return 7'd0;
        endcase
    endfunction

    always_ff @(posedge clk) begin
        if (rst) begin
            in_msg <= 1'b0; hdr <= '0; need <= '0; got <= '0; sum <= '0; quiet <= '0;
            msg_ok <= 1'b0; msg_bad <= 1'b0;
        end else begin
            msg_ok  <= 1'b0;
            msg_bad <= 1'b0;
            if (rx_valid) quiet <= '0;
            else if (in_msg && quiet != 20'(TIMEOUT)) quiet <= quiet + 1'b1;

            if (in_msg && quiet == 20'(TIMEOUT)) begin
                in_msg <= 1'b0;                       // laptop went silent mid-message
            end else if (rx_valid) begin
                if (!in_msg) begin
                    if (payload_len(rx_data) != 7'd0) begin
                        hdr <= rx_data; need <= payload_len(rx_data);
                        got <= '0; sum <= rx_data; in_msg <= 1'b1;
                    end
                end else begin
                    mbuf[got] <= rx_data;
                    got <= got + 7'd1;
                    if (got == need - 7'd1) begin     // this byte is the checksum
                        in_msg <= 1'b0;
                        if (rx_data == sum) msg_ok  <= 1'b1;
                        else                msg_bad <= 1'b1;
                    end else begin
                        sum <= sum + rx_data;
                    end
                end
            end
        end
    end

    // ---------------- actions ----------------
    typedef enum logic [2:0] {A_IDLE, A_WRITE, A_SCAN, A_DRAIN, A_REPORT} astate_t;
    astate_t     ast;
    logic [5:0]  wi;                         // sample within a DATA block
    logic [23:0] waddr;
    logic [23:0] scan_i;
    logic [2:0]  vpipe;                      // address register + read latency 2
    logic [31:0] dsum;
    logic [15:0] good, bad;
    logic [31:0] tag;
    logic [23:0] new_len;
    logic        after_end;


    always_ff @(posedge clk) begin
        if (rst) begin
            ast <= A_IDLE; wi <= '0; waddr <= '0; scan_i <= '0; vpipe <= '0; dsum <= '0;
            good <= '0; bad <= '0; loading <= 1'b0; restart <= 1'b0; after_end <= 1'b0;
            ram_we <= 1'b0; ram_addr <= '0; ram_din <= '0; rep_valid <= 1'b0; rep_msg <= '0;
            rec_len <= 24'(NUM_SAMPLES); new_len <= 24'(NUM_SAMPLES); tag <= TAG;
            cfg_nk <= 3'(NK); cfg_cq_frac <= 2'(CQ_FRAC); cfg_psi_shift <= 5'(PSI_SHIFT);
            cfg_w_vpp <= 5'(W_VPP); cfg_w_width <= 5'(W_WIDTH); cfg_w_psi <= 5'(W_PSI);
            cfg_mu_vpp <= MU_VPP; cfg_mu_width <= MU_WIDTH; cfg_mu_psi <= MU_PSI;
            cfg_c_table <= C_TABLE;
        end else begin
            restart <= 1'b0;
            ram_we  <= 1'b0;
            if (rep_taken) rep_valid <= 1'b0;
            if (msg_bad && hdr == 8'hC1) bad <= bad + 16'd1;

            case (ast)
                A_IDLE: if (msg_ok) begin
                    case (hdr)
                        8'hC0: begin
                            loading <= 1'b1;
                            new_len <= {mbuf[0], mbuf[1], mbuf[2]};
                            good <= '0; bad <= '0;
                        end
                        8'hC1: begin
                            waddr <= {mbuf[0], mbuf[1], mbuf[2]};
                            wi    <= '0;
                            if (loading) ast <= A_WRITE;   // data only accepted after BEGIN
                        end
                        8'hC2: begin
                            cfg_nk        <= mbuf[0][2:0];
                            cfg_cq_frac   <= mbuf[1][1:0];
                            cfg_psi_shift <= mbuf[2][4:0];
                            cfg_w_vpp     <= mbuf[3][4:0];
                            cfg_w_width   <= mbuf[4][4:0];
                            cfg_w_psi     <= mbuf[5][4:0];
                            for (int c = 0; c < 4; c++) begin
                                cfg_mu_vpp  [c*16 +: 16] <= {mbuf[6 + 6*c], mbuf[7 + 6*c]};
                                cfg_mu_width[c*16 +: 16] <= {mbuf[8 + 6*c], mbuf[9 + 6*c]};
                                cfg_mu_psi  [c*16 +: 16] <= {mbuf[10 + 6*c], mbuf[11 + 6*c]};
                            end
                            for (int i = 0; i < 16; i++)
                                cfg_c_table[i*8 +: 8] <= mbuf[30 + i];
                            tag <= {mbuf[46], mbuf[47], mbuf[48], mbuf[49]};
                        end
                        8'hC3: begin
                            after_end <= 1'b1;
                            if (loading) rec_len <= new_len;
                            scan_i <= '0; dsum <= '0; vpipe <= '0;
                            ast <= A_SCAN;
                        end
                        8'hC4: begin
                            after_end <= 1'b0;
                            scan_i <= '0; dsum <= '0; vpipe <= '0;
                            ast <= A_SCAN;
                        end
                        default: ;
                    endcase
                end
                A_WRITE: begin                          // 32 samples, one per clock
                    if (waddr + 24'(wi) < 24'(DEPTH)) begin
                        ram_we   <= 1'b1;
                        ram_addr <= AW'(waddr + 24'(wi));
                    end
                    ram_din <= {mbuf[7'd3 + {wi, 1'b0}], mbuf[7'd4 + {wi, 1'b0}]};
                    if (wi == 6'd31) begin
                        good <= good + 16'd1;
                        ast  <= A_IDLE;
                    end
                    wi <= wi + 6'd1;
                end
                A_SCAN: begin                           // read every sample through port B
                    ram_addr <= AW'(scan_i);
                    vpipe    <= {vpipe[1:0], 1'b1};
                    if (vpipe[2]) dsum <= dsum + 32'(ram_dout);
                    if (scan_i == rec_len - 24'd1) ast <= A_DRAIN;
                    else scan_i <= scan_i + 24'd1;
                end
                A_DRAIN: begin                          // last 2 reads still in the pipe
                    vpipe <= {vpipe[1:0], 1'b0};
                    if (vpipe[2]) dsum <= dsum + 32'(ram_dout);
                    if (vpipe == 3'b000) ast <= A_REPORT;
                end
                A_REPORT: if (!rep_valid) begin
                    rep_valid <= 1'b1;
                    rep_msg   <= {8'hA8, tag, rec_len, good, bad, dsum,
                                  6'd0, after_end, loading};
                    if (after_end && loading) begin
                        loading <= 1'b0;                // run the new recording
                        restart <= 1'b1;
                    end
                    ast <= A_IDLE;
                end
                default: ast <= A_IDLE;
            endcase
        end
    end
endmodule
