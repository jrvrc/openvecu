#!/bin/bash
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
# Does QEMU exit cleanly at different simulated clock rates?
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export LD_LIBRARY_PATH="$HOME/local/lib:${LD_LIBRARY_PATH:-}"
python3 "$ROOT/scripts/tmc.py" "$ROOT/models/picorv32.toml" -o /tmp/picorv32.tm 2>/dev/null
for hz in 100m 1m 100k; do
    echo "HZ=$hz"
    bash "$ROOT/scripts/timetest_raw.sh" $hz 1000 2>&1 | grep -E 'exit=|CYCLES'
done
# Unmodified ELFs: no 0xFFFFFFFF exit-marker store and no marker= option.
for hz in 100m 1m 100k; do
    log=/tmp/cyclemodel_unmodified_rv_$hz.log
    rm -f "$log"
    timeout -s KILL 15 "$ROOT/build-qemu/qemu-system-riscv32" -M virt -bios none \
        -nographic -m 16M -cpu rv32 -kernel "$ROOT/fw/no_marker.elf" \
        -monitor none -serial none \
        -plugin "$ROOT/plugin/libcyclemodel.so,model=/tmp/picorv32.tm,hz=$hz,quantum=1000" \
        -d plugin -D "$log" >/dev/null 2>&1
    rc=$?
    echo "UNMODIFIED_RV HZ=$hz exit=$rc $(grep CYCLES "$log" || echo no-CYCLES)"
    [ "$rc" -eq 0 ] || exit 1
done
