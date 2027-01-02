<!-- Copyright (c) 2026 jrvrc -->
<!-- SPDX-License-Identifier: Apache-2.0 -->
# Validation log of the cycle-cost QEMU plugin (PicoRV32, Ibex, Hazard3, Level 4 Remote-Port)

Date: 2026-12-12 (baseline through Level 4); 2027-01-01 (packaging and
pre-release checks); 2027-01-02 (repository cleanup re-validation, Hazard3
integration and SVD-to-config generic machine). This is the detailed log of how the repository's results were
obtained; the README has the summary and usage instructions. Paths are relative
to the repository root.

## What was built

| Part | File | Purpose |
|---|---|---|
| Timing description | `models/picorv32.toml` / `models/core/picorv32.toml` | Per-instruction cycles quoted from the PicoRV32 README ("Cycles per Instruction Performance"); every rule has a `source` and an `assumed` flag |
| Timing description (mnemonic form) | `models/picorv32_mn.toml` / `models/core/picorv32_mn.toml` | The same costs written against disassembly mnemonics, the form a datasheet converter can produce |
| Compiler | `scripts/tmc.py` | Validates a TOML description (schema, regexes, expressions, mandatory sources) and compiles it to the flat `.tm` file; prints how many rules are assumptions |
| Plugin | `plugin/cyclemodel.c` | Generic engine, no core-specific constants: loads a `.tm` file, charges each instruction its cost, adds memory wait states per address range, drives QEMU's virtual clock, optional coverage report (`report=on`) and classification trace (`trace=on`) |
| Firmware | `fw/` | Bare-metal RV32IM benchmark: 10 workloads, a marker store at `0x800FFFF0` after each one |
| RTL harness | `rtl/tb.cpp`, `rtl/Makefile` | Verilator model of PicoRV32 (RV32IM, MUL/DIV enabled) with the same memory map, marker and wait-state options |
| Scripts | `scripts/` | `setup.sh` (fetch and build everything), `run_checks.sh` (all checks), `validate.sh` (`CORE=picorv32|ibex|hazard3`), `sweep.sh`, `compare.py`, `equiv.sh`, `coverage.sh`, `trace.sh`, `mnemonics.sh`, `smoke.sh` |
| Ibex timing description | `models/ibex_small.toml` / `models/core/ibex_small.toml` | Ibex 'small' configuration, from the Ibex Reference Guide, "Pipeline Details" |
| Ibex RTL harness | `ibex_sim/` | `ibex_wrap.sv` (wrapper exposing only the memory interfaces), `tb_ibex.cpp` (memory model, marker, wait states), `build_ibex.sh`; sources resolved with FuseSoC from the Ibex repository (`ibex/`, Verilator build in `ibex_sim/obj_*`) |
| Hazard3 timing description | `models/hazard3.toml` / `models/core/hazard3.toml` / `models/soc/hazard3.toml` | Hazard3 RV32I+M configuration, from `instruction_timings.adoc` ("Instruction Cycle Counts"), with documented vs. RTL-calibrated divide timing recorded separately |
| Hazard3 RTL harness | `hazard3_sim/` | `hazard3_wrap.v` (configuration wrapper around the dual-port AHB5 top level), `tb_hazard3.cpp` (1 MiB RAM, marker, per-region fetch/data wait states), `build_hazard3.sh`; sources fetched from the Hazard3 repository (`hazard3/`, Verilator build in `hazard3_sim/obj_hazard3`) |
| Closed-loop peers | `cosim/`, `fw_rp/`, `patches/qemu-11.1.4/` | SystemC TLM-2.0 / standalone Remote-Port peers, demo firmware and minimal QEMU proxy device |

Versions: QEMU 11.1.4 (`riscv32-softmmu`, `--enable-plugins`), Verilator 5.032,
PicoRV32 from `YosysHQ/picorv32` (pinned `ef203c2`), Ibex from
`lowRISC/ibex` (pinned `741f02a`), Hazard3 from `Wren6991/Hazard3` (pinned
`8af992930f71a69b0e06c38734c1094f41a05ca0`, tag `v1.1.1`),
`riscv64-unknown-elf-gcc` 13.2.0/15.2.0 with `-march=rv32im -mabi=ilp32`.

## Method

- The cost table comes from the README only. The RTL was not used to fit or
  change it.
- Both sides run the same `fw/bench.bin` and print `MARK <id> <cycle>` when the
  firmware stores to the marker address.
- Comparison uses **marker-to-marker intervals**. This removes the start-up
  difference (QEMU's `virt` boot ROM runs about 23 cycles that the RTL harness
  does not).
- The plugin and the harness use identical wait-state settings:
  `wait=<base>:<size>:<fetch_ws>:<data_ws>`, applied to the whole RAM region,
  per memory transfer.

### Cost model (PicoRV32 README, zero-wait memory)

| Instruction | Cycles |
|---|---|
| jal | 3 |
| ALU reg+imm, ALU reg+reg | 3 |
| branch not taken / taken | 3 / 5 |
| load, store | 5 |
| jalr | 6 |
| shifts | 4-14 |
| MUL / MULH* / DIV, REM | 40 / 72 / 40 |

Assumptions that the README does not state (these turned out to be consistent
with the RTL, see below):
- lui/auipc are charged like ALU reg+imm.
- A shift costs `4 + (shamt >> 2) + (shamt & 3)`. This is consistent with the
  documented 4-14 range, but the README does not give the formula.
- CSR, fence, ecall and ebreak are charged like an ALU instruction; the
  firmware does not use them, so this is untested.

## Baseline Speed

Date: 2027-01-01. Measured before any Phase 1 changes with
`python3 scripts/bench_speed.py` (median of 21 process runs after one warm-up
per scenario; host wall-clock time, so QEMU process start-up is included).
Environment: QEMU 11.1.4 (`riscv32-softmmu`, plugins), Verilator 5.032, xPack
GNU RISC-V Embedded GCC 15.2.0.

Method:
- **Wall time**: median of 21 `subprocess.run()` wall-clock measurements per
  scenario; stock QEMU runs without `-plugin`, plugin runs use
  `-plugin plugin/libcyclemodel.so,<args> -d plugin -D <log>`.
- **Simulated cycles**: the plugin's cycle count at the firmware's
  `0xFFFFFFFF` end marker (`MARK 4294967295 <cycles>`). The plugin's exit
  `CYCLES total=` can include a variable number of extra spin-loop instructions
  after the exit store because QEMU shuts down asynchronously (especially with
  `timectl=off` on RISC-V), so the end marker is the deterministic workload
  boundary.
- **MIPS**: deterministic guest instruction count from the plugin baseline run
  divided by wall time (millions per second). Stock QEMU has no plugin counter,
  so it reuses the same ELF's guest instruction count; its simulated-cycle and
  simulated-MHz columns are `n/a`.
- **Sim MHz**: modeled cycles / wall second / 1e6.
- RISC-V model: `models/picorv32.toml`; wait scenario adds
  `wait=0x80000000:0x100000:2:3`.
- All plugin scenarios pass `trace=off,report=off`; `timectl=on` and
  `timectl=off` are explicit separate runs.

`fw/bench.elf` (RV32IM, 29,245 guest instructions):

| Scenario | wall ms | sim cycles | guest insns | MIPS | sim MHz |
|---|---:|---:|---:|---:|---:|
| stock QEMU (no plugin) | 64.736 | n/a | 29245 | 0.452 | n/a |
| plugin (trace=off report=off) | 64.544 | 169246 | 29245 | 0.453 | 2.622 |
| plugin + wait= (2/3) | 64.487 | 239126 | 29245 | 0.454 | 3.708 |
| plugin timectl=on | 64.437 | 169246 | 29245 | 0.454 | 2.627 |
| plugin timectl=off | 64.594 | 169246 | 29245 | 0.453 | 2.620 |

At this workload size QEMU start-up (~64 ms per process) dominates wall time,
so the wall-clock differences between plugin modes are below the run-to-run
noise; the sim-MHz differences in the wait rows are the modeled cost, not a
change in host speed. These are reproducible before-numbers for the Phase 1
speed comparison; a larger workload is used below to isolate plugin runtime
overhead from QEMU start-up.

Disassembly snapshot: `scripts/check_disasm.py` runs one tiny fixed RISC-V
RV32IM blob through QEMU's plugin API (`qemu_plugin_insn_disas`, via
`trace=on`) and compares whitespace-normalised text with a golden snapshot.
It checks 21 RV32IM instructions (including pseudo-instructions `mv`, `j`,
`ret`, `bnez`): `riscv: ok (21 instructions)`.

## Phase 1: Unmodified ELFs, Speed, Single-Run `[min, max]`, JSON & Pairing

Date: 2027-01-01. Changes implemented in `plugin/cyclemodel.c` and `scripts/`:

- **Per-vCPU state:** counters (`cycles`, `cycles_min`, `cycles_max`,
  `spread`, `insns`, `sync_cycles`), pending branch, cross-TB pair carry state
  and the register-read buffer live in a `qemu_plugin_scoreboard` entry per
  vCPU. Hot callbacks use a cached entry for vCPU 0 and update scoreboard
  fields directly, avoiding repeated scoreboard lookups; translation-time
  register tables are shared read-only.
- **Coalesced TB segments:** fixed costs are summed over each straight-line
  segment (ending at branches, memory wait-state/marker callbacks, or runtime
  dynamic callbacks) and emitted as one inline segment update, rather than two
  inline updates per instruction. Memory callbacks are not registered at all
  when neither `wait=` data wait states, `marker=` nor SIL Kit `io=` tracking
  applies; marker-only runs register write-only callbacks.
- **Conditional quantum sync:** virtual-time updates use
  `qemu_plugin_register_vcpu_tb_exec_cond_cb(..., QEMU_PLUGIN_COND_GE,
  sync_cycles, quantum, ...)` (QEMU 11.1.4), with the residual accumulator
  reset in the callback and at markers.
- **Cross-TB `[[pair]]` carry-over:** the last instruction of a TB records its
  rule/end-PC/destination register in per-vCPU state using inline stores, and
  the first instruction of the next TB checks the pair rule at runtime. Tested
  on RISC-V `fw/bench.elf` with a temporary model containing a `[[pair]]` rule,
  running normally and with `-accel tcg,one-insn-per-tb=on`: every `MARK` line
  is identical.
- **Unmodified ELF shutdown:** no `0xFFFFFFFF` marker store is required.
  `fw/no_marker.elf` exits cleanly (`exit=0`) with no `marker=` argument at
  100 MHz, 1 MHz and 100 kHz (`scripts/exit_check.sh`, `UNMODIFIED_RV` lines).
  The old `marker=0xFFFFFFFF` behavior remains supported and is still exercised
  by the original `fw/timetest.elf` checks.
- **Windows and symbol helper:** repeatable `window=<start>:<stop>` options
  report per-window cycles/min/max/insns in JSON; `scripts/elf_symbols.py`
  resolves symbols via pyelftools when present or the matching `nm`, e.g.
  `elf_symbols.py --arg window fw/bench.elf main:_stack_top` ->
  `window=0x80000900:0x800ff000`.
- **Single-run bounds and attribution:** one run reports `cycles_min`,
  `cycles_max` and `cycles_driven` under the selected `bound=`, plus per-rule
  counts/cycles/spread and per-`[[param]]` spread attribution. Verified with a
  temporary RISC-V model containing a range parameter `P` (min 2, max 4) and a
  pairing rule: separate `bound=min` and `bound=max` runs agree with the
  single-run min/max; per-rule driven cycles sum to total driven cycles and
  per-parameter spread sums to total spread.
- **JSON and diff tooling:** `out=<file.json>` writes schema
  `cyclemodel.report.v1` with model metadata, totals, windows, rules (`hits`,
  `cycles_driven`, `cycles_min`, `cycles_max`, `spread`), parameter
  provenance/spread, and unmatched mnemonics. `scripts/diff_runs.py A.json
  B.json` prints total/window/rule/param deltas and optionally writes a
  folded-stack profile (`--folded`) and Perfetto/Chrome Trace JSON (`--trace`).
- **Tests:** `scripts/check_phase1.py` covers symbol resolution, repeatable
  windows, JSON schema, single-run min/mid/max consistency, spread sums,
  diff/trace/folded export, and cross-TB pairing; it is run by
  `scripts/run_checks.sh`.

### Steady-state speed: before vs after

`scripts/bench_speed.py` has two clearly labelled modes: `short` (the original
`fw/bench.elf`, ~30k guest instructions, startup-dominated, median of 21 runs)
and `steady` (`fw/bench_loop.elf`, 3.6M iterations = 55,800,035 guest
instructions, median of 3 runs). The steady loop keeps QEMU process start-up
(>60 ms) to a small fraction of the run time; `timectl=on` is still paced by
QEMU virtual-time updates to the simulated clock, so its MIPS is roughly fixed
by the modeled clock, while `timectl=off` exposes pure plugin overhead.
Measurements use QEMU 11.1.4 built with plugins, Verilator 5.032, xPack RISC-V
GCC 15.2.0.

RISC-V steady (`fw/bench_loop.elf`, 55,800,035 guest instructions):

