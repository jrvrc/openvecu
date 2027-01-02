#!/bin/bash
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
# Build the Verilator harness for the upstream Ibex example timer.
set -e
cd "$(dirname "$0")"
ROOT="$(cd .. && pwd)"
OUT=obj_ibex_timer
INC="$ROOT/ibex/vendor/lowrisc_ip/ip/prim/rtl"
if [ ! -f "$INC/prim_assert.sv" ]; then
    INC="$ROOT/ibex_sim/src/lowrisc_prim_assert_0.1/rtl"
fi
if [ ! -f "$INC/prim_assert.sv" ] || \
   [ ! -f "$ROOT/ibex/shared/rtl/timer.sv" ]; then
    echo "periph_sim: missing fetched Ibex timer RTL (run scripts/setup.sh rtl-sources)" >&2
    exit 1
fi

verilator --cc --exe --build -O3 -Wno-fatal -Wno-lint -Wno-style \
  -Wno-UNOPTFLAT -I"$INC" \
  --top-module ibex_timer_wrap --Mdir "$OUT" \
  -CFLAGS "-std=c++17 -O2" \
  ibex_timer_wrap.sv "$ROOT/ibex/shared/rtl/timer.sv" tb_ibex_timer.cpp \
  -o ../tb_ibex_timer 2>&1 | grep -v '^%Warning' | tail -25
ls -la tb_ibex_timer
