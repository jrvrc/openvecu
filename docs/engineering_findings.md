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
