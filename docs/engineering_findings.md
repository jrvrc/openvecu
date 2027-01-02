<!-- Copyright (c) 2026 jrvrc -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Engineering findings

- **Why `timectl=on` is ~1× real time:** QEMU 11.1.4's
  `qemu_plugin_update_ns()` calls `qemu_clock_advance_virtual_time()`. Without
  `-icount`, TCG's `get_virtual_clock` falls back to the host monotonic clock,
  so the update loop busy-waits until host wall time catches up with the
  modeled timestamp. `timectl=off` skips that call and exposes pure plugin
  speed; the closed-loop Remote-Port path stamps transactions from the
  plugin's own exact cycle counter instead of QEMU's asynchronous clock.
- **Calibration catches the Ibex divide discrepancy:** the manual's stall
  table implies 38 cycles per divide (37 stall + 1), while the Verilator RTL
  takes 37. `scripts/calibrate.py` flags
  `div: 39 hits × −1 cycle/insn → suggested calibrated_cycles=37` without
  overwriting the documented `38`; the residual stays visible (+0.089 % total,
  1.625 % worst at zero wait states).
- **Hazard3 divide discrepancy and fetch interactions:** Hazard3's timing
  document gives `divu`/`remu` = 18 cycles and `div`/`rem` = 18 or 19
  depending on sign correction, while the pinned RTL takes 19 for
  `divu`/`remu` and 19/20 for signed `div`/`rem`. The model keeps the
  documented values as `documented_cycles` and records the RTL readings as
  `calibrated_cycles` inside conflict range parameters. With the documented
  lower bound the `muldiv` workload is short by 39 cycles at zero wait; at
  fetch wait states the long divide's prefetch interaction doubles the
  apparent per-divide cycle difference in the buffered model. The plugin's
  `on_prev` pair attribution and `branch_overlaps_data` fetch option were
  added to match the RTL scheduling of load-use bubbles and the first data
  wait overlapping an independent redirect bubble; after them all non-divide
  Hazard3 workloads match RTL exactly at 0/0, 0/1, 1/0 and 4/4, with call
  +0.082 % and fib +0.674 % remaining only at 2/3.
