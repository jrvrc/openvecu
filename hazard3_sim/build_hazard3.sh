#!/bin/bash
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
# Build the Hazard3 Verilator harness from the fetched upstream RTL.
set -e
cd "$(dirname "$0")"
ROOT="$(cd .. && pwd)"
HDL="$ROOT/hazard3/hdl"
OUT=obj_hazard3

# Pass every source listed in hazard3.f except the single-port wrapper, which
# is not instantiated by hazard3_wrap.
sed -e '/^file /!d' -e 's/^file //' "$HDL/hazard3.f" \
  | sed "s|^|$HDL/|" \
  | grep -v '/hazard3_cpu_1port.v$' > filtered.f
printf '+incdir+%s\n' "$HDL" >> filtered.f

verilator --cc --exe --build -O3 -Wno-fatal -Wno-lint -Wno-style -Wno-UNOPTFLAT \
  -f filtered.f --top-module hazard3_wrap \
  --Mdir "$OUT" -CFLAGS "-std=c++17 -O2" \
  hazard3_wrap.v tb_hazard3.cpp -o ../tb_hazard3 2>&1 \
  | grep -v '^%Warning' | tail -25
ls -la tb_hazard3
