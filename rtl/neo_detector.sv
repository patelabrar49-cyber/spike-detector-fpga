// =============================================================================
// neo_detector.sv - 1-channel Kaiser Non-Linear Energy Operator (NEO)
//
//     psi[n] = x[n]^2 - x[n-1] * x[n+1]
//
// (Unchanged from neo_1ch, where it matched the Python model on 5,998 of
//  5,998 outputs. In this project only out_valid / out_psi are used; the
//  threshold comparison is done by the adaptive threshold in spike_core.sv.)
//
// Pipeline (one new sample accepted whenever in_valid = 1):
//
//   stage 0  3-sample window:  x_prev, x_curr, x_next   (shift register)
//   stage 1  two multiplies:   prod_sq = x_curr*x_curr,  prod_xz = x_prev*x_next
//   stage 2  subtract:         psi = prod_sq - prod_xz   (33-bit signed)
//   stage 3  compare:          flag = (psi > thresh)
//
// A result is produced for every sample from the 3rd onward (psi[n] needs
// x[n+1]). out_valid is high with the result.
//
// Width analysis (why 33 bits):
//   |x| <= 2^15, so x^2 <= 2^30 and |x[n-1]x[n+1]| <= 2^30.
//   psi therefore lies in about [-2^30, +2^31]  -> needs 33 signed bits.
// =============================================================================
`timescale 1ns / 1ps

module neo_detector #(
    parameter int XW = 16,          // input sample width (signed)
    parameter int PW = 33           // psi width (signed) - 2*XW + 1
)(
    input  logic                   clk,
    input  logic                   rst,        // synchronous, active-high

    input  logic                   in_valid,
    input  logic signed [XW-1:0]   in_x,

    input  logic signed [PW-1:0]   thresh,     // detect when psi > thresh

    output logic                   out_valid,
    output logic signed [PW-1:0]   out_psi,
    output logic                   out_flag
);

    // ---------------- stage 0: 3-sample window ----------------
    logic signed [XW-1:0] x_prev, x_curr, x_next;
    logic [1:0]           fill;            // counts samples until window is full
    logic                 s0_valid;

    always_ff @(posedge clk) begin
        if (rst) begin
            x_prev   <= '0;
            x_curr   <= '0;
            x_next   <= '0;
            fill     <= '0;
            s0_valid <= 1'b0;
        end else begin
            s0_valid <= 1'b0;
            if (in_valid) begin
                x_prev <= x_curr;
                x_curr <= x_next;
                x_next <= in_x;
                if (fill != 2'd2) begin
                    fill <= fill + 1'b1;      // 0 -> 1 -> 2: window filling
                end else begin
                    s0_valid <= 1'b1;         // window now holds 3 real samples
                end
            end
        end
    end

    // ---------------- stage 1: multiply ----------------
    // (inference target: DSP48E2 on UltraScale+)
    logic signed [2*XW-1:0] prod_sq, prod_xz;
    logic                   s1_valid;

    always_ff @(posedge clk) begin
        if (rst) begin
            prod_sq  <= '0;
            prod_xz  <= '0;
            s1_valid <= 1'b0;
        end else begin
            s1_valid <= s0_valid;
            if (s0_valid) begin
                prod_sq <= x_curr * x_curr;
                prod_xz <= x_prev * x_next;
            end
        end
    end

    // ---------------- stage 2: subtract ----------------
    logic signed [PW-1:0] psi_r;
    logic                 s2_valid;

    always_ff @(posedge clk) begin
        if (rst) begin
            psi_r    <= '0;
            s2_valid <= 1'b0;
        end else begin
            s2_valid <= s1_valid;
            if (s1_valid)
                psi_r <= PW'(prod_sq) - PW'(prod_xz);   // sign-extend both, then subtract
        end
    end

    // ---------------- stage 3: threshold compare ----------------
    always_ff @(posedge clk) begin
        if (rst) begin
            out_valid <= 1'b0;
            out_psi   <= '0;
            out_flag  <= 1'b0;
        end else begin
            out_valid <= s2_valid;
            if (s2_valid) begin
                out_psi  <= psi_r;
                out_flag <= (psi_r > thresh);
            end
        end
    end

endmodule
