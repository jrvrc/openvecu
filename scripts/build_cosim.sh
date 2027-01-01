#!/bin/bash
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
#
# Build the external cosim peers.  The standalone C peer always builds; the
# SystemC/TLM-2.0 peer and optional SIL Kit node bridge are built only when
# their installations are found (clean conditional integration, no fabricated
# runs).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BUILD="${COSIM_BUILD:-$ROOT/cosim/build}"

SYS="${SYSTEMC_HOME:-}"
if [ -z "$SYS" ] && [ -d "$HOME/local/systemc" ]; then
    SYS="$HOME/local/systemc"
fi
SILK="${SILKIT_ROOT:-}"
if [ -z "$SILK" ] && [ -d "$HOME/local/silkit" ]; then
    SILK="$HOME/local/silkit"
fi

ARGS=(-S "$ROOT/cosim" -B "$BUILD" -DCMAKE_BUILD_TYPE=Release)
if [ -n "$SYS" ] && [ -d "$SYS" ]; then
    ARGS+=(-DCMAKE_PREFIX_PATH="$SYS")
fi
if [ -n "$SILK" ] && [ -d "$SILK" ]; then
    ARGS+=(-DSILKIT_ROOT="$SILK")
fi

# Never export empty SYSTEMC_HOME/SILKIT_ROOT: CMake's DEFINED ENV checks
# treat an empty variable as present and try to build the optional peers
# against nonexistent paths.
CMAKE_ENV=(-u SYSTEMC_HOME -u SILKIT_ROOT)
if [ -n "$SYS" ]; then
    CMAKE_ENV+=("SYSTEMC_HOME=$SYS")
fi
if [ -n "$SILK" ]; then
    CMAKE_ENV+=("SILKIT_ROOT=$SILK")
fi
env "${CMAKE_ENV[@]}" cmake "${ARGS[@]}" > "$BUILD.configure.log" 2>&1 || {
    cat "$BUILD.configure.log" >&2
    exit 1
}
cmake --build "$BUILD" -j"$(nproc)" > "$BUILD.build.log" 2>&1 || {
    cat "$BUILD.build.log" >&2
    exit 1
}
echo "cosim: built $BUILD/rp_peer"
if [ -x "$BUILD/sc_rp_peer" ]; then
    echo "cosim: built $BUILD/sc_rp_peer (SystemC)"
fi
if [ -x "$BUILD/sc_silkit_monitor" ]; then
    echo "cosim: built $BUILD/sc_silkit_monitor (SIL Kit node bridge)"
fi
