# syntax=docker/dockerfile:1
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
#
# Reproducible build for openvecu's fast checks and Level 4 demo.
# Pinned inputs (see scripts/setup.sh): Ubuntu 24.04 apt RISC-V toolchain/Verilator,
# QEMU 11.1.4 with patches/qemu-11.1.4/ applied via git am,
# PicoRV32 ef203c2, Ibex 741f02a, Hazard3 8af9929, FuseSoC 2.4.3.
#
# Default image (no SystemC/SIL Kit, since they are not redistributed):
#   docker build -t openvecu -f Containerfile .
#   docker run --rm -it openvecu
#
# Optional SystemC/SIL Kit image (see the optional-cosim stage near the end):
#   mkdir -p third_party
#   cp -a /path/to/systemc third_party/systemc   # prefix with include/ and lib/
#   cp -a /path/to/sil-kit third_party/silkit    # prefix with include/, lib/, bin/
#   docker build -t openvecu:cosim -f Containerfile --target optional-cosim .
# Or pass prefixes into a derived image with --build-arg SYSTEMC_HOME=... and
# --build-arg SILKIT_ROOT=... after installing them under those paths.
FROM ubuntu:24.04 AS base

ARG DEBIAN_FRONTEND=noninteractive
ARG SYSTEMC_HOME=""
ARG SILKIT_ROOT=""

ENV DEBIAN_FRONTEND=${DEBIAN_FRONTEND} \
    HOME=/root \
    SYSTEMC_HOME=${SYSTEMC_HOME} \
    SILKIT_ROOT=${SILKIT_ROOT} \
    LD_LIBRARY_PATH=/root/local/lib

RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential ca-certificates cmake curl flex bison git \
        gcc-riscv64-unknown-elf libglib2.0-dev \
        libpixman-1-dev libslirp-dev ninja-build pkg-config python3 \
        python3-pip python3-venv verilator zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /work
COPY . /work

# Build patched QEMU 11.1.4, plugin, Verilator harnesses,
# firmware (fw, fw_rp) and the standalone cosim/rp_peer.  SystemC/SIL Kit
# peers are skipped automatically unless their prefixes are supplied.
FROM base AS cyclemodel

RUN bash scripts/setup.sh \
    && bash scripts/ci_fast.sh \
    && bash scripts/test_rp_proxy.sh

# Optional co-simulation stage.  SystemC and SIL Kit are NOT redistributed;
# this stage expects user-supplied installations under third_party/.
FROM cyclemodel AS optional-cosim

COPY third_party/systemc /opt/systemc
COPY third_party/silkit /opt/silkit

ENV SYSTEMC_HOME=/opt/systemc \
    SILKIT_ROOT=/opt/silkit \
    LD_LIBRARY_PATH=/opt/systemc/lib:/opt/silkit/lib:/root/local/lib

RUN bash scripts/build_plugin.sh \
    && bash scripts/build_cosim.sh \
    && bash scripts/test_rp_proxy.sh \
    && bash scripts/demo_level4.sh

# Default target: the image without user-supplied SystemC/SIL Kit.
FROM cyclemodel AS final

LABEL org.opencontainers.image.title="openvecu" \
      org.opencontainers.image.description="openvecu: fast, open-source, datasheet-driven timing for Level 4 vECUs on mainline QEMU" \
      org.opencontainers.image.licenses="GPL-2.0-or-later AND Apache-2.0"

CMD ["/bin/bash"]
