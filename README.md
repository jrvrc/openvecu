<!-- Copyright (c) 2026 jrvrc -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# openvecu

**Fast, open-source, datasheet-driven timing for Level 4 vECUs on mainline QEMU.**

[![CI](https://github.com/jrvrc/openvecu/actions/workflows/ci.yml/badge.svg)](https://github.com/jrvrc/openvecu/actions/workflows/ci.yml)
[![License: GPL-2.0-or-later / Apache-2.0](https://img.shields.io/badge/license-GPL--2.0--or--later%20%2F%20Apache--2.0-blue.svg)](LICENSE.md)
[![QEMU 11.1.4](https://img.shields.io/badge/QEMU-11.1.4-informational.svg)](docs/qemu_rebase.md)

`openvecu` turns mainline QEMU into a fast, timing-aware virtual ECU (vECU)
for bare-metal microcontroller firmware. It runs **unmodified target-compiled
ELFs**, charges documented instruction and memory wait-state costs from
provenance-backed timing descriptions with `[min, max]` bounds, and
couples peripherals closed-loop to SystemC TLM-2.0 or standalone peers through
a minimal Remote-Port proxy patch on QEMU 11.1.4. No QEMU `target/`, `tcg/`,
`accel/`, `softmmu/`, `vl.c` or `agents.md` file is modified.

![Same unmodified ELF: flat 1-cycle baseline passes while timed PicoRV32 + SystemC vECU catches deadline overrun](docs/demo_level4.gif)

*The same ELF and the same SystemC TLM-2.0 peer: flat 1-cycle baseline passes,
timed PicoRV32 + wait-state + peer-delay model catches a real deadline overrun
with an exact cycle timestamp.*

## Overview

- **Three-TOML MCU model, all Apache-2.0 outside QEMU:** `chip.toml` /
  `regs.json` describe the register map from an SVD (`svd2vecu.py`),
  `timing.toml` describes instruction/memory timing (`datasheet2timing`), and
  `behavior.toml` describes peripheral register behavior (`on_write`/`on_read`,
  timers, watchdogs, IRQs, bounded delays and provenance) with a strict
  allowlisted AST evaluator — no `eval`/`exec`, no QEMU edits. See
  [`docs/behavior_spec.md`](docs/behavior_spec.md) and
  [`docs/datasheet2periph_agent.md`](docs/datasheet2periph_agent.md).
- **Closed-loop, faster than real time:** `bash scripts/demo_level4.sh` runs
  one unmodified ELF (`fw_rp/rt_demo.elf`,
  sha256 `541d27c2e448341939c3308ad976e5ba2de2233a4f25c9c3097f49504311d3a0`)
  against a flat baseline and the timed PicoRV32 + wait-state model with a
  SystemC TLM-2.0 peer (`b_transport` 200 ns = 20 cycles at 100 MHz). The flat
  run passes; the timed run catches `deadline_overrun` at exact peer cycle
  `0x704d` (28749 cycles = 287490 ns). The speed probe ran at **2.35×**
  simulated/wall time in the recorded demo (3.186 s simulated in 1.354 s;
  1.98×–2.43× across local validation runs).
- **Datasheet accuracy, not fitting:** after the two-cursor fetch/exec model,
  PicoRV32 is **0.000 %** total/worst error at all five fetch/data wait-state
  points; Ibex is **0.162 %** worst at 2/3 and **0.011 %** worst at 4/4;
  Hazard3 matches the RTL exactly on every non-divide workload at 0/0, 0/1,
  1/0 and 4/4 (worst 0.674 % at 2/3), while its documented 18-vs-19 divide
  mismatch is left visible and recorded separately as `calibrated_cycles`.
- **Fast plugin:** RISC-V steady-state `timectl=off` throughput improved from
  **47.810 → 49.893 MIPS** (+4.4 %) over 55,800,035 guest instructions on
  `fw/bench_loop.elf`; stock QEMU is 54.825 MIPS and `timectl=on` stays paced
  at ~26.3 MIPS on the same build.
- **Small, isolated QEMU delta:** three `git format-patch` commits, 9 files,
  +2004/−0; zero edits under QEMU core directories. GPL-2.0-or-later only for
  the plugin and QEMU patches; Apache-2.0 for models, peers, firmware, scripts,
  docs and CI.

**Note:** PicoRV32, Ibex and Hazard3 are reference examples that prove the
method — not a closed list of supported chips.

| Headline result | Measured value |
|---|---|
| Level 4 flat baseline | PASS, `cycle=0xe111`, 62025 plugin cycles, 4 timer IRQs, 5 watchdog kicks, 0.620 ms simulated |
| Level 4 timed model | `deadline_overrun` at exact cycle `0x704d` = 28749 = 287490 ns; timer IRQs at 13103 and 27186; 0.342 ms simulated |
| Level 4 speed probe | 3.186 s simulated in 1.354 s wall = **2.35×** (`timectl=off`, PicoRV32 + wait=2:2 + SystemC peer) |
| PicoRV32 wait-state sweep | worst error 11.225 % → **0.000 %** (all 5 points exact) |
| Ibex wait-state sweep | worst error 20.749 % → **0.162 %** (2/3); 15.882 % → **0.011 %** (4/4); 1/0 total −2.369 % → **0.000 %** |
| Hazard3 wait-state sweep | worst error 19.968 % → **0.674 %** (2/3, fib); max 3.641 % (1/0, documented divide mismatch); non-divide exact at 0/0, 0/1, 1/0, 4/4 |
| RISC-V steady speed | 47.810 → **49.893 MIPS** (+4.4 %), 55,800,035 instructions |
| QEMU patch footprint | 3 patches, 9 files, +2004/−0, `target/` `tcg/` `accel/` `softmmu/` `vl.c` untouched |

## How openvecu compares to other options

All options below run unmodified target ELF binaries. The table compares timing fidelity, closed-loop I/O, QEMU fork burden and licensing.

| Approach | Timing / uncertainty | Closed-loop I/O | QEMU fork & license | Best for |
|---|---|---|---|---|
| **Stock QEMU** (`-icount`) | Flat; none | Built-in models only (no TLM-2.0) | None; GPL-2.0-or-later | Fast functional CI and broad ISA coverage |
| **Renode** | Constant `PerformanceInMips` scalar; none | 800+ models, SocketCAN/host I/O | N/A; permissive | MCU boards, multi-node functional tests |
| **QBox (libqemu) / `Xilinx/qemu` Remote-Port** | QEMU `-icount` flat by default; none | Full TLM-2.0 / SystemC (IRQ, DMA, time sync) | Heavy out-of-tree fork; BSD-3/MIT wrapper + GPL-2.0 QEMU | SoC/TLM-2.0 virtual platforms |
| **Commercial Level 4 VDKs** (e.g. Synopsys, Cadence, vendor Fast Models) | Vendor-backed, up to cycle-approx./accurate; proprietary / NDA | Production TLM-2.0, CAN/Eth, tooling | N/A; expensive per seat, NDA | OEM sign-off and production virtual ECUs |
| **Verilator RTL** | Cycle-exact ground truth (if RTL exists); exact | Native RTL / testbench | N/A; permissive | Open cores when trading speed for 100 % accuracy |
| **openvecu** (this repo) | Unmodified ELF; datasheet 2-cursor fetch/exec (0.000 % PicoRV32, ≤0.162 % Ibex, ≤0.674 % non-divide Hazard3); explicit `[min, max]` bounds + hashed page refs | SystemC TLM-2.0 + SIL Kit bridge via minimal `rp_proxy` | 3 commits / +2004 lines / 0 core edits; GPL-2.0-or-later QEMU side / Apache-2.0 tooling | Fast, open, timing-aware Level 4 vECUs and CI without NDAs |

*Trade-offs at a glance:* `openvecu` is **not** trying to replace Renode's 800+ peripheral library, Verilator's cycle-exact RTL ground truth, or NDA-backed commercial VDKs for sign-off. It fills the gap between timing-blind open emulators and expensive commercial models when you want unmodified target binaries, transparent datasheet-backed timing with explicit uncertainty bounds, and closed-loop SystemC/SIL Kit co-simulation on mainline QEMU.

## Wait-state accuracy vs. Verilator RTL

Same firmware, same Verilator RTL markers, same `wait=0x80000000:0x100000:F:D`
on both sides (`CORE=picorv32|ibex|hazard3 bash scripts/sweep.sh`). Errors are
over the ten marker intervals; "worst" is the worst per-workload absolute
error. Baseline is the zero-wait instruction-only model; current adds the
two-cursor fetch/exec wait-state model.

| Core | fetch/data | RTL total cycles | baseline total / worst | current total / worst |
|---|---|---:|---:|---:|
| PicoRV32 | 0 / 0 | 169104 | 0.000 % / 0.000 % | **0.000 % / 0.000 %** |
| PicoRV32 | 1 / 0 | 197060 | +0.633 % / 5.357 % | **0.000 % / 0.000 %** |
| PicoRV32 | 0 / 1 | 172896 | 0.000 % / 0.000 % | **0.000 % / 0.000 %** |
| PicoRV32 | 2 / 3 | 236398 | +1.053 % / 9.310 % | **0.000 % / 0.000 %** |
| PicoRV32 | 4 / 4 | 298722 | +0.792 % / 11.225 % | **0.000 % / 0.000 %** |
| Ibex | 0 / 0 | 43994 | +0.089 % / 1.625 % | +0.089 % / 1.625 % |
| Ibex | 1 / 0 | 75014 | −2.369 % / 11.006 % | **0.000 % / 0.000 %** |
| Ibex | 0 / 1 | 47786 | +0.082 % / 1.623 % | +0.082 % / 1.623 % |
| Ibex | 2 / 3 | 112260 | +1.387 % / 20.749 % | **−0.015 % / 0.162 %** |
| Ibex | 4 / 4 | 185397 | −5.059 % / 15.882 % | **−0.001 % / 0.011 %** |
| Hazard3 | 0 / 0 | 34408 | −0.113 % / 2.669 % | **−0.113 % / 2.669 %** |
| Hazard3 | 1 / 0 | 66974 | −5.078 % / 12.316 % | **−0.116 % / 3.641 %** |
| Hazard3 | 0 / 1 | 37881 | +0.739 % / 7.129 % | **−0.103 % / 2.668 %** |
| Hazard3 | 2 / 3 | 100338 | +3.802 % / 19.968 % | **−0.005 % / 2.763 %** |
| Hazard3 | 4 / 4 | 166485 | −0.079 % / 12.463 % | **−0.047 % / 1.864 %** |

The remaining Ibex zero-wait residual is the single documented divide mismatch;
the mixed-wait residuals are small redirect/refill differences in the generic
prefetch model. The Hazard3 residual is its documented 18-vs-19 divide timing
(the model runs at the documented lower bound by default; `bound=max` selects
the RTL-calibrated upper bound, and all non-divide workloads are exact except
call +0.082 % and fib +0.674 % at 2/3). `[fetch]`/`[bus]` values are
architectural assumptions marked `assumed = true` — PicoRV32's single-word
prefetch overlapping multi-cycle ALU execution, Ibex's 2-stage pipeline and
3-word prefetch FIFO, Hazard3's 3-stage pipeline with its 2-entry 32-bit
prefetch FIFO and AHB5 ports, and the harness/board memory protocol — and were
**not** fitted to Verilator. Caches, branch predictors, dual issue and bus
contention are not modeled.

## Plugin speed: before vs. after instruction coalescing

`bash scripts/bench_speed.sh --mode steady` (`fw/bench_loop.elf`,
55,800,035 guest instructions, median of 3 runs; QEMU 11.1.4, Verilator 5.032,
xPack RISC-V GCC 15.2.0):

| RISC-V steady scenario | before MIPS | after MIPS | change |
|---|---:|---:|---:|
| stock QEMU (no plugin) | 54.825 | 54.825 | noise |
| plugin `timectl=on` | 26.3 | 26.3 | noise (paced to simulated time) |
| plugin `timectl=on`, `wait=2:3` | — | — | paced to simulated time |
| plugin `timectl=off` | 47.810 | **49.893** | **+4.4 %** |

Short-run numbers are startup-dominated (~64 ms per process) and are recorded
in [`docs/validation.md`](docs/validation.md). The plugin-only speedup is
measured with `timectl=off`; `timectl=on` paces to simulated time as explained
above.

## Architecture

```text
Mainline QEMU 11.1.4 (GPL-2.0-or-later)
  + patches/qemu-11.1.4/  : 3 commits, 9 files, +2004/-0
  + 0 edits under target/ tcg/ accel/ softmmu/ vl.c
  + hw/riscv/openvecu_generic.c: config+SVD skeleton machine (chip.cfg)
  │
  ├─ plugin/cyclemodel.c  (GPL-2.0-or-later, QEMU plugin API)
  │    exact cycle counter · datasheet rules · [fetch]/[bus] · min/max
  │    per-vCPU scoreboard · JSON reports · optional legacy SIL Kit bridge
  │
  └─ hw/misc/rp_proxy.c   (GPL-2.0-or-later, isolated patch)
       MMIO 0x10002000 (4 KiB), virt property rp-proxy-socket=<path>,
       PLIC IRQ 12, Unix socket client + reader thread
            │
            │  clean-room Remote-Port subset (docs/rp_proxy.md):
            │  HELLO · READ/WRITE · INTERRUPT · SYNC · 256-byte DMA
            ▼
   cosim/sc_rp_peer (SystemC TLM-2.0 b_transport)  or  cosim/rp_peer (C)
            │
            └─ optional SIL Kit node-boundary publisher (<prefix>/tx)
```

All RAM and Flash stay local inside QEMU; only peripheral MMIO crosses the
Unix socket. `cyclemodel.c` (`rp=on`) resolves `rp_proxy_timing_register` and
`rp_proxy_timing_sync` from the QEMU binary and supplies exact `get_cycles`,
`get_hz` and synchronous `advance_cycles` hooks, so a peer response delay or
SYNC delay advances guest/plugin time immediately. No QEMU core clock/icount
file is touched. [`docs/rp_proxy.md`](docs/rp_proxy.md) is the normative wire
and timestamp contract.

### Three-TOML MCU model (pure Apache-2.0 outside QEMU)

1. `chip.toml` / `chip.cfg` / `regs.json` — SVD + board metadata →
   `scripts/svd2vecu.py`; `openvecu-generic` boots it without per-chip QEMU C.
2. `timing.toml` / `soc.toml` — instruction/memory costs →
   `scripts/tmc.py` + `plugin/cyclemodel.c`.
3. `behavior.toml` — declarative peripheral behavior → `scripts/behavior_engine.py`
   + `scripts/svd_stub_peer.py --behavior`; safe AST expressions, `source` /
   `assumed` / `[min, max]` provenance, `kind = "conflict"` ranges, timers,
   watchdogs, IRQ lines and an `external = "silkit:..." | "systemc:..."` escape
   hatch. It is validated against the real Verilator Ibex example timer in
   `periph_sim/` with `bash scripts/validate_behavior_rtl.sh`; see
   [`docs/behavior_spec.md`](docs/behavior_spec.md) and
   [`docs/datasheet2periph_agent.md`](docs/datasheet2periph_agent.md).

## Supported chips — and adding any other core or MCU

`openvecu` is not limited to the three reference examples. Support falls into
three tiers, depending on what QEMU and the timing description already cover.

### Tier 1: Core and machine already exist in QEMU

Examples include other RISC-V cores, Arm, PowerPC, MIPS, Xtensa, and
TriCore 1.3–1.6.1 in mainline QEMU (with TC39x/TC4Dx in `qemu-aurix`).

1. Extract the relevant manual pages with `scripts/extract_pages.py` and build
   the timing description from documented instruction costs.
2. Create `models/core/<core>.toml` for the core timing rules and
   `models/soc/<chip>.toml` for the SoC memory map overlay. The existing
   `models/soc/*.toml` files use a path relative to `models/soc/`, for example
   `extends = "../core/<core>.toml"`.
3. Validate with `scripts/tmc.py`, `scripts/check_sources.py`, and optionally
   compare against RTL/silicon with `scripts/calibrate.py`.

`rp_proxy` is currently wired as an opt-in option on RISC-V `virt`
(`-machine virt,rp-proxy-socket=<path>`). Attaching it to another machine takes
a small `SysBusDevice` patch modeled on the `hw/riscv/virt.c` hunk in
`patches/qemu-11.1.4/`.

### Tier 2: ISA is in QEMU, but the specific MCU/SoC memory map is not

For RISC-V chips, adding a new chip whose ISA already exists in QEMU can be
pure configuration plus an SVD — no hand-written per-chip QEMU C code:

1. Write or provide an SVD and a small board TOML (`name`, `arch`, `cpu`,
   `core_model`, `hz`, memories, `plic`, `rp_proxy` vs `stub` lists).
2. Run `python3 scripts/svd2vecu.py --svd <file.svd> --board <board.toml>
   --out-dir <dir>` to emit `chip.toml`, strict flat `chip.cfg`, `regs.json`
   and an `soc.toml` timing overlay skeleton; see
   [`docs/chip_manifest.md`](docs/chip_manifest.md) for the schema and SVD
   licensing hygiene.
3. Boot `-M openvecu-generic,chip=<chip.cfg>[,rp-proxy-socket=<path>]`:
   RAM/ROM/Flash stay local in QEMU, declared `rp_proxy` windows cross the
   socket, and `stub` windows use `create_unimplemented_device()`.
4. Use `scripts/svd_stub_peer.py` for register-level peripheral behavior from
   `regs.json` (RO/RW/WO/W1C/write-once), optionally with
   `--behavior <behavior.toml> --bound min|mid|max` for declarative delayed
   actions, read side effects, timers, watchdogs and IRQ/interrupt frames
   ([`docs/behavior_spec.md`](docs/behavior_spec.md), agent workflow in
   [`docs/datasheet2periph_agent.md`](docs/datasheet2periph_agent.md)), or
   attach a real peer. Validate `soc.toml` with `scripts/tmc.py` and run
   `bash scripts/test_generic_machine.sh` and
   `bash scripts/test_behavior_demo.sh` on the synthetic fixtures.

For other machines/ISAs, clone the closest `hw/<arch>/` SoC as a new machine
and wire a thin bootable skeleton: CPU plus exact Flash/SRAM/TCM
`MemoryRegion`s and the interrupt controller (GIC, PLIC or CLIC), then add
missing peripherals with `create_unimplemented_device()`, attach
`hw/misc/rp_proxy.c` for external peripheral models, register the machine in
`Kconfig`/`meson.build`/`configs/devices/<arch>-softmmu/default.mak`, and add
the timing TOML as in Tier 1.

### Tier 3: ISA is not in mainline QEMU yet

For an ISA such as Renesas RH850, first check for an existing fork (the way
`qemu-aurix` covers newer TriCore variants). If none exists, add
`target/<arch>/` with `decodetree`, registers, exceptions, GDB XML and
`configs/targets/<arch>-softmmu.mak`, then follow Tiers 2 and 1.

**Practical note:** tight datasheet-only `[min, max]` bounds are easiest on
deterministic in-order MCUs. Superscalar or deep-cache cores produce wider
intervals unless calibrated against RTL or silicon.

## Quick start

### Native quick start

```bash
# Already-built workspace: 60-second tour
bash scripts/demo_level4.sh        # flat pass vs. timed deadline overrun + speed probe
bash scripts/test_rp_proxy.sh      # conformance: registers, bus error, IRQ, DMA, SYNC
bash scripts/test_generic_machine.sh # SVD->config generic machine + stub/rp peers
bash scripts/test_behavior_demo.sh # behavior.toml handshake/timer IRQ/watchdog over rp_proxy
bash scripts/validate_behavior_rtl.sh # behavior.toml vs real Verilator Ibex timer RTL
bash scripts/ci_fast.sh            # fast schema/provenance/tool/peer/behavior/patch checks
bash scripts/run_checks.sh         # full regression: time control, sweeps, feature checks
```

Fresh machine setup:

```bash
sudo apt install -y build-essential ninja-build pkg-config libglib2.0-dev libpixman-1-dev \
    libslirp-dev zlib1g-dev flex bison python3-venv python3-pip cmake \
    gcc-riscv64-unknown-elf verilator
bash scripts/setup.sh        # stages: tools qemu rtl-sources ibex-sources \
                             #         plugin harnesses firmware cosim
```

`scripts/setup.sh` pins **QEMU 11.1.4**, PicoRV32 at
`ef203c2`, Ibex at `741f02a`, Hazard3 at `8af9929`, and FuseSoC 2.4.3, and
skips stages already done.
It fetches into this directory or `$HOME/local`; nothing needs root beyond the
system packages. On a fresh QEMU tarball, the `qemu` stage initialises a local
git baseline and applies `patches/qemu-11.1.4/*.patch` via `git am`.

### Container

The [`Containerfile`](Containerfile) pins Ubuntu 24.04's RISC-V toolchain
and Verilator, QEMU 11.1.4 with `patches/qemu-11.1.4/` applied via `git am`,
the plugin, Verilator harnesses, firmware (`fw/`, `fw_rp/`) and the standalone
`cosim/rp_peer`, then runs `ci_fast.sh` and `test_rp_proxy.sh`. SystemC and
SIL Kit are **not redistributed**; the default image builds the standalone C
peer only.

```bash
docker build -t openvecu -f Containerfile .
docker run --rm -it openvecu
# inside:
bash scripts/demo_level4.sh         # flat-vs-timed demo (standalone C peer)
bash scripts/test_rp_proxy.sh       # Remote-Port conformance (C peer)
bash scripts/ci_fast.sh

# Optional SystemC / SIL Kit stage with user-supplied prefixes:
mkdir -p third_party
cp -a /path/to/systemc third_party/systemc   # include/ and lib/
cp -a /path/to/sil-kit third_party/silkit    # include/, lib/, bin/
docker build -t openvecu:cosim -f Containerfile --target optional-cosim .
```

**Verification status:** `docker`, `podman`, `buildah` and `hadolint` were not
installed in the validation environment, so the image was **not built or
smoke-tested** here; only static Dockerfile syntax/stage checks (stages `base`,
`cyclemodel`, `optional-cosim`, `final`) and `.dockerignore` review were done.
The GitHub Actions workflow runs `scripts/ci_fast.sh` only and does not build
the Containerfile. The optional SystemC/SIL Kit stage was likewise not built in
the container; native SystemC 3.0.3 and SIL Kit 5.0.8 tests passed outside it.
See [`docs/validation.md`](docs/validation.md) for the exact commands and
results.

### Using the plugin

```bash
python3 scripts/tmc.py models/picorv32.toml -o /tmp/picorv32.tm

export LD_LIBRARY_PATH=$HOME/local/lib
# RISC-V (QEMU "virt"): firmware loaded at 0x80000000
build-qemu/qemu-system-riscv32 -M virt -bios none -nographic -m 16M -cpu rv32 \
    -kernel fw/bench.elf -monitor none -serial none \
    -plugin plugin/libcyclemodel.so,model=/tmp/picorv32.tm,marker=0x800FFFF0 -d plugin -D /dev/stdout
```

Convenience wrapper: `scripts/run_qemu.sh` reads `MODEL=<description.toml>`
from the environment. For the closed-loop Level 4 path use
`timectl=off,rp=on` with `-M virt,rp-proxy-socket=<path>` as in
`scripts/test_rp_proxy.sh`.

| Plugin argument | Meaning |
|---|---|
| `model=<file.tm>` | compiled timing description (required) |
| `hz=<N[k\|m\|g]>` | core clock; overrides the description (default 100 MHz) |
| `bound=min\|mid\|max` | value used for range parameters (default `min`); single-run min/max/spread always computed |
| `wait=<base>:<size>:<fetch_ws>:<data_ws>` | wait states per memory transfer in an address range (repeatable); overrides model memory regions |
| `marker=<addr>` | optional: a 32-bit store logs `MARK <value> <cycles>`; `0xFFFFFFFF` still stops time updates for compatibility, but unmodified ELFs exit cleanly without it |
| `window=<start>:<stop>` | address window (hex) with separate cycles/instructions/min/max stats (repeatable; first match) |
| `quantum=<cycles>` | cycles between virtual-clock updates / SYNC quanta (default 1000) |
| `timectl=on\|off` | drive QEMU's virtual clock from the cycle count (default on); use `off` for speed and closed-loop `rp=on` |
| `rp=on` | enable the `rp_proxy` synchronisation hooks and SYNC callback (needs the patched QEMU device) |
| `report=on` | at exit print instructions per rule (`RULE name n`) and unmatched mnemonics |
| `trace=on` | print classification of every translated instruction to stderr |
| `out=<file.json>` | write schema-versioned (`cyclemodel.report.v1`) JSON report: totals, min/max/spread, windows, rules, parameter provenance/spread, unmatched mnemonics, model metadata |
| `silkit=<name>`, `silkit-uri=`, `silkit-topic=`, `silkit-log=`, `io=<base>:<size>` | optional legacy SIL Kit observe-only bridge (built only when `SILKIT_ROOT`/`silkit.pc` is present) |

At exit the plugin prints `CYCLES total=<cycles> insns=<n> time_ns=<ns>
cycles_min=<min> cycles_max=<max> cycles_driven=<driven>` and, when `rp=on`,
`RP syncs=<n> delay_cycles=<n>`. Resolve ELF symbols for `window=` with
`python3 scripts/elf_symbols.py --arg window ELF start_symbol:stop_symbol`.

### Tools

- **`bash scripts/demo_level4.sh`** — builds/uses the SystemC peer if present
  (falling back to the standalone C peer), runs the flat-vs-timed demo with
  the same ELF and peer, verifies clean shutdown, and runs the
  faster-than-real-time speed probe.
- **`bash scripts/test_rp_proxy.sh`** — conformance suite: HELLO, real
  ID/scratch READ/WRITE, peer bus error → RISC-V load access fault, delayed
  response advancing plugin cycles exactly, INTERRUPT → PLIC → guest ISR,
  DMA_WRITE into guest RAM, SYNC quantum alignment and SYNC delay, optional
  SystemC TLM-2.0 `b_transport` delay and optional SIL Kit node-boundary events,
  clean peer exit and socket removal.
- **`python3 scripts/svd2vecu.py --svd <file> --board <board.toml> --out-dir
  <dir>`** — generates `chip.toml`, strict flat `chip.cfg`, `regs.json` and
  `soc.toml`; strips all SVD `<description>` prose by default
  (`--keep-descriptions` is opt-in). **`scripts/svd_stub_peer.py`** serves
  RO/RW/WO/W1C/write-once registers from `regs.json` over the Remote-Port
  socket, and **`bash scripts/test_generic_machine.sh`** boots unmodified ELFs
  on `-M openvecu-generic,chip=...` against the stub and `rp_peer` peers; see
  [`docs/chip_manifest.md`](docs/chip_manifest.md).
- **`python3 scripts/behavior_engine.py` consumer / `python3
  scripts/check_behavior.py` / `bash scripts/test_behavior_demo.sh`** —
  declarative `behavior.toml` validation and unit/negative/security checks,
  end-to-end delayed handshake + timer IRQ + watchdog over `rp_proxy`, and
  **`bash scripts/validate_behavior_rtl.sh`** differential trace replay of
  `models/peripherals/ibex_timer_behavior.toml` against the real fetched
  Ibex example timer RTL in `periph_sim/`; see
  [`docs/behavior_spec.md`](docs/behavior_spec.md) and
  [`docs/datasheet2periph_agent.md`](docs/datasheet2periph_agent.md).
- **`bash scripts/run_checks.sh`** — full regression (time control, sweeps,
  feature checks, disassembly snapshot); `scripts/ci_fast.sh` is
  the fast, container-free subset used by CI.
- **`bash scripts/bench_speed.sh [--mode short|steady|both]`** — wrapper for
  `scripts/bench_speed.py`, measuring stock QEMU, plugin, `wait=`, and
  `timectl=on|off` MIPS over short and steady workloads.
- **`python3 scripts/calibrate.py`** — compares a TOML model + plugin JSON
  report against marker-interval ground truth (Verilator today, silicon
  `mcycle`/`DWT->CYCCNT` JSON later), prints residuals and flags suspect rules
  without overwriting documented bounds:
  ```bash
  MODEL=models/ibex_small.toml bash scripts/run_qemu.sh \
      wait=0x80000000:0x100000:0:0 out=/tmp/ibex0.json report=off >/tmp/ibex0.log
  ibex_sim/tb_ibex_m2_b0_w0 --marker 0x800FFFF0 \
      --wait 0x80000000:0x100000:0:0 fw/bench.bin >/tmp/ibex_rtl0.txt
  python3 scripts/calibrate.py models/ibex_small.toml /tmp/ibex0.json /tmp/ibex_rtl0.txt
  ```
- **`python3 scripts/diff_runs.py A.json B.json`** — prints total/window/rule/
  parameter cycle deltas between two `cyclemodel.report.v1` JSON reports, with
  optional `--folded out.folded` and Perfetto/Chrome Trace `--trace out.trace`.

## What this is / What this isn't

**It is:** a fast, open, timing-aware Level 4 vECU foundation that runs
unmodified firmware on mainline QEMU, models documented instruction and memory
wait-state costs with min/max bounds and provenance, stamps bus transactions
with exact plugin cycles, and closes the loop synchronously to SystemC TLM-2.0
or standalone peers — while keeping the QEMU change isolated and small.

**It is not:** an RTL-accurate replacement, a silicon-calibrated Arm model, or
a WCET certification tool. Known limitations:

- **Timing scope:** no cache, branch predictor, store buffer, dual-issue, bus
  contention, DMA-vs-CPU contention, unaligned-access penalty, or interrupt
  entry/exit timing. `[fetch]`/`[bus]` parameters are architectural assumptions
  (`assumed = true`), not fitted constants; the two-cursor model approximates
  prefetch/redirect behavior (Ibex residual worst 0.162 % at 2/3 and 0.011 % at
  4/4; Hazard3 non-divide residual worst 0.674 % at 2/3 and exact elsewhere).
- **Divide discrepancies:** the Ibex manual's stall table yields 38 cycles while
  RTL takes 37; Hazard3's instruction timing table says `divu`/`remu` = 18 and
  `div`/`rem` = 18 or 19 depending on sign correction, while the pinned RTL
  measures 19 for `divu`/`remu` and 19/20 for signed `div`/`rem`. The models
  keep the documented values as `documented_cycles` (and the lower bound by
  default) and record the RTL readings separately as `calibrated_cycles`;
  `calibrate.py` flags the one-cycle difference and never overwrites documented
  bounds.
- **Plugin concurrency vs. `rp_proxy`:** plugin counters, branch pairing and
  register buffers use a per-vCPU `qemu_plugin_scoreboard` (hot path caches
  vCPU 0), but the `rp_proxy` timing hook stamps/advances vCPU 0 only; the
  conformance and demo firmware are single-hart. Multi-hart `rp_proxy`
  delay/stamp accounting is not implemented.
- **Remote-Port transport:** MMIO is strictly synchronous/blocking with one
  outstanding request; DMA uses 256-byte frames through a main-loop bottom
  half; there is no non-blocking split-transaction queue or shared-memory fast
  path. `svd_stub_peer.py` serves one connection and has no DMA path, but with
  `--behavior` it emits asynchronous `INTERRUPT` frames and drives delayed
  actions/timers/watchdogs purely from virtual cycle timestamps (no host
  sleeps).
- **Peripheral behavior DSL:** `behavior.toml` models MMIO-visible delayed
  actions, read side effects, periodic/oneshot/compare timers, watchdogs and
  IRQ lines; it is not an RTL/SystemC replacement for DMA, USB, Ethernet,
  CAN-FD, FIFO protocols or bus masters (use `external = "silkit:..."` /
  `"systemc:..."`). The real-RTL check covers the Apache-2.0 Ibex example
  timer and records its documented-level-vs-RTL interrupt-latch discrepancy in
  [`docs/validation.md`](docs/validation.md); the DSL itself adds no QEMU code.
- **Time control and QEMU timers:** `timectl=on` uses asynchronous
  `qemu_plugin_update_ns()` and, without `-icount`, QEMU's virtual clock is
  host-monotonic, so it is paced to ~1× wall time. The closed-loop/speed path
  uses `timectl=off` and does not rely on QEMU's clock; QEMU timer devices
  that still use `QEMU_CLOCK_VIRTUAL` (e.g. CLINT/RTC) are host-monotonic
  without `-icount`, so modeled deadlines use the peer's timer peripheral/PLIC
  external IRQ instead. `-icount` was not tested with the plugin.
- **SIL Kit / SystemC:** SIL Kit is an optional node-boundary publisher/observer
  in the closed-loop demo; stimulus/response runs over the Remote-Port Unix
  socket, not SIL Kit. The legacy `silkit/` bridge is observe-only.
  `libsystemctlm-soc` is absent/untested; the SystemC peer uses stock
  SystemC 3.0.3 TLM-2.0 sockets. SystemC and SIL Kit are not distributed in
  the repository or default container image.
- **Demo semantics and run-to-run variation:** the timed run catches the
  earlier timer deadline overrun before the watchdog expires (the watchdog is
  armed and kicked each period and has an expiry IRQ path). The guest reports
  failure via the `sifive_test` fail finisher (QEMU exit status 1); peer/socket
  clean shutdown is still verified. Asynchronous `INTERRUPT`/DMA frames are
  delivered by QEMU's main-loop bottom half while the firmware executes bounded
  spin-waits (`rp_test` ISR/DMA polls, `rt_demo` tick wait), so host scheduling
  can shift the flat completion cycle, timed failure cycle and instruction
  count by up to about one or two SYNC quanta (observed flat
  `0xd559`–`0xe111` = 54617–57617 cycles; timed failure `0x6c64`–`0x7054` =
  27748–28756 cycles). The failure timestamp printed by the guest is always
  the exact peer cycle at the ISR, and the plugin's synchronous peer-delay
  counter is exact; `scripts/test_rp_proxy.sh` checks those exact invariants
  rather than comparing independent runs' spin-loop instruction counts.
- **QEMU version:** the patch series is pinned to QEMU 11.1.4; use the
  one-page rebase checklist in [`docs/qemu_rebase.md`](docs/qemu_rebase.md) for
  future releases.
- **Container image:** see the verification status above — it was not built or
  smoke-tested locally; only static validation was possible. SystemC/SIL Kit
  are optional user-supplied prefixes; the default image has the C peer only.

## Provenance, redaction and `datasheet2timing`

[`agents.md`](agents.md) specifies the `datasheet2timing` agent: role, allowed
information, description format, tools, procedure, done criteria and
verification. The schema supports `kind = "conflict"` `[[param]]` ranges citing
both passages, with separate `documented_cycles` and `calibrated_cycles`
metadata.

Vendor manuals are copyrighted, so shipped models contain **no verbatim
quotations**: `scripts/redact_sources.py model.toml datasheet.txt out.toml`
replaces each quoted fragment with `[p.<PDF page> #<hash>]` (SHA-256 prefix of
the normalised words). `scripts/check_sources.py` accepts both quotations (for
a user's local working copy) and hashed page references, recomputing hashes of
all word sequences on the cited page. The original quoted working output is
not distributed, and vendor manual text is not in the repository or git
history. `scripts/ci_fast.sh` exercises a synthetic quotation/redaction
round-trip without vendor text and audits the working tree so no unexpected
`.pdf`, `.xsd`, `.verbatim.*` or non-fixture `.svd` file is tracked; the only
tracked SVD is the self-authored Apache-2.0
`tests/fixtures/openvecu_demo.svd`. User-supplied datasheet extracts can be
placed locally under `datasheets/` (ignored by git; see
[`datasheets/README.md`](datasheets/README.md)); users are responsible for
checking the license of any SVD they supply locally.

## Repository layout

```text
README.md                  this file
LICENSE.md, LICENSES/, NOTICE   per-file licensing (GPL-2.0-or-later plugin/patches, Apache-2.0 otherwise, ISC for PicoRV32)
Containerfile, .dockerignore    reproducible build image (SystemC/SIL Kit optional, not built locally)
.github/workflows/ci.yml   fast CI workflow invoking scripts/ci_fast.sh
agents.md                  datasheet2timing agent specification (not modified)
docs/datasheet2periph_agent.md   separate datasheet2periph agent specification
plugin/                    cyclemodel.c, rp_proxy_hooks.h, silkit_bridge.* (GPL-2.0-or-later)
patches/qemu-11.1.4/       three-commit git format-patch series: hw/misc/rp_proxy.c, opt-in virt
                           attachment, and hw/riscv/openvecu_generic.c (GPL)
qemu-11.1.4/               local patched QEMU source (ignored; fetched by setup.sh)
build-qemu/                local QEMU build (ignored)
cosim/                     rp_wire.h, standalone rp_peer.c, SystemC TLM-2.0 sc_rp_peer.cpp,
                           silkit_monitor.cpp, CMakeLists.txt (Apache-2.0)
silkit/                    optional legacy observe-only SIL Kit bridge + node publisher
models/                    core/, soc/, peripherals/ (Ibex timer behavior+regs), flat.toml, wrappers
fw/, fw_rp/                RISC-V and Remote-Port/demo bare-metal firmware (svd_probe, behavior_probe)
tests/fixtures/            synthetic Apache-2.0 openvecu_demo.svd + board + behavior TOML
rtl/, ibex_sim/, hazard3_sim/, periph_sim/   Verilator harnesses for PicoRV32, Ibex,
                           Hazard3 and the fetched Ibex example timer peripheral
datasheets/                local datasheet extraction notes (text not distributed)
scripts/                   setup/build/check/sweep/bench/ci_fast/calibrate/diff/peer/svd2vecu/
                           behavior_engine/check_behavior/verify_behavior_rtl tests
docs/                      validation.md, engineering_findings.md, rp_proxy.md, timing_spec.md,
                           behavior_spec.md, datasheet2periph_agent.md, chip_manifest.md,
                           qemu_rebase.md, research_options.md, demo_level4.gif
```

Docs: [`docs/validation.md`](docs/validation.md) (full measured log),
[`docs/engineering_findings.md`](docs/engineering_findings.md) (QEMU clocking
and divide calibration findings),
[`docs/rp_proxy.md`](docs/rp_proxy.md) (Remote-Port wire and timestamp
contract), [`docs/timing_spec.md`](docs/timing_spec.md) (TOML schema and
compiled `.tm` format), [`docs/behavior_spec.md`](docs/behavior_spec.md)
(peripheral behavior DSL), [`docs/datasheet2periph_agent.md`](docs/datasheet2periph_agent.md)
(datasheet2periph agent), [`docs/chip_manifest.md`](docs/chip_manifest.md)
(SVD/board-to-chip config and `openvecu-generic`),
[`docs/qemu_rebase.md`](docs/qemu_rebase.md) (next-QEMU checklist),
[`docs/research_options.md`](docs/research_options.md) (research notes).

Key scripts: `setup.sh`, `run_checks.sh`, `ci_fast.sh`, `demo_level4.sh`,
`test_rp_proxy.sh`, `test_generic_machine.sh`, `test_behavior_demo.sh`,
`svd2vecu.py`, `svd_stub_peer.py`, `check_svd2vecu.py`, `behavior_engine.py`,
`check_behavior.py`, `verify_behavior_rtl.py`, `validate_behavior_rtl.sh`,
`bench_speed.sh`/`bench_speed.py`,
`tmc.py`, `check_disasm.py`, `check_phase1.py`, `check_phase2.py`,
`calibrate.py`, `diff_runs.py`, `elf_symbols.py`, `build_plugin.sh`,
`build_cosim.sh`, `validate.sh`/`sweep.sh`/`equiv.sh`/`exit_check.sh`,
`check_sources.py`/`redact_sources.py`, `extract_pages.py`,
`trace*.sh`/`coverage.sh`, `compare_silkit_timing.py`/`summarize_silkit_run.py`.

## Versions and licensing

Pinned by [`scripts/setup.sh`](scripts/setup.sh): **QEMU 11.1.4**, PicoRV32 at
`ef203c2b0a3fb793280f5114941416c425c5b461`, Ibex at
`741f02acd1a9dddf5d4ce04a7274b97a04b60264`, Hazard3 at
`8af992930f71a69b0e06c38734c1094f41a05ca0`, FuseSoC 2.4.3. The validation
environment used Verilator 5.032, xPack `riscv-none-elf-gcc` 15.2.0,
Python 3.14, CMake 4.2.3, SystemC 3.0.3 and SIL Kit 5.0.8 (the latter two
supplied locally, not distributed).

Per-file licences are in [`LICENSE.md`](LICENSE.md),
[`LICENSES/`](LICENSES/) and [`NOTICE`](NOTICE):

- `plugin/cyclemodel.c`, `plugin/rp_proxy_hooks.h`,
  `plugin/silkit_bridge.{h,cpp}`: **GPL-2.0-or-later** (QEMU plugin API;
  follows QEMU's `ips.c` option/time-control pattern);
- `patches/qemu-11.1.4/*` (including `hw/misc/rp_proxy.c` and
  `hw/riscv/openvecu_generic.c`): **GPL-2.0-or-later**;
- `ibex_sim/ibex_wrap.sv`: **Apache-2.0**, copyright lowRISC contributors
  (adapted from Ibex);
- `periph_sim/` (`ibex_timer_wrap.sv`, `tb_ibex_timer.cpp`,
  `build_periph.sh`): **Apache-2.0**, copyright jrvrc, thin harness around the
  fetched Ibex example timer RTL (not distributed; upstream notice in
  [`NOTICE`](NOTICE));
- `hazard3_sim/` (`hazard3_wrap.v`, `tb_hazard3.cpp`, `build_hazard3.sh`):
  **Apache-2.0**, thin harness around the fetched Hazard3 RTL;
- `tests/fixtures/openvecu_demo.svd`,
  `tests/fixtures/openvecu_demo_board.toml`,
  `tests/fixtures/openvecu_demo_behavior.toml`, `scripts/svd2vecu.py`,
  `scripts/svd_stub_peer.py`, `scripts/check_svd2vecu.py`,
  `scripts/test_generic_machine.sh`, `scripts/behavior_engine.py`,
  `scripts/check_behavior.py`, `scripts/test_behavior_demo.sh`,
  `scripts/verify_behavior_rtl.py`, `scripts/validate_behavior_rtl.sh`,
  `fw_rp/svd_probe.c`, `fw_rp/behavior_probe.c`: **Apache-2.0**
  (synthetic fixtures and original tooling; no vendor SVD, schema, prose or
  RTL is tracked);
- everything else (models, peers, firmware, scripts, docs,
  `docs/demo_level4.gif`, `Containerfile`, CI): **Apache-2.0**;
- PicoRV32 RTL and its upstream license (ISC, Copyright Claire Xenia Wolf):
  fetched separately, not distributed; the full ISC notice is included in
  [`LICENSES/ISC.txt`](LICENSES/ISC.txt) and [`NOTICE`](NOTICE);
- Hazard3 RTL (Apache-2.0, Copyright (C) 2021-2025 Luke Wren): fetched
  separately, not distributed; attribution and the source of the timing
  description are in [`NOTICE`](NOTICE).

QEMU, PicoRV32, Ibex, Hazard3, FuseSoC, SIL Kit and SystemC are fetched or
installed separately, not distributed, and keep their own licenses. Users are
responsible for checking the license of any `.svd` they supply locally and
should not publicly commit outputs derived from restricted/NDA SVDs. Canonical
repository: <https://github.com/jrvrc/openvecu>.

*Trademarks: RISC-V, Arm, Cortex, Raspberry Pi, Vector SIL Kit, AUTOSAR and other names are trademarks or registered trademarks of their respective owners; no endorsement is implied.*
