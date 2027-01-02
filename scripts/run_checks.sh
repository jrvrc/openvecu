#!/bin/bash
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
# Run every check of this repository (needs scripts/setup.sh to have run).
#   1. firmware and plugin are rebuilt
#   2. QEMU time control behaves at several simulated clock rates (exit check)
#   3. PicoRV32, Ibex and Hazard3: plugin versus Verilator RTL over wait-state configurations
#   4. encoding-based and mnemonic-based PicoRV32 descriptions agree
#   5. plugin feature checks: disassembly snapshot, Phase 1 and Phase 2
set -e
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
sed -i 's/\r$//' plugin/*.c fw/*.c fw/*.S fw/*.ld fw/Makefile \
    models/*.toml models/core/*.toml models/soc/*.toml scripts/*.sh scripts/*.py 2> /dev/null || true
bash scripts/build_plugin.sh
make -C fw > /dev/null 2>&1
python3 scripts/tmc.py models/picorv32.toml -o /tmp/picorv32.tm

echo; echo "################ time control"
bash scripts/exit_check.sh
echo; echo "################ PicoRV32 versus RTL"
CORE=picorv32 bash scripts/sweep.sh
echo; echo "################ Ibex versus RTL"
CORE=ibex bash scripts/sweep.sh
echo; echo "################ Hazard3 versus RTL"
CORE=hazard3 bash scripts/sweep.sh
echo; echo "################ encoding versus mnemonic description"
bash scripts/equiv.sh
echo; echo "################ QEMU disassembly snapshot"
python3 scripts/check_disasm.py
echo; echo "################ Phase 1 plugin features"
python3 scripts/check_phase1.py
echo; echo "################ Phase 2 schema, overlays, fetch metadata"
python3 scripts/check_phase2.py
