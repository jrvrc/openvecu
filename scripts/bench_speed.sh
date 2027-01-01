#!/bin/bash
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
# Convenience wrapper for scripts/bench_speed.py.
#   e.g. bash scripts/bench_speed.sh --mode steady
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
exec python3 "$ROOT/scripts/bench_speed.py" "$@"
