<!-- Copyright (c) 2026 jrvrc -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Licensing

This repository combines files under different licenses. Source, script, model and documentation files carry an `SPDX-License-Identifier` header where the format allows it and are classified in the table below; the full texts are in [`LICENSES/`](LICENSES/).

| Files | License | Why |
|---|---|---|
| `plugin/cyclemodel.c`, `plugin/rp_proxy_hooks.h`, `plugin/silkit_bridge.{h,cpp}` | **GPL-2.0-or-later** ([`LICENSES/GPL-2.0-or-later.txt`](LICENSES/GPL-2.0-or-later.txt)) | The plugin is compiled against QEMU's plugin API (`qemu-plugin.h`, GPL-2.0-or-later) and loaded into the QEMU process; its option parsing and time-control pattern follow QEMU's `contrib/plugins/ips.c` (Linaro, GPL-2.0-or-later). The SIL Kit bridge is part of the same shared object. |
| `patches/qemu-11.1.4/*` (including `hw/misc/rp_proxy.c` and `hw/riscv/openvecu_generic.c`) | **GPL-2.0-or-later** | Self-contained `git format-patch` series adding the optional `hw/misc/rp_proxy.c` device, its opt-in virt-machine attachment and the config-driven `hw/riscv/openvecu_generic.c` skeleton machine (which preserves the QEMU `hw/riscv/virt.c` copyright header); applied to QEMU 11.1.4, which is itself GPL-2.0-or-later. |
| `tests/fixtures/openvecu_demo.svd`, `tests/fixtures/openvecu_demo_board.toml`, `tests/fixtures/openvecu_demo_behavior.toml`, `scripts/svd2vecu.py`, `scripts/svd_stub_peer.py`, `scripts/check_svd2vecu.py`, `scripts/test_generic_machine.sh`, `scripts/behavior_engine.py`, `scripts/check_behavior.py`, `scripts/test_behavior_demo.sh`, `scripts/verify_behavior_rtl.py`, `scripts/validate_behavior_rtl.sh`, `fw_rp/svd_probe.c`, `fw_rp/behavior_probe.c` | **Apache-2.0** | Self-authored synthetic demo SVD/behavior fixture, board metadata, SVD-to-config converter, register/behavior peer, safe AST-only behavior engine, tests and probe firmware. No vendor SVD, CMSIS-SVD schema, vendor prose or RTL is copied; `svd2vecu.py` strips all `<description>` text by default. |
| `ibex_sim/ibex_wrap.sv` | **Apache-2.0**, copyright lowRISC contributors | Adapted from `examples/simple_system/rtl/ibex_simple_system.sv` of the Ibex project; see [`NOTICE`](NOTICE). |
| `periph_sim/` (`ibex_timer_wrap.sv`, `tb_ibex_timer.cpp`, `build_periph.sh`) | **Apache-2.0**, copyright jrvrc | Thin Verilator harness around the unmodified fetched Ibex example timer `shared/rtl/timer.sv` (Copyright lowRISC contributors, Apache-2.0); upstream RTL is fetched at a pinned commit and not distributed. See [`NOTICE`](NOTICE). |
| `hazard3_sim/` (`hazard3_wrap.v`, `tb_hazard3.cpp`, `build_hazard3.sh`) | **Apache-2.0**, copyright jrvrc | Thin Verilator harness around the fetched Hazard3 dual-port top level; upstream Hazard3 RTL is not distributed. See [`NOTICE`](NOTICE). |
| all other source files, scripts, firmware, timing/behavior descriptions, harnesses, containers and CI (`fw/`, `fw_rp/`, `rtl/`, `ibex_sim/`, `periph_sim/`, `models/`, `scripts/`, `tests/`, `silkit/`, `cosim/`, `Containerfile`, `.dockerignore`, `.github/`) | **Apache-2.0** ([`LICENSES/Apache-2.0.txt`](LICENSES/Apache-2.0.txt)) | Own work; copyright jrvrc. The `cosim/` peers implement a clean-room minimal Remote-Port wire format documented in `docs/rp_proxy.md`; no SystemC Remote-Port or `libsystemctlm-soc` code is copied. The behavior engine uses a strict allowlisted AST evaluator and no QEMU code. The `Containerfile` builds third-party QEMU/toolchains for local use; those components keep their own licenses and are not redistributed inside this repository. |
| documentation (`README.md`, `agents.md`, `docs/` including `docs/behavior_spec.md`, `docs/datasheet2periph_agent.md`, `docs/demo_level4.gif`, `datasheets/README.md`) | **Apache-2.0** | Same as the code they document. `docs/datasheet2periph_agent.md` is separate from and does not replace `agents.md`. |
| PicoRV32 upstream RTL (not distributed; fetched by `scripts/setup.sh`) | **ISC** ([`LICENSES/ISC.txt`](LICENSES/ISC.txt)) | Upstream license notice of PicoRV32, Copyright (C) 2015 - 2021 Claire Xenia Wolf; reproduced in [`NOTICE`](NOTICE) and [`LICENSES/ISC.txt`](LICENSES/ISC.txt) to document the license of the fetched RTL and the source of the timing descriptions. |

Using the plugin does not make your firmware, your timing descriptions or your SystemC/SIL Kit models GPL: the plugin only reads a text file and observes the guest through QEMU. Distributing the plugin binary together with a QEMU build is subject to the GPL (source offer) as for any QEMU plugin.

## What is not in this repository

Third-party material is **fetched by `scripts/setup.sh` or installed by the user, not distributed**, and keeps its own license:

| Component | License | Used for |
|---|---|---|
| QEMU 11.1.4 | GPL-2.0 (with parts under other licenses, see QEMU's `COPYING`) | emulator |
| PicoRV32 | ISC (see [`LICENSES/ISC.txt`](LICENSES/ISC.txt)) | RTL for validation |
| Ibex | Apache-2.0 | RTL for validation |
| Hazard3 | Apache-2.0 (Copyright (C) 2021-2025 Luke Wren, see [`NOTICE`](NOTICE)) | RTL for validation |
| FuseSoC | BSD-2-Clause | resolving Ibex's file list |
| SIL Kit | MIT | optional transport/node-boundary publisher between QEMU/SystemC peers |
| SystemC | Apache-2.0 | SystemC kernel for the TLM models and closed-loop peer |
| Vendor SVD files | copyright of their respective owners | Never tracked; only the self-authored Apache-2.0 `tests/fixtures/openvecu_demo.svd` is included. Users are responsible for checking the license of any `.svd` they supply locally and should not publicly commit outputs derived from restricted/NDA SVDs. |

Vendor manuals and datasheet extracts are the copyright of their respective owners and are **not** included. Timing descriptions refer to documentation by page and by hashed page references; vendor manual text appears nowhere in the repository. User-supplied extracts placed under `datasheets/` are ignored by git. Vendor SVD files and CMSIS-SVD `.xsd` schema files are likewise not included; `scripts/svd2vecu.py` strips all SVD `<description>` prose by default.

Trademarks: RISC-V, Arm, Cortex, Raspberry Pi, Vector SIL Kit, AUTOSAR and other names are trademarks or registered trademarks of their respective owners; no endorsement is implied.

## Before publishing

- If the work was done as part of employment or a research project, check who holds the rights.
- This file describes the intended licensing; it is not legal advice.
