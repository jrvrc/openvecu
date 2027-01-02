// Copyright (c) 2026 jrvrc
// SPDX-License-Identifier: Apache-2.0
//
// Thin Verilator wrapper around the upstream Ibex example timer
// (ibex/shared/rtl/timer.sv, Copyright lowRISC contributors,
// SPDX-License-Identifier: Apache-2.0). The upstream RTL is fetched at the
// pinned Ibex commit by scripts/setup.sh and is not redistributed in this
// repository; see NOTICE. This wrapper only fixes the 32-bit bus parameters
// and exposes the request/response/IRQ ports to tb_ibex_timer.cpp.
module ibex_timer_wrap (
  input  logic        clk_i,
  input  logic        rst_ni,
  input  logic        req_i,
  input  logic        we_i,
  input  logic [3:0]  be_i,
  input  logic [31:0] addr_i,
  input  logic [31:0] wdata_i,
  output logic        rvalid_o,
  output logic [31:0] rdata_o,
  output logic        err_o,
  output logic        intr_o
);
  timer #(
    .DataWidth    (32),
    .AddressWidth (32)
  ) u_timer (
    .clk_i          (clk_i),
    .rst_ni         (rst_ni),
    .timer_req_i    (req_i),
    .timer_we_i     (we_i),
    .timer_be_i     (be_i),
    .timer_addr_i   (addr_i),
    .timer_wdata_i  (wdata_i),
    .timer_rvalid_o (rvalid_o),
    .timer_rdata_o  (rdata_o),
    .timer_err_o    (err_o),
    .timer_intr_o   (intr_o)
  );
endmodule
