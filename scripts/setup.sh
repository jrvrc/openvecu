#!/bin/bash
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
# Fetch and build everything this repository needs, in stages.
#
#   usage: scripts/setup.sh [stage ...]        (default: all stages, in order)
#
#   stages: tools        check that the required programs are installed
#           qemu         download QEMU 11.1.4, apply patches/qemu-11.1.4/ via git am,
#                        configure (riscv32 + plugins) and build it
#           rtl-sources  clone PicoRV32, Ibex and Hazard3 at pinned commits
#           ibex-sources create the Python venv (FuseSoC) and generate Ibex's Verilator file list
#           plugin       build plugin/libcyclemodel.so
#           harnesses    build the Verilator harnesses (PicoRV32, Ibex, Hazard3,
#                        Ibex example-timer peripheral for behavior RTL checks)
#           firmware     build the test firmware for RISC-V and the rp_proxy demo
#           cosim        build the standalone Remote-Port peer (SystemC/SIL Kit peers optional)
#
# Everything is fetched into this directory (qemu-*, build-qemu, picorv32, ibex, hazard3, venv);
# nothing needs root. Missing system packages are reported by the 'tools' stage
# together with the apt command that installs them.
set -e
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

QEMU_VERSION=${QEMU_VERSION:-11.1.4}
PICORV32_COMMIT=ef203c2b0a3fb793280f5114941416c425c5b461
IBEX_COMMIT=741f02acd1a9dddf5d4ce04a7274b97a04b60264
HAZARD3_COMMIT=8af992930f71a69b0e06c38734c1094f41a05ca0
LOCAL="$HOME/local"
JOBS=${JOBS:-$(nproc)}
export PKG_CONFIG_PATH="$LOCAL/lib/pkgconfig:$PKG_CONFIG_PATH"
export LD_LIBRARY_PATH="$LOCAL/lib:$LD_LIBRARY_PATH"

say() { echo; echo "=== $*"; }

fetch_commit() {   # fetch_commit <dir> <url> <commit>
    if [ ! -d "$1/.git" ]; then
        mkdir -p "$1"
        git -C "$1" init -q
        git -C "$1" remote add origin "$2"
    fi
    if [ "$(git -C "$1" rev-parse HEAD 2>/dev/null)" != "$3" ]; then
        git -C "$1" fetch -q --depth 1 origin "$3"
        git -C "$1" checkout -q FETCH_HEAD
    fi
}

stage_tools() {
    say "tools"
    local missing=0
    for t in gcc g++ make ninja cmake pkg-config python3 git curl tar riscv64-unknown-elf-gcc verilator; do
        if ! command -v "$t" > /dev/null; then echo "missing: $t"; missing=1; fi
    done
    python3 -c 'import venv' 2> /dev/null || { echo "missing: python3-venv"; missing=1; }
    for p in glib-2.0 pixman-1; do
        pkg-config --exists $p || { echo "missing pkg-config module: $p"; missing=1; }
    done
    if [ $missing = 1 ]; then
        echo
        echo "Install the missing packages (Ubuntu), then run this script again:"
        echo "  sudo apt install -y build-essential ninja-build pkg-config libglib2.0-dev libpixman-1-dev \\"
        echo "      libslirp-dev zlib1g-dev flex bison python3-venv python3-pip \\"
        echo "      gcc-riscv64-unknown-elf verilator"
        exit 1
    fi
    echo "all required tools found"
}

stage_qemu() {
    say "qemu $QEMU_VERSION"
    if [ ! -d "qemu-$QEMU_VERSION" ]; then
        curl -sLO "https://download.qemu.org/qemu-$QEMU_VERSION.tar.xz"
        tar xf "qemu-$QEMU_VERSION.tar.xz"
    fi
    local patchdir="$ROOT/patches/qemu-$QEMU_VERSION"
    if [ -d "$patchdir" ] && {
        [ ! -f "qemu-$QEMU_VERSION/hw/misc/rp_proxy.c" ] ||
        [ ! -f "qemu-$QEMU_VERSION/hw/riscv/openvecu_generic.c" ]; }; then
        (
            cd "qemu-$QEMU_VERSION"
            if [ ! -d .git ]; then
                git init -q
                git config user.name "openvecu setup"
                git config user.email "setup@localhost"
                git add -A
                git commit -qm "QEMU $QEMU_VERSION baseline"
            fi
            if [ ! -f hw/misc/rp_proxy.c ]; then
                echo "applying $patchdir/*.patch via git am"
                git am "$patchdir/"*.patch
            elif [ ! -f hw/riscv/openvecu_generic.c ]; then
                echo "applying $patchdir/0003-*.patch via git am"
                git am "$patchdir/0003-"*.patch
            fi
        )
    fi
    mkdir -p build-qemu
    ( cd build-qemu
      if [ ! -f build.ninja ]; then
          "../qemu-$QEMU_VERSION/configure" --target-list=riscv32-softmmu --enable-plugins \
              --disable-docs --disable-werror > configure.log 2>&1
      fi
      ninja -j"$JOBS" qemu-system-riscv32 > ninja.log 2>&1 )
    ls -la build-qemu/qemu-system-riscv32
}

stage_rtl_sources() {
    say "picorv32, ibex and hazard3"
    fetch_commit picorv32 https://github.com/YosysHQ/picorv32.git "$PICORV32_COMMIT"
    fetch_commit ibex https://github.com/lowRISC/ibex.git "$IBEX_COMMIT"
    fetch_commit hazard3 https://github.com/Wren6991/Hazard3.git "$HAZARD3_COMMIT"
}

stage_ibex_sources() {
    say "venv (FuseSoC) and Ibex Verilator file list"
    if [ ! -x venv/bin/fusesoc ]; then
        python3 -m venv venv
        venv/bin/pip install -q 'fusesoc==2.4.3' pyyaml mako pypdf
    fi
    bash ibex_sim/generate_sources.sh
}

stage_plugin() { say "plugin"; bash scripts/build_plugin.sh; }

stage_harnesses() {
    say "verilator harnesses"
    make -C rtl 2>&1 | tail -2
    bash ibex_sim/build_ibex.sh 2>&1 | tail -2
    bash hazard3_sim/build_hazard3.sh 2>&1 | tail -2
    bash periph_sim/build_periph.sh 2>&1 | tail -2
}

stage_firmware() {
    say "firmware"
    make -C fw 2>&1 | grep -v -i warning | tail -3
    make -C fw_rp 2>&1 | grep -v -i warning | tail -3
}

stage_cosim() {
    say "cosim"
    bash scripts/build_cosim.sh
}

STAGES=${*:-tools qemu rtl-sources ibex-sources plugin harnesses firmware cosim}
for s in $STAGES; do
    "stage_${s//-/_}"
done
say "done"
