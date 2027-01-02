#!/bin/bash
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
# Build the Verilator harness for the upstream Ibex example timer and compare
# behavior.toml against the real RTL on a deterministic bus trace.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

bash periph_sim/build_periph.sh > /dev/null
python3 scripts/verify_behavior_rtl.py
echo "validate_behavior_rtl: OK (real Verilator RTL trace matched; discrepancy probe reported)"
