// Copyright (c) 2026 jrvrc
// SPDX-License-Identifier: Apache-2.0
//
// Thin wrapper around Hazard3's dual-port AHB5 top level, exposing the
// instruction and load/store ports plus no debug or interrupt sources.
// Hazard3 itself is Copyright (C) 2021-2025 Luke Wren and is licensed under
// the Apache License 2.0; it is fetched at build time by scripts/setup.sh and
// is not redistributed in this repository. See NOTICE.
//
// Timing configuration (matches the Instruction Cycle Counts section of the
// Hazard3 documentation, with the optional branch predictor disabled):
//   RV32I + M, 32-bit fetch/data ports, 3-stage pipeline, MULDIV_UNROLL=2,
//   fast single-cycle MUL/MULH (MUL_FAST, MUL_FASTER, MULH_FAST), no C/A,
//   no debug, no PMP, no IRQs, AHB5 ports driven by the testbench with
//   configurable fetch/data wait states, fence ready tied high.

module hazard3_wrap (
    input  wire        clk,
    input  wire        rst_n,

    output wire [31:0] i_haddr,
    output wire        i_hwrite,
    output wire [1:0]  i_htrans,
    output wire [2:0]  i_hsize,
    output wire [2:0]  i_hburst,
    output wire [3:0]  i_hprot,
    output wire        i_hmastlock,
    output wire [7:0]  i_hmaster,
    input  wire        i_hready,
    input  wire        i_hresp,
    input  wire [31:0] i_hrdata,
    output wire [31:0] i_hwdata,

    output wire [31:0] d_haddr,
    output wire        d_hwrite,
    output wire [1:0]  d_htrans,
    output wire [2:0]  d_hsize,
    output wire [2:0]  d_hburst,
    output wire [3:0]  d_hprot,
    output wire        d_hmastlock,
    output wire [7:0]  d_hmaster,
    output wire        d_hexcl,
    input  wire        d_hready,
    input  wire        d_hresp,
    input  wire        d_hexokay,
    input  wire [31:0] d_hrdata,
    output wire [31:0] d_hwdata
);

    // Power control is disabled (EXTENSION_XH3POWER=0): request and
    // acknowledge are tied off, clock gate is always enabled, and the
    // inter-core unblock handshake is looped back.
    wire        pwrup_req;
    wire        clk_en;
    wire        unblock_out;

    hazard3_cpu_2port #(
        .RESET_VECTOR        (32'h80000000),
        .MTVEC_INIT          (32'h80000000),
        .EXTENSION_A         (0),
        .EXTENSION_C         (0),
        .EXTENSION_E         (0),
        .EXTENSION_M         (1),
        .EXTENSION_ZBA       (0),
        .EXTENSION_ZBB       (0),
        .EXTENSION_ZBC       (0),
        .EXTENSION_ZBKB      (0),
        .EXTENSION_ZBKX      (0),
        .EXTENSION_ZBS       (0),
        .EXTENSION_ZCB       (0),
        .EXTENSION_ZCLSD     (0),
        .EXTENSION_ZCMP      (0),
        .EXTENSION_ZIFENCEI  (0),
        .EXTENSION_ZILSD     (0),
        .EXTENSION_XH3BEXTM  (0),
        .EXTENSION_XH3IRQ    (0),
        .EXTENSION_XH3PMPM   (0),
        .EXTENSION_XH3POWER  (0),
        .CSR_M_MANDATORY     (1),
        .CSR_M_TRAP          (1),
        .CSR_COUNTER         (0),
        .U_MODE              (0),
        .PMP_REGIONS         (0),
        .DEBUG_SUPPORT       (0),
        .BREAKPOINT_TRIGGERS (0),
        .NUM_IRQS            (1),
        .IRQ_PRIORITY_BITS   (0),
        .REDUCED_BYPASS      (0),
        .MULDIV_UNROLL       (2),
        .MUL_FAST            (1),
        .MUL_FASTER          (1),
        .MULH_FAST           (1),
        .FAST_BRANCHCMP      (1),
        .BRANCH_PREDICTOR    (0),
        .RESET_REGFILE       (1)
    ) u_cpu (
        .clk                        (clk),
        .clk_always_on              (clk),
        .rst_n                      (rst_n),

        .pwrup_req                  (pwrup_req),
        .pwrup_ack                  (1'b1),
        .clk_en                     (clk_en),
        .unblock_out                (unblock_out),
        .unblock_in                 (unblock_out),

        .i_haddr                    (i_haddr),
        .i_hwrite                   (i_hwrite),
        .i_htrans                   (i_htrans),
        .i_hsize                    (i_hsize),
        .i_hburst                   (i_hburst),
        .i_hprot                    (i_hprot),
        .i_hmastlock                (i_hmastlock),
        .i_hmaster                  (i_hmaster),
        .i_hready                   (i_hready),
        .i_hresp                    (i_hresp),
        .i_hwdata                   (i_hwdata),
        .i_hrdata                   (i_hrdata),

        .d_haddr                    (d_haddr),
        .d_hwrite                   (d_hwrite),
        .d_htrans                   (d_htrans),
        .d_hsize                    (d_hsize),
        .d_hburst                   (d_hburst),
        .d_hprot                    (d_hprot),
        .d_hmastlock                (d_hmastlock),
        .d_hmaster                  (d_hmaster),
        .d_hexcl                    (d_hexcl),
        .d_hready                   (d_hready),
        .d_hresp                    (d_hresp),
        .d_hexokay                  (d_hexokay),
        .d_hwdata                   (d_hwdata),
        .d_hrdata                   (d_hrdata),

        .fence_i_vld                (),
        .fence_d_vld                (),
        .fence_rdy                  (1'b1),

        .dbg_req_halt               (1'b0),
        .dbg_req_halt_on_reset      (1'b0),
        .dbg_req_resume             (1'b0),
        .dbg_halted                 (),
        .dbg_running                (),
        .dbg_data0_rdata            (32'd0),
        .dbg_data0_wdata            (),
        .dbg_data0_wen              (),
        .dbg_instr_data             (32'd0),
        .dbg_instr_data_vld         (1'b0),
        .dbg_instr_data_rdy         (),
        .dbg_instr_caught_exception (),
        .dbg_instr_caught_ebreak    (),
        .dbg_sbus_addr              (32'd0),
        .dbg_sbus_write             (1'b0),
        .dbg_sbus_size              (2'd0),
        .dbg_sbus_vld               (1'b0),
        .dbg_sbus_rdy               (),
        .dbg_sbus_err               (),
        .dbg_sbus_wdata             (32'd0),
        .dbg_sbus_rdata             (),

        .mhartid_val                (32'd0),
        .eco_version                (4'd0),
        .irq                        (1'b0),
        .soft_irq                   (1'b0),
        .timer_irq                  (1'b0)
    );

endmodule