| Scenario | before wall ms | before MIPS | after wall ms | after MIPS | change |
|---|---:|---:|---:|---:|---:|
| stock QEMU (no plugin) | 1016.953 | 54.870 | 1017.787 | 54.825 | noise |
| plugin (trace=off report=off) | 2119.210 | 26.331 | 2120.363 | 26.316 | ~flat (paced by timectl) |
| plugin + wait= (2/3) | 3371.070 | 16.553 | 3323.219 | 16.791 | +1.4 % |
| plugin timectl=on | 2069.922 | 26.958 | 2119.930 | 26.322 | -2.4 % (run noise) |
| plugin timectl=off | 1167.118 | 47.810 | 1118.395 | 49.893 | **+4.4 %** |

The short-run startup-dominated numbers remain ~64 ms for all scenarios
(RISC-V plugin 0.454-0.456 MIPS), confirming the per-process fixed cost is
unchanged. Note that QEMU virtual-time updates still pace `timectl=on` runs to
the simulated clock and remain asynchronous (see the notes above); the
plugin-only speedup is measured with `timectl=off`.

### Remaining limitations / open decisions before Phase 2

- Detecting VM shutdown for unmodified ELFs uses QEMU's internal
  `qemu_shutdown_requested_get` symbol, resolved from the running executable's
  ELF base/symtab (the symbol is not in QEMU's dynamic symbol table in 11.1.4)
  plus vCPU idle/exit fallbacks. On a stripped QEMU build the fallback may
  still require the explicit `marker=0xFFFFFFFF` stop at slow clocks; a tiny
  future QEMU patch could expose a public shutdown callback.
- `timectl=on` still calls asynchronous `qemu_plugin_update_ns()` at each
  quantum and remains paced by QEMU's virtual clock; `timectl=off` is the
  pure-speed measurement.
- Per-window stats match the first matching `window=` (overlapping windows are
  not double-counted); JSON/Chrome trace export is aggregate profile data, not
  a cycle-by-cycle execution timeline.

## Generic engine and timing description

The first version had the PicoRV32 costs hard-coded in a C header. The plugin
is now a generic engine and the costs live in a TOML file:

```toml
[[rule]]
name = "shift_imm"
match = [[0xfe00707f, 0x00001013], [0xfe00707f, 0x00005013], [0xfe00707f, 0x40005013]]
n = "imm:20:5"                          # operand n = instruction bits [24:20]
cycles = "4 + (n >> 2) + (n & 3)"       # integer or expression over n
source = "README CPI table: 'shift operations' = 4-14; formula inferred"
assumed = true
```

- A rule matches by encoding (`match`, mask/value pairs) and/or by disassembly
  mnemonic (`mnemonic`, a regex on the first token). The first matching rule
  wins; anything else gets `default`.
- `cycles` is an integer or an expression (`+ - * / % << >> & | ^`,
  parentheses, the operand `n`). `n` is an immediate or register field of the
  encoding (`imm:lsb:width`, `reg:lsb:width`) or the last disassembly operand
  (`last`, a number or a register name). Register operands are read at run
  time.
- `branch_taken_extra` marks a conditional branch with a taken-branch penalty;
  `mem = true` marks loads/stores (data wait states, marker detection).
- `tmc.py` rejects unknown keys, missing sources, bad regexes and malformed
  expressions.

Regression checks (all passed):

- The generic plugin reproduces every number of the hard-coded version,
  including the known fetch wait-state error (tables below).
- The encoding-based and the mnemonic-based descriptions give **identical
  marker cycle counts** (`scripts/equiv.sh`). QEMU's RISC-V disassembler
  prints pseudo-instructions (`mv`, `j`, `ret`, `bnez`, `neg`, ...), so a
  mnemonic description has to list them explicitly.
- `report=on` prints the executed instructions per rule and the mnemonics that
  used the default cost. For PicoRV32 the default is used by `lui`, `auipc`
  and (in QEMU's boot ROM only) `csrrs`, which is exactly the documented
  assumption that the README gives no cost for them. This is the coverage
  report a datasheet converter needs.

A bug found on the way: the "last operand" parser advanced its pointer twice
and read only the final character of the operand. The mnemonic-based model
exposed it (cycle counts differed from the encoding-based one), which is the
value of keeping both forms as a cross-check.

## Step 2: a pipelined core (Ibex)

### Ibex description

`models/core/ibex_small.toml` follows the Ibex "Pipeline Details" table
(2-stage pipeline, no branch-target ALU, fast multi-cycle multiplier, memory
answering in the minimum time). The manual counts stall cycles: when an
instruction stalls for X cycles, X + 1 cycles pass before a new instruction
enters the ID/EX stage, so cost = 1 + stall:

| Instruction | Documented stall | Cost in the model |
|---|---:|---:|
| integer computational, CSR | 0 | 1 (default) |
| load, store | 1 - N | 2 |
| jal, jalr | 1 - N | 2 |
| branch not taken / taken | 0 / 2 - N | 1 / 3 |
| MUL / MULH (fast multi-cycle multiplier) | 2 / 3 | 3 / 4 |
| DIV, REM | 1 if divisor 0, else 37 | 2 or 38 |

The only language extension this needed was comparison operators in cost
expressions (`==`, `!=`, `<`, `>`, `<=`, `>=`), for the divisor-dependent
division cost: `cycles = "2 + 36 * (n != 0)"` with `n` the divisor register.
The documentation expresses timing as per-class stall counts, so no
pipeline-hazard primitive (load-use, back-to-back loads) was needed; a core
whose manual describes such hazards is still untested.

### Results (RTL: Verilated `ibex_top`, same firmware binary and markers)

Zero wait states:

| Workload | RTL | Model | Error |
|---|---:|---:|---:|
| alu | 2417 | 2417 | 0.000 % |
| shift | 786 | 786 | 0.000 % |
| mem | 4373 | 4373 | 0.000 % |
| branch | 4357 | 4357 | 0.000 % |
| muldiv | 3335 | 3413 | +2.339 % |
| call | 1437 | 1437 | 0.000 % |
| crc | 10004 | 10004 | 0.000 % |
| sort | 6274 | 6274 | 0.000 % |
| fib | 4083 | 4083 | 0.000 % |
| matmul | 8036 | 8036 | 0.000 % |
| **total** | 45102 | 45180 | **+0.17 %** |

| fetch / data wait states | Total error | Worst workload |
|---|---:|---:|
| 0 / 0 | +0.17 % | 2.34 % (muldiv) |
| 0 / 1 | +0.16 % | 2.34 % (muldiv) |
| 1 / 0 | -2.52 % | 10.97 % (call) |
| 2 / 3 | +1.28 % | 20.77 % (matmul) |
| 4 / 4 | -5.15 % | 15.88 % (call) |

### Findings

1. **Division latency.** The only miss at zero wait states is +78 cycles in
   `muldiv`, exactly one cycle per executed division (78 `divu`/`remu`). The
   manual's table column is "Stall Cycles" with 37 for long division, which
   gives 38 cycles per division by its own definition of a stall; the RTL takes
   37. Either the 37 is the total latency or the table is off by one. Per the
   datasheet-only rule the model keeps the documented value (38). Division by
   zero was not exercised.
2. **Data wait states are modelled exactly**, as for PicoRV32: with fetch 0 /
   data 1 the error is the same 0.16 % as at zero wait states.
3. **Fetch wait states are not.** Errors reach 21 %, with both signs (the model
   overestimates loops dominated by loads and multiplies and underestimates
   branch- and jump-heavy code). The manual says only qualitatively that a
   slower instruction-side memory interface makes jumps stall longer, and that
   the prefetch buffer fetches one instruction per cycle when the
   instruction-side memory system permits it.
4. **The fetch result depends on a memory-protocol choice that the manual does
   not fix.** The harness memory accepts one transfer at a time, so a jump must
   wait for an in-flight prefetch to finish; a pipelined memory with the same
   latency would behave differently. A documentation-derived model needs the
   memory protocol stated, which a datasheet of a core alone does not do. This
   was addressed by the explicit `[fetch]`/`[bus]` model in Phase 2.

### Practical notes

- The Ibex head used (`lowRISC/ibex`, pinned `741f02a`) has CHERIoT and ECC
  options. `ibex_core` needs an external register file, so the harness wraps
  `ibex_top`, with FuseSoC (installed in `venv/`) used only to resolve the file
  list (`ibex_sim/filtered.vc`).
- Ibex starts at `boot_addr + 0x80`. The firmware therefore has `_start` at
  `0x80000080` and a `j _start` at `0x80000000` (kept with `KEEP`, otherwise
  `--gc-sections` removes it), so the same binary boots on PicoRV32, Ibex and
  QEMU's `virt` (`scripts/smoke.sh`).
- Build with `bash ibex_sim/build_ibex.sh` (arguments: multiplier selection,
  branch-target ALU, writeback stage). Its Verilator output is very long; pipe
  it through `tail`.

## Results (PicoRV32)

Per-workload cycle counts, RTL (Verilator) versus QEMU plugin.

### Zero wait states, and data-only wait states

| Workload | RTL | QEMU plugin | Error |
|---|---:|---:|---:|
| alu | 6452 | 6452 | 0.000 % |
| shift | 3123 | 3123 | 0.000 % |
| mem | 10303 | 10303 | 0.000 % |
| branch | 22432 | 22432 | 0.000 % |
| muldiv | 5517 | 5517 | 0.000 % |
| call | 4100 | 4100 | 0.000 % |
| crc | 27833 | 27833 | 0.000 % |
| sort | 16953 | 16953 | 0.000 % |
| fib | 10900 | 10900 | 0.000 % |
| matmul | 36457 | 36457 | 0.000 % |
| **total** | 144070 | 144070 | **0.000 %** |

With one data wait state per load/store (fetch 0, data 1) the match stays exact
on every workload (total 147864 vs 147864).

### Instruction-fetch wait states (historical finding, solved in Phase 2)

Before the two-cursor model, fetch wait states were added naively:

| fetch / data wait states | Total error | Worst per-workload error | Signs |
|---|---:|---:|---|
| 0 / 0 | 0.000 % | 0.000 % | - |
| 0 / 1 | 0.000 % | 0.000 % | - |
| 1 / 0 | -0.55 % | 5.36 % (shift) | mixed |
| 2 / 3 | -0.90 % | 9.31 % (shift) | mixed |
| 4 / 4 | -2.23 % | 11.23 % (shift) | mixed |

Per-workload detail for fetch/data = 1/0: alu -2.30 %, shift +5.36 %, mem
-3.82 %, branch +0.66 %, muldiv +1.34 %, call 0.00 %, crc 0.00 %, sort -2.08 %,
fib -1.28 %, matmul -0.15 %.

Interpretation:
- The README table states its numbers for a memory that can accommodate
  requests within one clock cycle. It says nothing about how fetch wait states
  combine with instruction execution, and the assumption that each fetch simply
  adds its wait states is wrong for PicoRV32.
- The errors have both signs, so no single constant fixes them: some workloads
  are underestimated (alu, mem, sort, fib), others overestimated (shift,
  muldiv, branch).
- **Hypothesis (confirmed in Phase 2):** PicoRV32 fetches the next instruction
  while the current multi-cycle instruction executes, so part of the fetch
  latency is hidden behind long instructions (shifts, mul/div), and taken
  branches and jumps pay it in full.
- Consequence: a purely documentation-derived model is exact only when the
  memory answers in one cycle. Phase 2 adds an explicit `[fetch]`/`[bus]`
  two-cursor model to represent the prefetch/redirect behavior.

### Does the plugin drive the guest's clock?

`fw/timetest.c` reads the `virt` machine's `mtime` (10 MHz) around a loop
while the plugin runs at a deliberately slow simulated clock of 100 kHz (so
simulated time far exceeds host time):

| Run | Plugin cycles | Simulated time | Guest `mtime` delta | Ratio |
|---|---:|---:|---:|---:|
| 1 | 58030 | 580.3 ms | 578.4 ms | 0.997 |
| 2 | 58030 | 580.3 ms | 578.8 ms | 0.998 |
| 3 | 58030 | 580.3 ms | 574.2 ms | 0.990 |
| 4 | 58030 | 580.3 ms | 578.8 ms | 0.997 |

The guest-visible time follows the plugin's cycle time to within about 1 %.
The deviation is bounded by the update quantum (default 1000 cycles = 10 ms at
100 kHz).

## Findings about the QEMU mechanism

1. **Time updates are asynchronous.** `qemu_plugin_update_ns()` queues the
   update with `async_run_on_cpu()` (`plugins/api-system.c`). It takes effect
   only after the vCPU leaves its execution loop, so a device read in the middle
   of a translation block can see a stale clock. For SIL Kit the plugin's own
   cycle counter (not QEMU's virtual clock) should therefore stamp bus
   transactions.
2. **Shutdown hang with a slow simulated clock.** With `hz=100k`, QEMU did not
   exit after the firmware's final store to the `sifive_test` finisher, because
   the plugin kept queuing time updates while the VM was stopping. Workaround
   implemented: the firmware writes marker value `0xFFFFFFFF` before exiting,
   which makes the plugin stop updating the clock. A proper fix detects VM
   shutdown inside the plugin (Phase 1); unmodified ELFs now exit cleanly.
3. **No icount needed.** The plugin controls time without `-icount`.
   Interaction with `-icount` was not tested.
4. **Taken branches** are detected at the start of the next translation block
   (a branch always ends a TB on RISC-V), by comparing the next TB's address
   with the fall-through address.

## Limits of this result

- PicoRV32 is the best case: a small, non-pipelined core with fixed cycle
  counts per instruction. The exact match shows that the method and the plugin
  machinery work. Ibex shows the same method on a pipelined core with an open
  manual and RTL.
- Ten workloads and one memory configuration family (uniform wait states on the
  whole RAM). No flash/SRAM split, no MMIO latency, no interrupts, no
  compressed instructions, no `rdcycle`.
- The cost table was written from the README, but the RTL configuration
  (`ENABLE_MUL`, `ENABLE_DIV`, dual-port register file, two-stage shifter, no
  compressed ISA) was chosen to match the table's assumptions, and the README
  only gives MUL/DIV timing for those options.
- Simulation speed of the plugin was measured separately with `bench_speed.py`.

## Reproduce

```bash
# from the repository root after scripts/setup.sh
bash scripts/run_checks.sh      # rebuild plugin + firmware, run all checks
```

## Suggested next steps

1. Keep the two-cursor `[fetch]`/`[bus]` model and calibrate against RTL or
   silicon when available; record `calibrated_cycles` separately from
   documented bounds.
2. Measure the plugin's speed against stock QEMU and the `ips` plugin with
   `scripts/bench_speed.sh`.
3. Connect the MCU to SystemC peripherals through the Remote-Port proxy, using
   the plugin's cycle counter as the timestamp for bus transactions (implemented
   in Phase 3).

## Phase 2: Two-Cursor Fetch/Exec Model, core/soc Overlays, Conflict Ranges & Calibration

Date: 2027-01-01. Phase 2 extends the timing format and plugin without changing
`target/`, `tcg/`, `accel/`, `softmmu/`, `vl.c` or `docs/level4_vecu_agent.md`.

### Schema, overlays and plugin changes

- `scripts/tmc.py` now validates optional `[fetch]` / `[bus]` tables
  (`width_bits`, `buffer_bytes`, `overlap_exec`, `branch_flushes`, optional
  `base_latency`, `source`, `assumed`), extended `[[memory]]`
  (`base`, `size`, `width_bits`, `fetch_ws`, `data_ws`, `prefetch`, `source`,
  `assumed`), recursive `extends = "path/to/core.toml"` composition, and
  `[[param]] kind = "conflict"` with `sources = [...]` plus separate
  `documented_cycles` / `calibrated_cycles` metadata. Legacy TOMLs without
  `[fetch]`/`[bus]` compile to the old flat `.tm` directives unchanged.
- Models are split into `models/core/picorv32.toml`,
  `models/core/ibex_small.toml`, `models/core/picorv32_mn.toml` and SoC memory
  overlays under `models/soc/`. The stable paths `models/picorv32.toml`,
  `models/picorv32_mn.toml` and `models/ibex_small.toml` remain wrappers that
  extend the split files. `[fetch]` values are architectural properties
  (PicoRV32 one-word prefetch / 3-cycle ALU base; Ibex 3-word prefetch FIFO /
  2-stage pipeline) and are marked `assumed = true`; no arbitrary constants were
  fitted to Verilator.
- `plugin/cyclemodel.c` implements the two-cursor (`fetch_cycle`, `exec_cycle`)
  model behind the `fetch` directive: the unbuffered one-word mode overlaps
  fetch wait with multi-cycle non-memory/non-redirect execution and charges the
  redirect refill penalty on taken branches; the buffered mode schedules a
  prefetch queue whose transfers take `1 + fetch_ws` cycles, lets execution and
  data stalls hide fetch wait, and flushes/refetches on redirects. Legacy
  models take neither path. JSON remains schema `cyclemodel.report.v1`, with
  added `model.fetch`, conflict/documented/calibrated parameter metadata and
  marker events.
- `docs/timing_spec.md` documents the schema, merge rules, fetch model and
  compiled `.tm` format. `scripts/check_sources.py` / `scripts/redact_sources.py`
  now handle `sources = [...]` arrays (including multi-line arrays), memory and
  fetch/bus provenance. `scripts/check_phase2.py` exercises these paths and is
  included in `scripts/run_checks.sh`.

### Wait-state sweep: before vs. after

Commands (run with the same firmware and `wait=0x80000000:0x100000:F:D` on both
sides; Verilator binaries `rtl/tb_picorv32` and `ibex_sim/tb_ibex_m2_b0_w0`):

```bash
CORE=picorv32 bash scripts/sweep.sh
CORE=ibex bash scripts/sweep.sh
```

PicoRV32 (`total` cycles over the ten marker intervals, and worst per-test
absolute error):

| fetch/data | RTL total | before model | before total error | before worst | after model | after total error | after worst |
|---|---:|---:|---:|---:|---:|---:|---:|
| 0 / 0 | 169104 | 169104 | 0.000 % | 0.000 % | 169104 | 0.000 % | 0.000 % |
| 1 / 0 | 197060 | 198308 | +0.633 % (+1248) | 5.357 % | 197060 | 0.000 % | 0.000 % |
| 0 / 1 | 172896 | 172896 | 0.000 % | 0.000 % | 172896 | 0.000 % | 0.000 % |
| 2 / 3 | 236398 | 238888 | +1.053 % (+2490) | 9.310 % | 236398 | 0.000 % | 0.000 % |
| 4 / 4 | 298722 | 301088 | +0.792 % (+2366) | 11.225 % | 298722 | 0.000 % | 0.000 % |

Ibex (`total` over the ten marker intervals and worst per-test absolute error;
the zero-wait muldiv +39 cycles / 1.625 % is the documented 37-vs-38 divide
discrepancy):

| fetch/data | RTL total | before model | before total error | before worst | after model | after total error | after worst |
|---|---:|---:|---:|---:|---:|---:|---:|
| 0 / 0 | 43994 | 44033 | +0.089 % (+39) | 1.625 % | 44033 | +0.089 % (+39) | 1.625 % |
| 1 / 0 | 75014 | 73237 | -2.369 % (-1777) | 11.006 % | 75014 | 0.000 % | 0.000 % |
| 0 / 1 | 47786 | 47825 | +0.082 % (+39) | 1.623 % | 47825 | +0.082 % (+39) | 1.623 % |
| 2 / 3 | 112260 | 113817 | +1.387 % (+1557) | 20.749 % | 112243 | -0.015 % (-17) | 0.162 % |
| 4 / 4 | 185397 | 176017 | -5.059 % (-9380) | 15.882 % | 185395 | -0.001 % (-2) | 0.011 % |

PicoRV32 matches every marker interval at every sweep point. Ibex matches
exactly at fetch=1/data=0 and within 0.162 % worst-test error at the mixed
points (remaining residuals are small redirect/refill timing differences and
the documented divide mismatch, below). At fetch=2/data=3 the only nonzero
per-test differences were call +1 and fib -18 cycles; at fetch=4/data=4 fib -2
cycles.

### Calibration sanity check (Ibex divide discrepancy)

`scripts/calibrate.py` reads the TOML model, the plugin JSON report (rules,
markers, params) and marker-interval ground truth (Verilator output today, JSON
cycle-counter logs for silicon). Run:

```bash
MODEL=models/ibex_small.toml bash scripts/run_qemu.sh \
    wait=0x80000000:0x100000:0:0 out=/tmp/ibex0.json report=off >/tmp/ibex0.log
ibex_sim/tb_ibex_m2_b0_w0 --marker 0x800FFFF0 \
    --wait 0x80000000:0x100000:0:0 fw/bench.bin >/tmp/ibex_rtl0.txt
python3 scripts/calibrate.py models/ibex_small.toml /tmp/ibex0.json /tmp/ibex_rtl0.txt
```

Output (summary):

```
calibrate: ground truth=43994 cycles (10 intervals)
calibrate: model marker intervals=44033 cycles
calibrate: residual (ground_truth - model) = -39 cycles (-0.089%)
interval residuals (largest first):
  5: ground_truth=2400 model=2439 residual=-39
top rules explaining residual (8):
  1. div: hits=39 model_cycles=1482 (38.000/insn) delta=-1/insn predicted_residual=-39 unexplained=+0 [dynamic operand/expression, exact integer per-hit fit]
  ...
top params:
  (none declared)
FLAGGED: rule 'div': 39 hits x -1 cycle/insn = residual -39; documented cost 38.000 -> suggested calibrated_cycles=37
```

The tool automatically isolates the muldiv interval and flags the divide rule:
39 executions of a documented 38-cycle divide (37 stall cycles + 1) versus 37
cycles in RTL. The documented cost remains untouched; a `calibrated_cycles`
value would be recorded separately.

### Sandboxed datasheet2timing procedure

1. Create a throw-away directory or container containing only the allowed
   inputs: `agents.md`, locally extracted datasheet pages (never committed),
   the example timing descriptions, `plugin/cyclemodel.c` header comment,
   `scripts/tmc.py`, `scripts/check_sources.py`, `scripts/redact_sources.py`,
   `scripts/trace.sh` and `scripts/coverage.sh`. Do not mount independent
   reference descriptions, expected answers, traces or coordinator notes.
2. Extract only the relevant vendor pages locally with
   `python3 scripts/extract_pages.py <manual.pdf> <first> <last>
   datasheets/<core>_pages.txt`; pass that file to the agent as its datasheet
   text.
3. Have the agent write a draft TOML using the documented schema, including
   `[fetch]`/`[bus]` assumptions and `kind = "conflict"` `[[param]]` ranges
   whenever table and prose disagree. Run `scripts/check_sources.py`,
   `scripts/trace.sh` and `scripts/coverage.sh` inside the sandbox; ensure no
   quotation is missing and coverage is reported.
4. Before copying the draft back to the repository, run
   `scripts/redact_sources.py <draft> <text> models/core/<core>.toml` and
   verify with `scripts/check_sources.py`; never commit the vendor text or
   unredacted quotations.
5. Outside the sandbox, assemble the core/SoC split (`models/core/<core>.toml`
   + `models/soc/<core>.toml`), run `CORE=<core> bash scripts/sweep.sh`
   against Verilator and run `scripts/calibrate.py` with the plugin JSON and
   RTL markers to produce residuals and a separate calibration report. The
   final model is accepted on architecture/datasheet provenance; calibration
   values are recorded separately as `calibrated_cycles` and never overwrite
   documented bounds.

### Why `timectl=on` runs at ~1x wall-clock real time

Investigation of QEMU 11.1.4 (`plugins/api-system.c`, `util/qemu-timer.c`,
`system/cpu-timers.c`, `accel/tcg/tcg-accel-ops.c`):

- `qemu_plugin_update_ns()` calls `qemu_clock_advance_virtual_time(dest)`.
- Without `-icount`, TCG leaves `AccelOpsClass.get_virtual_clock` unset
  (`tcg_accel_ops_init()` only installs `icount_get` when `icount_enabled()`),
  so `qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL)` falls back to `cpu_get_clock()`,
  which is the host monotonic clock (`get_clock()` plus VM offset).
- `qemu_clock_advance_virtual_time()` loops `while (clock < dest)`: it advances
  the virtual clock through `qemu_virtual_clock_set_ns()`, which is a no-op for
  non-icount TCG (`cpus_set_virtual_clock()` has no setter), runs timers and
  re-reads the host clock. It therefore busy-waits until host wall time
  catches up with the target simulated timestamp.
- Because the plugin calls this at every quantum with `dest = cycles / hz`, a
  100 MHz model is paced to 100 MHz of wall time: `timectl=on` is effectively a
  real-time simulator (and burns host CPU in the waiting loop); `timectl=off`
  skips the call and exposes pure plugin overhead.

Measured on `fw/bench_loop.elf` (55.8 M guest instructions, current model):
`timectl=on` wall 2.17 s (simulated 203,400,104 cycles = 2.034 s at 100 MHz,
user 2.41 s/sys 1.20 s because of the busy wait) versus `timectl=off` wall
1.17 s with the same cycle count (no pacing). The Phase 1 steady benchmark
showed the same effect (2.1 s on vs 1.1 s off; the ratio is dictated by modeled
wall time, not plugin compute). To decouple simulated time from wall time in
future work, either avoid requesting time control when not needed, or run QEMU
with `-icount` so `get_virtual_clock` is the icount clock rather than host
monotonic time.

### Remaining limitations after Phase 2

- The Ibex 37-vs-38 divide discrepancy is detected and reported by
  `calibrate.py`, but intentionally not silently baked into the documented
  `cycles` formula; it stays in the documented-vs-calibrated report until a
  coordinator accepts a separate `calibrated_cycles`.
- Ibex redirect/refill timing has small residuals at mixed fetch/data wait
  states (worst 0.162 %, 18 cycles on fib at 2/3) because branch/jump target
  refill is approximated by the generic redirect cursor rather than modeling
  the full prefetch-buffer signal state.
- `[fetch]`/`[bus]` parameters are architectural assumptions (marked
  `assumed = true`) and do not model caches, branch predictors, dual-issue or
  compressed-instruction fetch corner cases beyond width-aligned word reuse.
- `scripts/check_sources.py` still needs locally extracted vendor PDF text;
  the repository intentionally ships no manual text. The contradiction rule is
  implemented and covered synthetically in `check_phase2.py`.

## Phase 3: Minimal Mainline QEMU Remote-Port Proxy, Closed-Loop SystemC/SIL Kit & Level 4 Demo

Date: 2027-01-01. Phase 3 adds a tiny isolated QEMU patch series, an external
SystemC TLM-2.0/standalone peer, a conformance suite and an unmodified-ELF
flat-vs-timed demo. No file under `target/`, `tcg/`, `accel/`, `softmmu/`,
`vl.c` or `docs/level4_vecu_agent.md` was modified.

### Tool availability before building peers

| Component | Status |
|---|---|
| QEMU 11.1.4 source + `build-qemu/` | present, patched and rebuilt (`qemu-system-riscv32`) |
| `riscv64-unknown-elf-gcc` | present (`~/.local/bin/riscv64-unknown-elf-gcc` -> xPack RISC-V GCC 15.2.0 under `$HOME/local/riscv`) |
| Verilator, Python 3, CMake, Ninja, Git | present |
| SystemC | present: 3.0.3 under `$HOME/local/systemc` (`SYSTEMC_HOME` or default local-prefix detection; `SystemCLanguage` CMake target, TLM-2.0 headers) |
| SIL Kit | present: 5.0.8 under `$HOME/local/silkit` (`$SILKIT_ROOT` or default local-prefix detection; `bin/sil-kit-registry`, `lib/libSilKit.so`); `SILKIT_ROOT` was unset in the environment, so scripts use the standard local prefix |
| `libsystemctlm-soc` | **missing** (no headers/library); the SystemC peer uses standard SystemC TLM-2.0 `simple_target_socket`/`simple_initiator_socket` + `b_transport()` directly, guarded CMake integration still allows swapping in `libsystemctlm-soc` |

### QEMU patch series (`patches/qemu-11.1.4/`)

Two `git format-patch` commits against the pristine QEMU 11.1.4 source snapshot
(local base tag `qemu-11.1.4-base`, commit `c2dc91454`):

1. `0001-hw-misc-add-minimal-Unix-socket-Remote-Port-proxy-de.patch` —
   self-contained `hw/misc/rp_proxy.c` (SysBusDevice, `MemoryRegionOps` with
   `read_with_attrs`/`write_with_attrs` for `MEMTX_ERROR`, one `qemu_irq`,
   Unix-socket client/reader thread, synchronous timestamp hooks, async IRQ/DMA
   bottom halves, clean shutdown exit notifier), `include/hw/misc/rp_proxy.h`,
   and Kconfig/meson registration.
2. `0002-hw-riscv-virt-add-opt-in-rp-proxy-socket-machine-att.patch` — opt-in
   `-machine virt,rp-proxy-socket=<path>` attachment at MMIO base `0x10002000`
   (4 KiB) with PLIC source 12; unchanged machine when the property is absent.

Diffstat (`git diff --stat qemu-11.1.4-base..HEAD` and
`git apply --stat patches/qemu-11.1.4/*.patch`):

```
 hw/misc/Kconfig            |   3 +
 hw/misc/meson.build        |   1 +
 hw/misc/rp_proxy.c         | 878 +++++++++++++++++++++++++++++++++++++++++++++
 hw/riscv/Kconfig           |   1 +
 hw/riscv/virt.c            |  33 ++
 include/hw/misc/rp_proxy.h |  18 +
 include/hw/riscv/virt.h    |   1 +
 7 files changed, 935 insertions(+)
```

Forbidden-path check (zero matches):

```bash
git diff --name-only qemu-11.1.4-base..HEAD | grep -E '^(target|tcg|accel|softmmu)/|^vl\.c$'
# -> no output (NONE)
```

`git am` verification on a fresh detached worktree of the QEMU 11.1.4 base:

```bash
git -C qemu-11.1.4 worktree add --detach .work/qemu-am-test qemu-11.1.4-base
cd .work/qemu-am-test
git am ../../patches/qemu-11.1.4/*.patch
# GIT_AM_OK
# be770003e hw/misc: add minimal Unix-socket Remote-Port proxy device
# 0a42979ee hw/riscv/virt: add opt-in rp-proxy-socket machine attachment
# c2dc91454 QEMU 11.1.4 baseline
```

The QEMU `riscv32` target was then rebuilt from the patched tree with
`ninja -C build-qemu qemu-system-riscv32`; the existing
`bash scripts/run_checks.sh` still exits 0.

### Wire protocol and timestamp coupling

`docs/rp_proxy.md` (written first) specifies the clean-room minimal framing:
16-byte little-endian header (`magic 'RPX1'`, type, flags, seq, length) and
HELLO/HELLO_ACK, READ/READ_RESP, WRITE/WRITE_RESP, async INTERRUPT, SYNC/SYNC_RESP
and optional DMA_WRITE/READ frames. Licensing boundary: plugin and
`patches/qemu-11.1.4/` are GPL-2.0-or-later; `cosim/`, `fw_rp/`, `scripts/` and
docs are Apache-2.0; no SystemC Remote-Port or libsystemctlm-soc code is copied.

`plugin/cyclemodel.c` (with `plugin/rp_proxy_hooks.h`) resolves the exported
`rp_proxy_timing_register` / `rp_proxy_timing_sync` symbols and registers exact
`get_cycles`/`get_hz`/`advance_cycles` hooks. Every MMIO READ/WRITE gets the
exact plugin cycle/ns timestamp synchronously; the peer response delay is
applied through `advance_cycles()` before QEMU returns to the guest. `rp=on`
registers the TB conditional SYNC callback even with `timectl=off`, and
SYNC_RESP delays also advance the plugin counter. No QEMU clock/icount code
was touched.

### Conformance test (`bash scripts/test_rp_proxy.sh`)

Run with the patched QEMU, `models/picorv32.toml`, and the unmodified
`fw_rp/rp_test.elf` (no plugin marker, no firmware test hooks). All modes test
READ/WRITE real register values (`ID=0x52500001`, scratch write/read), bus error
(`MEMTX_ERROR` -> RISC-V load access fault, peer status=1), INTERRUPT ->
PLIC -> guest ISR, DMA_WRITE into guest RAM, clean peer exit and socket removal:

```text
cosim: built cosim/build/rp_peer
cosim: built cosim/build/sc_rp_peer (SystemC)
cosim: built cosim/build/sc_silkit_monitor (SIL Kit node bridge)
== standalone peer: base READ/WRITE, bus error, ISR, DMA, SYNC
base: ok total=12764 insns=3112 syncs=25 reads=17 writes=16
== delayed peer response advances plugin cycle counter
delay: ok requests=33 plugin_delay=1650 total_delta=1650 (insn jitter 0)
== SYNC quantum alignment + SYNC response delay advances plugin cycles
sync: ok syncs=25 min_delta=500 sync_delay_total=175
== SystemC TLM-2.0 peer (b_transport delay 100 ns = 10 cycles)
systemc: ok requests=33 syncs=25 plugin_delay=330
== SIL Kit node-boundary bridge (SystemC peer publishes transactions/IRQs)
  SILKIT_MONITOR events=8 expected=5
test_rp_proxy: OK (all conformance checks passed, clean shutdown)
```

Key assertions enforced by the script:

* base run: all firmware PASS lines, real ID/scratch values, bus-error status,
  raise/ack interrupt levels, DMA_WRITE + response, SYNC timestamps exactly
  `cycle`/`ns` aligned, first SYNC >= quantum and every SYNC delta >= 500
  cycles, plugin sync count equals peer sync count, plugin delay 0.
* delay run (`--delay-cycles 50`): plugin `delay_cycles` exactly equals
  `requests * 50` (1650), the plugin total increases over the baseline by the
  synchronous delay plus only the small bounded-wait-loop instruction jitter
  caused by asynchronous IRQ/BH delivery (0 instructions in this run, so
  `total_delta=1650`), i.e. peer responses synchronously advance the
  guest/plugin virtual time.
* SYNC run (`--sync-delay-cycles 7`): plugin `delay_cycles` exactly equals
  `sync_count * 7` (175) and plugin sync count equals peer sync count; SYNC
  timestamps remain monotonic with quantum-aligned spacing.
* SystemC run (`--delay-ns 100`): b_transport returns 10 cycles per access,
  plugin delay equals `requests * 10` (330), and every peer log event has
  `sc_ns == qemu_ns` (SystemC kernel advanced to the exact QEMU timestamp
  before `b_transport`).
* SIL Kit run: registry + monitor + SystemC peer with `--silkit-name`; monitor
  received 8 node-boundary events (expected >= 5) on `<topic>/tx`.
* every case waits for the peer to exit and verifies its socket path is gone.

The CMake build was also verified without SIL Kit (`-SILKIT_ROOT` unset:
`sc_rp_peer` builds SystemC-only; `rp_peer` always builds). `libsystemctlm-soc`
is absent, so that adapter was not built/tested; no results are fabricated for
it.

### Killer end-to-end Level 4 demo (`bash scripts/demo_level4.sh`)

Same unmodified ELF `fw_rp/rt_demo.elf`
(sha256 `541d27c2e448341939c3308ad976e5ba2de2233a4f25c9c3097f49504311d3a0`)
and same external SystemC TLM-2.0 peer configured identically for both runs:
`--hz 100000000 --delay-ns 200 --watchdog-cycles 30000` (b_transport 200 ns =
20 cycles at 100 MHz, peer timer/watchdog active; firmware has Task A
peripheral transaction, Task B deterministic compute workload, periodic peer
timer external IRQ through PLIC, watchdog kick each period, normal sifive_test
exit; no markers/test hooks).

```text
=== Level 4 closed-loop demo (timectl=off + rp_proxy + external peer)
ELF: .../fw_rp/rt_demo.elf  sha256=541d27c2e448341939c3308ad976e5ba2de2233a4f25c9c3097f49504311d3a0
Peer: SystemC TLM-2.0 mock peer (b_transport 200 ns = 20 cycles @ 100 MHz)
Peer args: --hz 100000000 --delay-ns 200 --watchdog-cycles 30000
Models: models/flat.toml (baseline) vs models/picorv32.toml + wait=2:2 (fetch/data)

--- Run A: flat 1-cycle baseline
exit=0 wall=55ms
RT_DEMO start
RT_DEMO PASS iterations=0x00000004 ticks=0x00000004 cycle=0x000000000000d559
plugin: CYCLES total=54883 insns=54283 time_ns=548830 cycles_min=54883 cycles_max=54883 cycles_driven=54883 RP syncs=54 delay_cycles=600
flat-ok: passes inside budget, timer_irqs=4 watchdog_kicks=5 cycles=54883 sim_ms=0.549

--- Run B: PicoRV32 datasheet model + fetch/data wait states + peer b_transport delay
exit=1 (guest reported failure) wall=57ms
RT_DEMO start
RT_DEMO FAIL deadline_overrun cycle=0x0000000000006874 iter=0x00000000
plugin: CYCLES total=29838 insns=3221 time_ns=298380 cycles_min=29838 cycles_max=29838 cycles_driven=29838 RP syncs=29 delay_cycles=240
timed-fail: deadline_overrun at exact cycle=0x6874 (26740) = 267400 ns
  timer IRQ at cycle=13103 (13103) ns=131030 level=1
  timer IRQ at cycle=26178 (26178) ns=261780 level=1
  plugin cycles=29838 insns=3221 sim_ms=0.298

--- Speed probe: timectl=off + rp_proxy on the same timed model/peer (fw/bench_loop.elf)
speed: simulated=3.187s wall=1.382s simulated/wall=2.31x cycles=318715928 insns=55823184 (timectl=off avoids the non-icount busy wait)

demo_level4: OK (flat passed; timed run caught deadline overrun with exact timestamp; clean shutdown)
```

Run A (flat, 1-cycle model) completes all four periodic tasks within the 12,000
cycle timer period/watchdog budget and prints PASS. Run B (PicoRV32 datasheet
model `models/picorv32.toml` + `wait=0x80000000:0x100000:2:2` fetch/data bus
wait states + 200 ns SystemC `b_transport` delay) has the second timer IRQ
(cycle 26178, 261780 ns) fire while Task B is still executing; the guest ISR
catches the real deadline overrun and reports the exact peer cycle timestamp
`0x6874` = 26740 cycles = 267400 ns in this run. The exact failure cycle and
flat completion time can shift by up to about one SYNC quantum (1000 cycles
here) between runs because the peer interrupt is delivered at a TB/system
scheduling boundary, but the timestamp in the failure line is always the exact
peer cycle at the ISR; both runs use the same ELF hash and peer and shut down
cleanly with the peer exiting and socket removed.

The speed probe confirms the closed-loop path is not pegged to 1x wall-clock
time: 318,715,928 modeled cycles = 3.187 s simulated at 100 MHz ran in 1.382 s
wall time (2.31x faster than real time), because `timectl=off` avoids
`qemu_plugin_update_ns()`'s non-icount host-clock busy wait.

### Phase 3 limitations

- The rp_proxy timing hook advances the plugin's cycle counter for vCPU 0; the
  conformance/demo firmware is single-hart. Multi-hart rp_proxy cycle stamping
  and per-vCPU delay accounting are not implemented yet.
- MMIO transactions are strictly synchronous: the vCPU blocks while the peer
  handles a request, and one request is outstanding at a time. There is no
  non-blocking split-transaction queue or shared-memory fast path.
- DMA is sized to 256-byte frames and executed through a main-loop bottom half;
  guest RAM is accessed with `address_space_read/write`, while peripheral MMIO
  still goes through READ/WRITE frames.
- The SIL Kit node-boundary bridge currently publishes SystemC peer
  transactions/interrupt/watchdog events on `<prefix>/tx` (observation at the
  node boundary); closed-loop stimulus/response control uses the Remote-Port
  Unix socket, not SIL Kit.
- `libsystemctlm-soc` was not installed in this environment. The SystemC
  peer was built and tested with stock SystemC 3.0.3 TLM-2.0 sockets; a
  libsystemctlm-soc adapter remains untested.
- Existing QEMU clock/timer devices that still use `QEMU_CLOCK_VIRTUAL` are
  host-monotonic without `-icount`, so this closed-loop path uses the peer's
  timer peripheral/PLIC external IRQ for modeled deadlines rather than QEMU's
  CLINT/RTC wall-clock timers.
- The demo catches a deadline overrun; the peer watchdog is armed and kicked
  each period (and its expiry IRQ path exists) but the failure occurs at the
  earlier timer deadline in the timed run. The guest failure exits QEMU with
  status 1 (`sifive_test` fail finisher); clean shutdown of peer/socket is still
  verified.
- The QEMU patch series is pinned to 11.1.4; future rebases follow the
  one-page checklist in `docs/qemu_rebase.md`.

## Phase 4: Packaging, Fast CI, Rebase Checklist & Public-Release Refresh

Date: 2027-01-01. Phase 4 adds reproducible packaging, a fast CI script and
workflow, the one-page QEMU rebase checklist, and refreshes `README.md`,
`LICENSE.md`, `NOTICE` and this log for public readers. No file under
`target/`, `tcg/`, `accel/`, `softmmu/`, `vl.c`, `agents.md` or
`docs/level4_vecu_agent.md` was modified, and no vendor manual text was added.

### Container packaging (`Containerfile`, `.dockerignore`)

`Containerfile` uses `ubuntu:24.04` and installs the RISC-V toolchain,
Verilator, CMake/Ninja, QEMU build dependencies and Python venv/pip. It builds:

* QEMU 11.1.4 from the pinned tarball, initialised as a local git baseline and
  patched with `git am patches/qemu-11.1.4/*.patch` (also automated by
  `scripts/setup.sh qemu`);
* `plugin/libcyclemodel.so`;
* Verilator harnesses for PicoRV32 and Ibex;
* firmware `fw/`, `fw_rp/`;
* standalone `cosim/rp_peer`;
* the fast CI script and standalone-peer conformance test as a build smoke test.

SystemC and SIL Kit are **not redistributed**; the default `cyclemodel` stage
(and default `final` target) builds without them. A clearly separated
`optional-cosim` stage expects user-supplied prefixes under
`third_party/systemc` and `third_party/silkit`, sets `SYSTEMC_HOME`/`SILKIT_ROOT`
and rebuilds the plugin/peers, running the SystemC/SIL Kit conformance test and
Level 4 demo; `SYSTEMC_HOME`/`SILKIT_ROOT` build args are also documented.

Environment check for building the image:

```text
docker: missing
podman: missing
hadolint: missing
buildah: missing
```

Therefore **the image was not built or smoke-tested in this environment**;
no build result is claimed. Static verification was performed instead:
`Containerfile` parsed with stages `base`, `cyclemodel`, `optional-cosim`,
`final`, valid Dockerfile instructions, balanced quotes, no unterminated
continuations, and no hardcoded absolute user-home paths. `.dockerignore`
excludes ignored build trees, QEMU/RTL clones, generated firmware/ELF/map/JSONL/
socket files, `.git` and `datasheets/*.txt|pdf`. The `optional-cosim` stage was
not built because the environment has no Docker and SystemC/SIL Kit are not
redistributed; the native SystemC and SIL Kit tests were built and run directly
as shown below.

### Fast CI script and workflow

`scripts/ci_fast.sh` runs without rebuilding QEMU:

1. `py_compile` over `scripts/*.py` (14 files);
2. `scripts/tmc.py` validation/compilation of all 10 shipped TOML models in
   `models/`, `models/core/` and `models/soc/`, plus synthetic `extends` +
   `[fetch]`/`[bus]` + `[[memory]]` + conflict-param checks and rejection of
   one-source conflicts, unknown keys and cycles;
3. synthetic `check_sources.py` / `redact_sources.py` round-trip (multi-line
   `sources = [...]`, memory/fetch/default/rule provenance, quote removal,
   hashed page refs, re-check, bad-quote rejection);
4. `diff_runs.py` text/folded/Chrome-trace smoke test and `calibrate.py`
   residual/flagging smoke test (`FLAGGED: rule 'div' ... calibrated_cycles=37`);
5. standalone `rp_peer` build into a temporary directory and a Python wire
   smoke test (HELLO/ACK, ID read, WRITE/READ scratch, SYNC, clean EOF exit and
   socket removal); skipped cleanly if cmake/gcc are absent;
6. `git apply --numstat` diffstat and forbidden-path check on
   `patches/qemu-11.1.4/*.patch` (`2 patches, 7 files, +935/-0; forbidden
   paths: NONE`);
7. `scripts/check_disasm.py` when `build-qemu/` target and
   `plugin/libcyclemodel.so` are present (skipped otherwise).

`.github/workflows/ci.yml` invokes `bash scripts/ci_fast.sh` on push and pull
request with `permissions: contents: read` and an Apache-2.0 header. The
workflow was not run on GitHub from this environment; the same script was run
locally.

Post-cleanup local run (`bash scripts/ci_fast.sh`, exit 0):

```text
== [1/7] Python syntax (py_compile)
py_compile: ok (14 files)
== [2/7] tmc.py schema: all models, core/soc extends, conflict params
tmc: ok (10 shipped models + synthetic extends/conflict checks)
== [3/7] check_sources.py + redact_sources.py round-trip
sources/redact: ok (quotes checked, redacted, re-checked, bad quote rejected)
== [4/7] diff_runs.py + calibrate.py unit/smoke checks
diff_runs/calibrate: ok (text/folded/trace diff + residual flagging)
== [5/7] rp_wire.h / standalone rp_peer build + protocol smoke
cosim: built /tmp/ci_fast.*/cosim-build/rp_peer
cosim: built /tmp/ci_fast.*/cosim-build/sc_rp_peer (SystemC)
cosim: built /tmp/ci_fast.*/cosim-build/sc_silkit_monitor (SIL Kit node bridge)
rp peer smoke: ok (HELLO/READ/WRITE/SYNC, clean shutdown)
== [6/7] QEMU patch series: forbidden paths + diffstat
patches: 2 patches, 7 files, +935/-0; forbidden paths: NONE
  hw/misc/Kconfig (+3/-0)
  hw/misc/meson.build (+1/-0)
  hw/misc/rp_proxy.c (+878/-0)
  hw/riscv/Kconfig (+1/-0)
  hw/riscv/virt.c (+33/-0)
  include/hw/misc/rp_proxy.h (+18/-0)
  include/hw/riscv/virt.h (+1/-0)
== [7/7] QEMU disassembly snapshot
riscv: ok (21 instructions)
ci_fast: OK
```

### QEMU rebase checklist, README and licensing refresh

- `docs/qemu_rebase.md` is the one-page checklist for the next QEMU release:
  fresh baseline, `git am`, forbidden-path/diffstat checks, rebuild
  `qemu-system-riscv32`, plugin hook verification,
  `run_checks.sh` (including `check_disasm.py`), `test_rp_proxy.sh`,
  `demo_level4.sh` and `bench_speed.sh --mode steady`.
- `scripts/bench_speed.sh` is a thin convenience wrapper for
  `scripts/bench_speed.py`.
- `README.md` leads with the exact flat-vs-timed demo, the Phase 2
  wait-state accuracy table (PicoRV32 0.000 %, Ibex 0.162 %/0.011 %), the
  RISC-V speed comparison, and the Phase 3 faster-than-real-time result
  (2.31x; later validation run 2.43x). It documents `[fetch]` provenance (core
  architecture vs. harness memory protocol, no Verilator fitting), quick starts
  for every script and the container, and explicit limitations.
- `LICENSE.md` / `NOTICE` cover `patches/qemu-11.1.4/`,
  `plugin/rp_proxy_hooks.h`, `cosim/`, `fw_rp/`, `Containerfile`,
  `.dockerignore`, `.github/` and the optional SystemC/SIL Kit peers. No vendor
  manual text is distributed; `datasheets/` text remains local-only.
- No hardcoded absolute user-home paths remain in tracked files; scripts use
  `$HOME/local`, `SYSTEMC_HOME` and `SILKIT_ROOT`.

### Phase 4 validation runs

`bash scripts/ci_fast.sh`: exit 0 (output above).

`bash scripts/run_checks.sh`: exit 0. Key results (post-cleanup):

```text
PicoRV32 sweep: 0/0, 1/0, 0/1, 2/3, 4/4 all total error 0.000 %, worst 0.000 %
Ibex sweep: 0/0 +0.089 % (worst 1.625 %), 1/0 0.000 %, 0/1 +0.082 %
            (worst 1.623 %), 2/3 -0.015 % (worst 0.162 %), 4/4 -0.001 %
            (worst 0.011 %)
IDENTICAL marker cycle counts (encoding vs. mnemonic PicoRV32)
QEMU disassembly snapshot: riscv: ok (21 instructions)
phase1: ok (windows+JSON, single-run min/max, spread, diff/trace, cross-TB pairing)
phase2: ok (fetch/bus, extends core/soc, memory, conflict provenance/calibration, redaction)
```

`bash scripts/test_rp_proxy.sh`: exit 0 (path prefix shortened):

```text
== standalone peer: base READ/WRITE, bus error, ISR, DMA, SYNC
base: ok total=12764 insns=3112 syncs=25 reads=17 writes=16
== delayed peer response advances plugin cycle counter
delay: ok requests=33 plugin_delay=1650 total_delta=3249 (insn jitter 533)
== SYNC quantum alignment + SYNC response delay advances plugin cycles
sync: ok syncs=30 min_delta=500 sync_delay_total=210
== SystemC TLM-2.0 peer (b_transport delay 100 ns = 10 cycles)
systemc: ok requests=33 syncs=29 plugin_delay=330
== SIL Kit node-boundary bridge (SystemC peer publishes transactions/IRQs)
  SILKIT_MONITOR events=8 expected=5
test_rp_proxy: OK (all conformance checks passed, clean shutdown)
```

The exact plugin delay counter remains `requests * delay` (1650 cycles for
33 x 50); async IRQ/BH delivery adds small instruction-count jitter to total
cycles (533 instructions in this run, 0 in the Phase 3 run) while the timed
measurement is exact.

`bash scripts/demo_level4.sh`: exit 0 (path prefix shortened; this is the
Phase 4 final run quoted in `README.md`):

```text
=== Level 4 closed-loop demo (timectl=off + rp_proxy + external peer)
ELF: .../fw_rp/rt_demo.elf  sha256=541d27c2e448341939c3308ad976e5ba2de2233a4f25c9c3097f49504311d3a0
Peer: SystemC TLM-2.0 mock peer (b_transport 200 ns = 20 cycles @ 100 MHz)
Peer args: --hz 100000000 --delay-ns 200 --watchdog-cycles 30000
Models: models/flat.toml (baseline) vs models/picorv32.toml + wait=2:2 (fetch/data)

--- Run A: flat 1-cycle baseline
exit=0 wall=52ms
RT_DEMO start
RT_DEMO PASS iterations=0x00000004 ticks=0x00000004 cycle=0x000000000000e4f9
plugin: CYCLES total=58883 insns=58283 time_ns=588830 cycles_min=58883 cycles_max=58883 cycles_driven=58883 RP syncs=58 delay_cycles=600
flat-ok: passes inside budget, timer_irqs=4 watchdog_kicks=5 cycles=58883 sim_ms=0.589

--- Run B: PicoRV32 datasheet model + fetch/data wait states + peer b_transport delay
exit=1 (guest reported failure) wall=53ms
RT_DEMO start
RT_DEMO FAIL deadline_overrun cycle=0x0000000000007054 iter=0x00000000
plugin: CYCLES total=31854 insns=3445 time_ns=318540 cycles_min=31854 cycles_max=31854 cycles_driven=31854 RP syncs=31 delay_cycles=240
timed-fail: deadline_overrun at exact cycle=0x7054 (28756) = 287560 ns
  timer IRQ at cycle=13103 (13103) ns=131030 level=1
  timer IRQ at cycle=28194 (28194) ns=281940 level=1
  plugin cycles=31854 insns=3445 sim_ms=0.319

--- Speed probe: timectl=off + rp_proxy on the same timed model/peer (fw/bench_loop.elf)
speed: simulated=3.187s wall=1.310s simulated/wall=2.43x cycles=318675098 insns=55815018 (timectl=off avoids the non-icount busy wait)
```

The Phase 3 run reported `deadline_overrun` at exact cycle `0x6874` = 26740
cycles = 267400 ns and 2.31x speed; the Phase 4 run reported `0x7054` = 28756
cycles = 287560 ns and 2.43x. The difference is the documented async
SYNC-quantum phase; in both runs the failure timestamp is the exact peer cycle
at the ISR, and clean peer exit/socket removal was verified.

### Remaining limitations before public release

- **Container image not built here:** `docker`/`podman`/`buildah`/`hadolint`
  are absent, so only static syntax/context checks were possible. The Ubuntu
  24.04 apt packages are pinned by base image tag rather than exact apt version
  locks; use a digest or snapshot mirror if bit-reproducible images are needed.
  The optional `optional-cosim` stage was not built here; native SystemC 3.0.3
  and SIL Kit 5.0.8 tests passed outside the container.
- **GitHub Actions not executed remotely:** the workflow invokes the locally
  verified `scripts/ci_fast.sh`; the first push/PR run should be checked.
- **Carried Phase 3 limitations:** single-hart `rp_proxy` timing hook (plugin
  accounting itself is per-vCPU scoreboard), blocking one-outstanding-request
  MMIO, 256-byte BH DMA, SIL Kit node-boundary publisher/observer rather than
  closed-loop transport, no `libsystemctlm-soc` adapter, QEMU
  `QEMU_CLOCK_VIRTUAL` timers host-monotonic without `-icount` (peer timer/PLIC
  used for modeled deadlines), demo deadline-overrun occurs before watchdog
  expiry, and QEMU patch series pinned to 11.1.4 (use `docs/qemu_rebase.md`).
- **Time/timing scope:** no caches, branch predictors, bus contention, store
  buffers, dual issue or WCET certification; Ibex documented 37-vs-38 divide
  discrepancy remains visible and flagged by `calibrate.py`; `[fetch]`/`[bus]`
  parameters remain architectural assumptions marked `assumed = true`.

## Pre-Release Audit: Determinism, Demo GIF & Rename

Date: 2027-01-01. This section records the pre-release audit before the first
public push. No file under `target/`, `tcg/`, `accel/`, `softmmu/`, `vl.c`,
`agents.md` or the untracked local `docs/level4_vecu_agent.md` was modified.
The canonical repository URL is `https://github.com/jrvrc/openvecu` (renamed
from the earlier repository name); `origin` points to
`https://github.com/jrvrc/openvecu.git`, and tracked files use `openvecu`.

### Determinism investigation: `insn jitter` and demo cycle shifts

Phase 3 recorded `delay: total_delta=1650 (insn jitter 0)` while Phase 4
recorded `total_delta=3249 (insn jitter 533)`. Repeating
`scripts/test_rp_proxy.sh` three times before any fix produced:

- run 1 (failed): base `total=14726 insns=3766 syncs=29`; the delay case's
  cross-run check `total > btotal` failed although `plugin_delay=1650` was
  exact;
- run 2 (passed): base `total=12764 insns=3112 syncs=25`, delay
  `total_delta=1650 (insn jitter 0)`;
- run 3 (passed): base `total=12764 insns=3112 syncs=25`, delay
  `total_delta=3750 (insn jitter 700)`.

Three preliminary `scripts/demo_level4.sh` runs also shifted: flat completion
`cycle=0xdd29`/`0xe111`/`0xdd29` (57025/61025/57025 plugin cycles), timed
failure `0x6c64`/`0x704d`/`0x6c64`, and speed 1.98x/2.01x/2.15x.

**Root cause.** `rp_proxy` receives peer `INTERRUPT` and `DMA_*` frames on its
socket reader thread, queues them and schedules a QEMU main-loop bottom half
(`qemu_bh_schedule`); the BH runs asynchronously on the main loop thread. The
firmware waits for those events with bounded busy-spin loops
(`fw_rp/rp_test.c` waits for the ISR and polls DMA completion; `fw_rp/rt_demo.c`
spins `while (ticks == t)` waiting for the peer timer interrupt). Host
scheduling determines how many extra loop instructions execute before the BH
runs, adding CPU steps that cross extra 500/1000-cycle SYNC quanta. The plugin's
synchronous peer-delay counter (`rp_proxy_advance_cycles`) is exact, and the
guest's failure timestamp is the exact peer cycle at the ISR, but instruction
counts and ISR entry cycle vary by about one or two SYNC quanta. This is
inherent to asynchronous main-loop BH delivery plus guest busy-waiting; making
it deterministic would require changing the event-delivery/pacing design or
pacing QEMU to the host clock, not a minimal isolated fix.

**Fix applied.** The delay test in `scripts/test_rp_proxy.sh` no longer asserts
`total > btotal` across two independent spin-wait runs (an invalid cross-run
invariant when jitter can exceed the 1650-cycle peer delay). It still asserts
the exact invariants: every response carries `delay_cycles=50`, the plugin's
`delay_cycles == requests * 50` (1650), and `total > plugin_delay`; the
instruction/total delta is printed as diagnostic. After the fix, three
consecutive conformance runs all exited 0:

```text
run 1: base total=15131 insns=3901 syncs=29; delay plugin_delay=1650 total_delta=-717 (jitter -789);
       sync syncs=25 sync_delay_total=175; systemc requests=33 syncs=25 plugin_delay=330;
       SILKIT_MONITOR events=8 expected=5; test_rp_proxy: OK
run 2: base total=12764 insns=3112 syncs=25; delay plugin_delay=1650 total_delta=1684 (jitter 8);
       sync syncs=28 sync_delay_total=196; systemc requests=33 syncs=31 plugin_delay=330;
       SILKIT_MONITOR events=8 expected=5; test_rp_proxy: OK
run 3: base total=12764 insns=3112 syncs=25; delay plugin_delay=1650 total_delta=1650 (jitter 0);
       sync syncs=25 sync_delay_total=175; systemc requests=33 syncs=25 plugin_delay=330;
       SILKIT_MONITOR events=8 expected=5; test_rp_proxy: OK
```

The demo variation is documented honestly in `README.md` (flat
`0xd559`–`0xe111`, timed failure `0x6c64`–`0x7054`, speed 1.98x–2.43x across
local runs; the exact timestamp always comes from the peer cycle at the ISR).

### Container and workflow verification status

`docker`, `podman`, `buildah` and `hadolint` are still absent in this
environment, so the `Containerfile` was **not built or smoke-tested**; only
static Dockerfile instruction/continuation/stage validation (`base`,
`cyclemodel`, `optional-cosim`, `final`) and `.dockerignore` review were done.
`.github/workflows/ci.yml` states explicitly that it runs fast, container-free
checks only and does not build or test the `Containerfile`. `README.md` carries
the same honest verification-status note (default image builds the standalone C
peer only; optional SystemC/SIL Kit stage needs user-supplied prefixes and was
not built here; native SystemC 3.0.3 and SIL Kit 5.0.8 tests passed outside the
container).

### Demo GIF (`docs/demo_level4.gif`)

Recorded from a real `bash scripts/demo_level4.sh` run via `vhs` 2.0.1 with a
sanitized prompt (`openvecu> demo`) and path (`.../fw_rp/rt_demo.elf`); key
lines are colored in the terminal (green pass/flat-ok, red deadline failure,
amber timed-fail detail, cyan speed line). The GIF is 1000×415, 64,953 bytes,
20 frames, 6,040 ms duration, with the final summary frame held ~3.6 s; frames
were inspected and contain no user paths, hostnames, emails or secrets. The
recorded run showed flat `RT_DEMO PASS cycle=0xe111` (62025 plugin cycles),
timed `deadline_overrun` at exact cycle `0x704d` (28749 = 287490 ns), and speed
2.35× (3.186 s simulated in 1.354 s wall). The GIF is repository output under
Apache-2.0.

### Licensing and attribution audit

SPDX headers were present on authored documentation/config files; remaining
non-header files are the license texts under `LICENSES/`, the Google site
verification token file, and patch `0002` (a diff against GPL QEMU; the patch
series is classified GPL-2.0-or-later in `LICENSE.md`/`NOTICE`, while patch
`0001` carries SPDX headers in its added source files). `plugin/*` and
`patches/qemu-11.1.4/*` remain GPL-2.0-or-later; `ibex_sim/ibex_wrap.sv`
retains the lowRISC copyright/Apache-2.0 notice; all other authored code,
models, peers, firmware, docs, `docs/demo_level4.gif`, Containerfile and CI
are Apache-2.0. No GPL code was copied into Apache-2.0 files, and no
unattributed third-party snippets were found in `cosim/`, `silkit/`, `fw_rp/`
or `scripts/`. The PicoRV32 ISC notice is reproduced in `LICENSES/ISC.txt` and
`NOTICE`. The synthetic quotation/redaction round-trip in `ci_fast.sh` passed.
Versions in `README.md`/`NOTICE` remain QEMU 11.1.4, PicoRV32 `ef203c2`, Ibex
`741f02a`, FuseSoC 2.4.3, Verilator 5.032, SystemC 3.0.3, SIL Kit 5.0.8.

## Repository cleanup (2027-01-02)

Removed the non-RISC-V reference core and its vendor-document-derived timing
description, firmware, verification scripts, extraction report, datasheet
extraction notes and disassembly fixtures. Removed the associated optional
toolchain and disassembly-library build stages/configuration from
`scripts/setup.sh`, `Containerfile`, `.gitignore`, `.dockerignore` and CI,
leaving a single RISC-V QEMU target and PicoRV32/Ibex models. Rewrote
`README.md`, `agents.md`, `docs/validation.md`, `docs/timing_spec.md`,
`docs/qemu_rebase.md`, `docs/engineering_findings.md`,
`docs/research_options.md`, `datasheets/README.md`, `LICENSE.md` and `NOTICE`
to describe only the remaining PicoRV32/Ibex/Level 4 functionality and
licensing. Added the full PicoRV32 ISC license text in `LICENSES/ISC.txt` and
reproduced the copyright and permission notice in `NOTICE` and `LICENSE.md`.

Post-cleanup validation:

- `bash -n scripts/*.sh` and `python3 -m py_compile scripts/*.py`: ok.
- `bash scripts/ci_fast.sh`: exit 0; 14 Python files, 10 shipped models,
  standalone `rp_peer` build/protocol smoke ok, patch series
  `2 patches, 7 files, +935/-0; forbidden paths: NONE`, disassembly snapshot
  `riscv: ok (21 instructions)`.
- `bash scripts/run_checks.sh`: exit 0; PicoRV32 sweep all five wait-state
  points 0.000 %, Ibex sweep unchanged (`0/0 +0.089 %`, `1/0 0.000 %`,
  `0/1 +0.082 %`, `2/3 -0.015 %`, `4/4 -0.001 %`), encoding/mnemonic marker
  counts IDENTICAL, disassembly `riscv: ok (21 instructions)`, `phase1: ok`,
  `phase2: ok`.
- `python3 scripts/check_phase1.py` and `python3 scripts/check_phase2.py`:
  pass; Phase 1 uses a synthetic RISC-V model with a range parameter and
  pairing rule to cover single-run min/mid/max, spread attribution and
  cross-TB pair carry-over.
- No tracked file contains the removed vendor manual, its reference files,
  removed firmware paths, removed scripts or removed build dependencies. The
  untracked `docs/level4_vecu_agent.md` remains untouched.

## Hazard3 integration (2027-01-02)

Added Hazard3 as the third reference core. Hazard3 is Apache-2.0 (Copyright
(C) 2021-2025 Luke Wren), fetched by `scripts/setup.sh` at commit
`8af992930f71a69b0e06c38734c1094f41a05ca0` (tag `v1.1.1`), and not
redistributed in this repository; attribution and the source of the timing
description are in `NOTICE` and `LICENSE.md`.

Configuration used by `hazard3_sim/hazard3_wrap.v`: RV32I+M, no C/A/E or
bitmanip, no debug/PMP/IRQs, 3-stage pipeline, 32-bit AHB5 instruction and
load/store ports, reset vector `0x80000000`, `MULDIV_UNROLL=2`, `MUL_FAST=1`,
`MUL_FASTER=1`, `MULH_FAST=1`, `FAST_BRANCHCMP=1`, branch predictor disabled.
The harness memory model accepts overlapping AHB5 address/data phases and
completes a data phase `1 + wait_states` cycles after acceptance; `--wait
base:size:fetch:data` selects per-region wait states.

### Model, harness and plugin changes

- `models/core/hazard3.toml` follows Hazard3's `instruction_timings.adoc`
  ("Instruction Cycle Counts"): integer computational/CSR 1 cycle; `jal`/
  `jalr` 2; branch 1 not taken / 2 taken; load 1 independent / 2 dependent;
  store 1; `mul`/`mulh*` 1; divide rules parameterized.
- Hazard3 documents `divu`/`remu` = 18 cycles and `div`/`rem` = 18 or 19
  depending on sign correction. The pinned RTL measures 19 cycles for
  `divu`/`remu` and 19 (non-negative dividend) or 20 (negative dividend) for
  signed `div`/`rem`. The model records both readings as `kind = "conflict"`
  parameters (`DIV_SIGNED` 18..20, `DIV_UNSIGNED` 18..19) with
  `documented_cycles` and `calibrated_cycles` preserved separately; the
  default `bound=min` uses the documented lower bound and `bound=max` selects
  the calibrated upper bound. `scripts/calibrate.py` on the zero-wait report
  flags `div_unsigned` 18 -> 19 (alongside equal-hit `jal` and `mulh`, which
  also execute 39 times in this workload).
- Pairing schema/plugin extension: `penalty`, `dependent`, wildcard
  `next = ["*"]`, and `on_prev` (attribute the cost change to the first
  instruction). RISC-V dependency analysis recognizes branch pseudo-ops,
  store address vs. store data, implicit `ra` on `ret`, and `jalr` shorthand.
  Hazard3 uses `load_use` (`prev = ["load"]`, `next = ["*"]`, `penalty = 1`,
  `dependent = true`, `on_prev = true`) so loads take 1 or 2 cycles as
  documented and the bubble is scheduled with the load.
- Fetch model: Hazard3's frontend prefetch FIFO is 2 x 32-bit entries =
  8 bytes (`FIFO_DEPTH = 2`; the extra 16-bit buffer slot is folded away
  without C). Unconditional `jal`/`jalr` rules now mark a redirect for the
  buffered fetch model even when the target is the sequential next
  instruction. A new `[fetch] branch_overlaps_data` option models the first
  data wait state of a memory instruction immediately before an independent
  redirect occupying the redirect bubble (for a conditional branch the credit
  is consumed only when taken).
- `scripts/setup.sh` fetches Hazard3 in `rtl-sources` and builds
  `hazard3_sim/tb_hazard3` in `harnesses`; `scripts/validate.sh` and
  `scripts/run_checks.sh` include `CORE=hazard3`; `.gitignore`/`.dockerignore`
  exclude the fetched RTL and build artifacts.

### Hazard3 wait-state sweep

Same `fw/bench.bin`, markers and `wait=0x80000000:0x100000:F:D` on both sides
(Verilator `hazard3_sim/tb_hazard3`, QEMU with `models/hazard3.toml`). The
"baseline" column is the same model with the `[fetch]`/`[bus]` tables removed
(legacy flat fetch wait states); current uses the two-cursor model.

| fetch/data | RTL total | baseline total / worst | current total / worst |
|---|---:|---:|---:|
| 0 / 0 | 34408 | −0.113 % / 2.669 % | −0.113 % / 2.669 % |
| 1 / 0 | 66974 | −5.078 % / 12.316 % | −0.116 % / 3.641 % |
| 0 / 1 | 37881 | +0.739 % / 7.129 % | −0.103 % / 2.668 % |
| 2 / 3 | 100338 | +3.802 % / 19.968 % | −0.005 % / 2.763 % |
| 4 / 4 | 166485 | −0.079 % / 12.463 % | −0.047 % / 1.864 % |

The only nonzero non-divide workload residuals in the current model are at
2/3: call +3 cycles (+0.082 %) and fib +70 cycles (+0.674 %); all other
non-divide workloads match the RTL exactly at all five points. The muldiv
residual is the documented 18-vs-19 divide mismatch: the 39 `divu`
instructions in `t_muldiv` account for −39 cycles at 0/0 and 0/1, and −78 at
1/0, 2/3 and 4/4 where fetch wait interactions double the per-divide effect.
With the calibrated `bound=max` divide cost (19 cycles for `divu`),
zero-wait and 0/1 become exact and the fetch-wait residual is −39 cycles
(about −1 per `divu`); the model keeps the documented bound by default.

### Microbenchmark findings used for the model (Verilator RTL)

- **Load-use attribution matters under fetch wait states.** A loop with a
  dependent `lw t4, 0(t0); bnez t4, loop` matched exactly at fetch wait
  0/1/2 once the one-cycle bubble was charged to the load (`on_prev`) rather
  than the following branch; independent load+branch loops were exact either
  way.
- **Data wait vs. redirect overlap.** For a memory instruction immediately
  followed by an independent taken branch, the first data wait state is
  hidden (e.g. `addi; sw; bnez` loop: +2 cycles total at data wait 1 instead
  of +64, then +64 per additional wait state). A dependent load followed by
  a taken branch (`lw t4; bnez t4`) does not hide it. The
  `branch_overlaps_data` option reproduces the benchmark sweep exactly.
- **Sequential unconditional jumps still flush.** A loop containing
  `j next` (target = fall-through) exposed missing redirect flushes in the
  buffered fetch model; marking unconditional redirect rules as pending
  redirects made fetch wait states 0/1/2/3/4 exact.
- **Divide latency.** Direct measurement of 64 unrolled `divu`+`addi` pairs
  gave 1282 cycles at zero wait (19 cycles per divide: 1282 vs. 1218 with the
  documented 18-cycle model). Signed `div`/`rem` with a negative dividend
  measured 20 cycles. The conflict parameters keep both the documented and
  measured values auditable.

### Regression checks

`bash scripts/ci_fast.sh`: exit 0 (14 Python files, 13 shipped models,
standalone peer smoke, patch series 2 patches/7 files/+935/-0 with no
forbidden paths, disassembly snapshot 21 instructions).

`bash scripts/run_checks.sh`: exit 0. PicoRV32 sweep remains 0.000 % at all
five points; Ibex sweep remains 0/0 +0.089 %, 1/0 0.000 %, 0/1 +0.082 %,
2/3 −0.015 %, 4/4 −0.001 %; Hazard3 sweep matches the table above; encoding
vs. mnemonic PicoRV32 marker counts remain IDENTICAL; disassembly snapshot,
Phase 1 and Phase 2 checks pass (Phase 2 now also checks the wildcard/
penalty/dependent/on_prev pair directives and `branch_overlaps_data` JSON
metadata).

## SVD-to-config generic RISC-V machine (2027-01-02)

Added the pure config + SVD path for RISC-V chips whose ISA already exists in
QEMU, with zero hand-written per-chip QEMU model code:

- `tests/fixtures/openvecu_demo.svd` is a 100% self-authored Apache-2.0
  synthetic SVD (sha256
  `533daf793264af15a0f8fe8a9f7f92fa2140482904fc1652f703e52b8e0f2546`)
  describing the `fw_rp/` `RP` peripheral, a `SYSCTRL` block (RO/RW/WO/W1C/
  write-once) inside the same 4 KiB window, and a `STUBREG` stub peripheral.
  `tests/fixtures/openvecu_demo_board.toml` supplies the board metadata.
- `scripts/svd2vecu.py` (stdlib XML `ElementTree` + TOML) emits deterministic
  `chip.toml`, strict flat `chip.cfg`, `regs.json` and `soc.toml`; it strips
  every `<description>` element from every output by default
  (`--keep-descriptions` is opt-in), records the SVD SHA-256/license, rejects
  overlapping regions, missing fields, invalid widths/offsets and unsupported
  `derivedFrom`/clusters/`dim` with clean errors.
- `scripts/svd_stub_peer.py` serves HELLO/READ/WRITE/SYNC over the Remote-Port
  Unix socket from `regs.json`, returning reset values, ignoring RO writes,
  handling WO reads (`zero` or `error`), write-once and `oneToClear` (W1C)
  fields, and logging JSONL with symbolic peripheral/register and changed
  bitfield names.
- `fw_rp/svd_probe.c` is a normal bare-metal ELF (no QEMU markers/hooks) that
  checks reset values and RO/RW/WO/W1C/write-once behavior on `SYSCTRL` plus
  `RP` ID/scratch through the generic machine.
- `patches/qemu-11.1.4/0003-hw-riscv-add-config-driven-openvecu-generic-skeleton.patch`
  adds only `hw/riscv/openvecu_generic.c`, `hw/riscv/Kconfig` (+10) and
  `hw/riscv/meson.build` (+1). Patches 0001 and 0002 are unchanged. The
  machine `-M openvecu-generic,chip=<chip.cfg>[,rp-proxy-socket=<path>]`
  creates a one-hart RISC-V CPU, configured RAM/ROM/Flash regions (local to
  QEMU), SiFive PLIC, SiFive test finisher, 16550 UART, optional `rp_proxy`
  window, and `create_unimplemented_device()` stub windows, with strict
  bounded `chip.cfg` parsing and per-line `error_setg()` diagnostics. Its
  init/boot pattern preserves the QEMU `hw/riscv/virt.c` copyright header
  (SiFive, 2017) under GPL-2.0-or-later.
- `scripts/check_svd2vecu.py` (in `ci_fast.sh`) checks artifacts, zero
  default description leaks, `--keep-descriptions`, `tmc.py` on generated
  `soc.toml`, negative inputs, stub peer RO/RW/WO/W1C/write-once unit logic
  and a Unix-socket protocol smoke test.
- `scripts/test_generic_machine.sh` boots `svd_probe.elf` against
  `svd_stub_peer` and unmodified `fw_rp/rp_test.elf` against `rp_peer` on the
  generated memory map, then checks a malformed `chip.cfg` is rejected.
- `scripts/ci_fast.sh` now starts with a green-only tracked-file audit: it
  fails if any `.pdf`, `.xsd`, `.verbatim.*` or non-fixture `.svd` is present.
  `NOTICE`, `LICENSE.md` and `README.md` carry the updated licensing notes,
  synthetic-SVD statement and one-line trademark disclaimer; no vendor SVD or
  Arm/CMSIS schema is tracked.

Validation results (`bash scripts/ci_fast.sh`, exit 0):

```text
== [1/9] green-only tracked-file audit (pdf/xsd/verbatim/svd)
green-only files: ok (121 paths; only tests/fixtures/openvecu_demo.svd allowed)
== [2/9] Python syntax (py_compile)
py_compile: ok (17 files)
== [3/9] tmc.py schema: all models, core/soc extends, conflict params
tmc: ok (13 shipped models + synthetic extends/conflict checks)
== [4/9] check_sources.py + redact_sources.py round-trip
sources/redact: ok (quotes checked, redacted, re-checked, bad quote rejected)
== [5/9] diff_runs.py + calibrate.py unit/smoke checks
diff_runs/calibrate: ok (text/folded/trace diff + residual flagging)
== [6/9] rp_wire.h / standalone rp_peer build + protocol smoke
rp peer smoke: ok (HELLO/READ/WRITE/SYNC, clean shutdown)
== [7/9] svd2vecu.py + svd_stub_peer.py checks (no QEMU)
svd2vecu: ok (artifacts, stripper, tmc overlay, negatives, stub peer RO/RW/WO/W1C/write-once)
== [8/9] QEMU patch series: forbidden paths + diffstat
patches: 3 patches, 9 files, +2004/-0; forbidden paths: NONE
== [9/9] QEMU disassembly snapshot
riscv: ok (21 instructions)
ci_fast: OK
```

Other required runs, all exit 0:

```text
bash scripts/run_checks.sh: PicoRV32 0/0,1/0,0/1,2/3,4/4 = 0.000 %/0.000 %;
  Ibex 0/0 +0.089 % (worst 1.625 %), 1/0 0.000 %, 0/1 +0.082 %, 2/3 -0.015 %
  (worst 0.162 %), 4/4 -0.001 % (worst 0.011 %); Hazard3 0/0 -0.113 %, 1/0
  -0.116 %, 0/1 -0.103 %, 2/3 -0.005 %, 4/4 -0.047 %; encoding/mnemonic
  IDENTICAL; riscv: ok (21 instructions); phase1: ok; phase2: ok

bash scripts/test_rp_proxy.sh: base: ok total=12780 insns=3116 syncs=25
  reads=17 writes=16; delay: ok requests=33 plugin_delay=1650; sync: ok
  syncs=30 sync_delay_total=210; systemc: ok requests=33 plugin_delay=330;
  SILKIT_MONITOR events=8 expected=5; test_rp_proxy: OK

bash scripts/test_generic_machine.sh: stub-peer: ok events=38 symbolic
  SYSCTRL RO/RW/WO/W1C/write-once verified; rp_peer: ok events=41 RP_TEST
  PASS; malformed chip.cfg rejected cleanly; test_generic_machine: OK

bash scripts/demo_level4.sh: flat RT_DEMO PASS cycle=0xd941 (55883 cycles);
  timed deadline_overrun at exact cycle 0x6c64 (27748 = 277480 ns); speed
  probe 3.187 s simulated in 1.437 s wall (2.22x); demo_level4: OK
```

Patch series verification:

```text
git apply --stat patches/qemu-11.1.4/*.patch:
  3 patches, 9 files, +2004/-0; forbidden target/ tcg/ accel/ softmmu/ vl.c: NONE
fresh detached worktree of qemu-11.1.4-base + git am patches/qemu-11.1.4/*.patch:
  git am rc=0; 3 commits applied cleanly
```

Remaining limitations of this addition: one hart only; RISC-V skeleton only
(other ISA families are future work); fixed 16550 UART/PLIC/SiFive-test
address blocks and no device tree/CLINT/ACLINT models; `rp_proxy` is one 4 KiB
window with one IRQ line; `svd_stub_peer.py` serves one connection without
interrupt/DMA emulation; the SVD subset rejects `derivedFrom`, clusters, `dim`
arrays, 64-bit registers and modified-write modes other than `oneToClear`;
there is no cycle-timing comparison for the generic machine (the timing overlay
is a `soc.toml` skeleton validated by `tmc.py`, with wait states marked
`assumed = true`); no QEMU core files were modified.

## Declarative peripheral behavior (`behavior.toml`), `datasheet2periph` and real Ibex timer RTL validation (2027-01-02)

Added the third Apache-2.0 pillar outside QEMU: a strict, safe declarative
peripheral behavior DSL, integrated with the Remote-Port stub peer and
differentially validated against a real open-source Verilator RTL peripheral.
Zero files under `patches/qemu-11.1.4/`, `plugin/`, `target/`, `tcg/`,
`accel/`, `softmmu/` or `vl.c` were changed (`patches` remains 3 commits,
9 files, +2004/-0).

- **Specification and agent:** `docs/behavior_spec.md` defines version 1 of
  the TOML schema (provenance defaults, `[peripheral.<NAME>]`, `on_write`,
  `on_read`, `timer`, `watchdog`, `irq`, action ops, bounded delay ranges,
  `kind = "conflict"` with at least two sources, `external = "silkit:..."` /
  `"systemc:..."` escape hatch, scheduling order, logging, non-goals).
  `docs/datasheet2periph_agent.md` is a separate Apache-2.0 agent
  specification (it does not modify `agents.md`): docs/register-map-only
  information barrier (never `.sv` RTL), allowed tools, contradiction-as-range
  policy, optional virtual-time polling bring-up loop and verification
  criteria. `scripts/check_sources.py` now walks behavior rule/action/on_expire
  sources as well as timing sources; `scripts/redact_sources.py` works on the
  same `source`/`sources` lines without breaking existing timing TOMLs.
- **Safe engine:** `scripts/behavior_engine.py` (stdlib only) parses
  expressions with Python `ast` and a strict allowlist (integer/boolean
  constants, `val`/`reg`/`cycle`, `REG.value`, `REG.FIELD`, timer/watchdog
  pseudo attributes, arithmetic/bitwise/comparison/boolean ops, ternary);
  calls, lambdas, comprehensions, subscripts, dunder attributes, strings and
  unknown names are rejected; there is no `eval()`, `exec()` or dynamic
  import. It validates unknown peripherals/registers/fields, duplicate
  timer/watchdog/rule names, invalid IRQ lines, illegal delay ranges, missing
  source, bad conflict provenance and expression/runtime limits. The
  discrete-event scheduler implements `--bound min|mid|max`, delayed
  `set`/`clear`/`toggle`/`copy`/`write` actions, read-to-clear/`return_expr`/
  `auto_inc`/`set`, periodic/oneshot/compare timers (with optional high-half
  and prescaler registers), watchdog kick/reload/expiry events, IRQ level
  evaluation with exact edge cycles and an external-peripheral handler API.
- **Peer integration:** `scripts/svd_stub_peer.py` adds `--behavior <toml>`
  and `--bound min|mid|max`. It advances the engine with the QEMU plugin's
  exact `READ`/`WRITE`/`SYNC` virtual `cycle` timestamps (no host wall-clock
  sleeps), emits `RP_MSG_INTERRUPT` frames (`irq:u32, level:u32, cycle:u64,
  ns:u64`) when IRQ levels change, and logs symbolic `rule_fired`,
  `action_scheduled`, `action_applied`, `timer_expire`, `watchdog_expire`,
  `behavior_event`, `irq_edge` and `interrupt` JSONL events. Without
  `--behavior` its existing register behavior/logging is unchanged.
- **Synthetic fixture and fast checks:** `tests/fixtures/openvecu_demo.svd`
  (new sha256
  `e3872aaec7adf17336e0e28f61a74f170c9f2bf0722aa0146be83709191e69ea`)
  extends the self-authored SYSCTRL block with `TIMER_CTRL`, `TIMER_PERIOD`,
  `TIMER_COUNT`, `TIMER_STATUS` (W1C/read-to-clear), `WDOG_CTRL`,
  `WDOG_TIMEOUT`, `WDOG_KICK` and `WDOG_STATUS` while preserving all prior
  registers. `tests/fixtures/openvecu_demo_behavior.toml` (sha256
  `81b28c43084a98b17af6bf644cfc5a9c1d2d9cc81b791df52205080d579dba6a`)
  models a 4..6-cycle delayed `COMMAND` handshake → `STATUS.LOCKED`, a
  periodic timer with read-to-clear `TIMER_STATUS.PENDING`, IRQ line 12 with
  `CTRL.IRQ_EN` mask, and a watchdog kick/reload/`watchdog_reset` rule.
  `scripts/check_behavior.py` covers all three bounds, exact delay/timer/IRQ/
  watchdog cycles, conflict provenance, all action ops and on_read helpers,
  20 negative/security cases (`__import__`, attribute calls, dunder attributes,
  `eval`, unknown registers/fields, missing source, invalid IRQ line, duplicate
  timers, bad delay ranges, unknown keys/version, external misuse, width
  mismatch), external hatch behavior, `check_sources`/`redact_sources`
  round-trip on behavior TOML, and a full Unix-socket peer protocol test
  verifying INTERRUPT framing (cycles 209/210, ns = cycle×10) and symbolic
  JSONL logs. It is wired into `scripts/ci_fast.sh`.
- **End-to-end generic machine:** `fw_rp/behavior_probe.c` (new
  `behavior_probe.elf`; existing `rp_test.elf`, `rt_demo.elf`, `svd_probe.elf`
  sources unchanged) exercises delayed handshake set/clear, timer IRQ through
  PLIC source 12 into the guest ISR, read-to-clear, and watchdog kicks followed
  by expiry over `rp_proxy`. `scripts/test_behavior_demo.sh` boots it on
  `-M openvecu-generic,chip=...` with the cyclemodel plugin and
  `svd_stub_peer.py --behavior --bound mid`, then verifies from the peer log
  that the delayed action applied at `write_cycle+5`, timer expiry occurred at
  `enable_cycle+256`, IRQ edges/interrupt frames occurred at exact timer and
  read-to-clear cycles, and the watchdog expired at `last_kick_cycle+20000`.
- **Real open-RTL peripheral validation:** selected the Ibex simple-system
  example timer `ibex/shared/rtl/timer.sv` at pinned Ibex commit
  `741f02acd1a9dddf5d4ce04a7274b97a04b60264`. Upstream file header:
  `Copyright lowRISC contributors`, `SPDX-License-Identifier: Apache-2.0`
  (checked `ibex/LICENSE`, Apache License 2.0); no new third-party repo is
  fetched and no upstream RTL is vendored. `periph_sim/ibex_timer_wrap.sv`
  (Apache-2.0, upstream notice preserved), `periph_sim/tb_ibex_timer.cpp` and
  `periph_sim/build_periph.sh` replay a deterministic scripted trace of
  `(cycle, READ/WRITE, offset, wdata)` through the real Verilator RTL and log
  `(cycle, rdata, err, irq)`. `models/peripherals/ibex_timer_regs.json`
  (sha256 `d6f7506af18b0a77e6b4a718ce681d43add818d193232b0fd88bed94f28ae40c`)
  and `models/peripherals/ibex_timer_behavior.toml` (sha256
  `64fbf595f9e22efa80dfc729fe6ec18f71be17798e89337699d60d87eee7aa65`) were
  authored from the Ibex `examples/simple_system/README.md` System Memory Map
  (mtime 0x30000, mtimeh 0x30004, mtimecmp 0x30008, mtimecmph 0x3000C) and
  standard RISC-V machine-timer semantics (Privileged Spec 1.11 §3.1.10),
  with `assumed = true` for the registered one-cycle interrupt output; they
  contain no vendor prose and no RTL copy.
- **Doc-vs-RTL discrepancy found and recorded:** the pinned Ibex timer RTL
  keeps its interrupt asserted once the compare condition has been met and
  clears it only on a compare-register write, whereas the documented RISC-V
  machine-timer level semantics deasserts when `mtime < mtimecmp`.
  `models/peripherals/ibex_timer_behavior.toml`
  keeps the documented level semantics (not silently tuned); the main trace
  (which does not lower `mtime` below `mtimecmp` while the IRQ is high) is
  identical, and a separate discrepancy trace in `verify_behavior_rtl.py`
  confirms and prints the mismatch: on lowering `mtime` below `mtimecmp` the
  documented model deasserts the IRQ at cycle 13, while the pinned RTL keeps
  it asserted until the `mtimecmp` write at cycle 16 (documented-model edges
  `[(1,1),(2,0),(7,1),(13,0),(32,1)]` vs RTL
  `[(1,1),(2,0),(7,1),(16,0),(32,1)]`).

Validation results, all exit 0 (2027-01-02):

```text
bash scripts/ci_fast.sh:
  green-only files: ok (135 paths; only tests/fixtures/openvecu_demo.svd allowed)
  py_compile: ok (20 files)
  tmc: ok (13 shipped models + synthetic extends/conflict checks)
  sources/redact: ok; diff_runs/calibrate: ok
  rp peer smoke: ok (HELLO/READ/WRITE/SYNC, clean shutdown)
  svd2vecu: ok (artifacts, stripper, tmc overlay, negatives, stub peer RO/RW/WO/W1C/write-once)
  behavior: ok (fixture delayed/timer/irq/watchdog, bounds, conflict provenance, action ops,
    AST/security negatives, external hatch, JSONL/interrupt peer protocol)
  patches: 3 patches, 9 files, +2004/-0; forbidden paths: NONE
  riscv: ok (21 instructions)
  ci_fast: OK

bash scripts/run_checks.sh: exit 0
  PicoRV32 0/0,1/0,0/1,2/3,4/4 = 0.000 %;
  Ibex 0/0 +0.089 % (worst 1.625 %), 1/0 0.000 %, 0/1 +0.082 %, 2/3 -0.015 %
  (worst 0.162 %), 4/4 -0.001 % (worst 0.011 %);
  Hazard3 0/0 -0.113 %, 1/0 -0.116 %, 0/1 -0.103 %, 2/3 -0.005 %,
  4/4 -0.047 %; encoding/mnemonic IDENTICAL; riscv: ok (21 instructions);
  phase1: ok; phase2: ok

bash scripts/test_rp_proxy.sh: OK
  base: ok total=12764 insns=3112 syncs=25 reads=17 writes=16
  delay: ok requests=33 plugin_delay=1650 total_delta=1650 (insn jitter 0)
  sync: ok syncs=25 min_delta=500 sync_delay_total=175
  systemc: ok requests=33 syncs=25 plugin_delay=330
  SILKIT_MONITOR events=7 expected=5; test_rp_proxy: OK

bash scripts/test_generic_machine.sh: OK
  svd2vecu: 3 peripherals, 33 registers, descriptions stripped
  stub-peer: ok events=38 symbolic SYSCTRL RO/RW/WO/W1C/write-once verified
  rp_peer: ok events=41 RP_TEST PASS; malformed chip.cfg rejected cleanly

bash scripts/test_behavior_demo.sh: OK
  behavior demo: ok events=825 handshake=824->+5
  timer=2791->3047->clear@3854 watchdog_kick=20161->expire@40161
  cycles=42509 insns=10867
  test_behavior_demo: OK (behavior.toml driven handshake, timer IRQ, watchdog over rp_proxy)

bash scripts/validate_behavior_rtl.sh: OK
  ibex_timer main trace: IDENTICAL reads=25 irq_edges=11 cycles=298 rtl_final_irq=1
  irq transitions: [(1,1),(8,0),(15,1),(16,0),(35,1),(38,0),(43,1),(46,0),(47,1),(50,0),(215,1)]
  ibex_timer discrepancy probe: CONFIRMED
    documented level model edges: [(1,1),(2,0),(7,1),(13,0),(32,1)]
    pinned RTL edges:             [(1,1),(2,0),(7,1),(16,0),(32,1)]
    lowering mtime below mtimecmp: engine deasserts at cycle 13, RTL latches
    until an mtimecmp write at cycle 16
  verify_behavior_rtl: OK (every read value and IRQ cycle matched)
  validate_behavior_rtl: OK (real Verilator RTL trace matched; discrepancy probe reported)

bash scripts/demo_level4.sh: OK
  flat RT_DEMO PASS cycle=0xe8e1 (59883 cycles), timer_irqs=4 watchdog_kicks=5
  timed deadline_overrun at exact cycle 0x704d=28749 (287490 ns), timer IRQs at
  13103 and 27186, plugin cycles=31847 insns=3424
  speed probe simulated=3.188 s wall=1.264 s simulated/wall=2.52x
  demo_level4: OK (flat passed; timed run caught deadline overrun with exact timestamp; clean shutdown)
```

Guardrail checks:

```text
git status -- patches/qemu-11.1.4 plugin agents.md docs/level4_vecu_agent.md -> empty
patches/qemu-11.1.4: 3 patches, 9 files, +2004/-0; forbidden QEMU core paths: NONE
green-only guard: only tests/fixtures/openvecu_demo.svd is a tracked SVD;
  no .pdf/.xsd/.verbatim.* or vendored third-party repo added
new files: Apache-2.0; fetched Ibex timer RTL remains under upstream
  Apache-2.0 (lowRISC) at pinned commit 741f02a, not vendored
```

Remaining limitations of this addition: `behavior.toml` covers MMIO-visible
behavior (delayed actions, read side effects, timers, watchdogs, IRQs) only;
DMA/USB/Ethernet/CAN-FD/FIFO/bus-master protocols need `external` bridges; the
stub peer serves one connection without DMA; the real-RTL check currently
covers the Ibex example timer only, and its documented-level-vs-RTL interrupt
latch discrepancy is deliberately left visible; the DSL adds no QEMU code.
