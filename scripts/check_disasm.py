#!/usr/bin/env python3
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
"""Snapshot test for QEMU instruction disassembly.

Runs a tiny fixed RISC-V RV32IM instruction blob through QEMU's built-in
disassembler with the cyclemodel plugin's trace=on and compares the text
passed by QEMU's plugin API (qemu_plugin_insn_disas) with a golden snapshot.
The timing descriptions match on that text (mnemonics, operands,
pseudo-instructions), so a QEMU upgrade that changes it should fail this check
instead of silently breaking the regex rules.  The golden snapshot was
generated with QEMU 11.1.4.  A different QEMU build that changes the text fails
loudly with a per-address diff (use --show-actual to inspect/regenerate the
snapshot deliberately).

usage: check_disasm.py [--show-actual]
"""
import argparse
import os
import re
import struct
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QEMU_RV = os.path.join(ROOT, "build-qemu", "qemu-system-riscv32")
PLUGIN = os.path.join(ROOT, "plugin", "libcyclemodel.so")
FLAT_MODEL = os.path.join(ROOT, "models", "flat.toml")

EM_RISCV = 243

# RISC-V fixture: instructions at 0x80000000, followed by a data word at
# 0x80000100 and a store to the sifive_test finisher (0x100000) that exits.
# Encodings (little-endian words):
#   auipc t0,0; lw t1,0x100(t0); add t2,t1,t0; sub t3,t2,t1;
#   slli t3,t3,3; srli t4,t3,1; srai t4,t4,1; mv a0,t1;
#   mul t5,t4,t1; div t6,t5,t1; rem a1,t5,t1; xori a2,a1,0x55;
#   lui a3,0x12345; beq a1,a1,+4; bnez a1,+4; jal ra,+4; ret;
#   li a4,9; j +4; lui t2,0x100; sw t1,0(t2); ret (translated, not executed)
RV32_CODE = bytes.fromhex(
    "97020000"  # auipc t0,0x0      (0x00000297)
    "03a30210"  # lw t1,256(t0)     (0x1002a303)
    "b3035300"  # add t2,t1,t0      (0x005303b3)
    "338e6340"  # sub t3,t2,t1      (0x40638e33)
    "131e3e00"  # slli t3,t3,0x3    (0x003e1e13)
    "935e1e00"  # srli t4,t3,0x1    (0x001e5e93)
    "93de1e40"  # srai t4,t4,0x1    (0x401ede93)
    "13050300"  # mv a0,t1          (0x00030513)
    "338f6e02"  # mul t5,t4,t1      (0x026e8f33)
    "b34f6f02"  # div t6,t5,t1      (0x026f4fb3)
    "b3656f02"  # rem a1,t5,t1      (0x026f65b3)
    "13c65505"  # xori a2,a1,0x55   (0x0555c613)
    "b7563412"  # lui a3,0x12345    (0x123456b7)
    "6382b500"  # beq a1,a1,+4      (0x00b58263)
    "63920500"  # bnez a1,+4        (0x00059263)
    "ef004000"  # jal ra,+4         (0x004000ef)
    "13079000"  # li a4,9           (0x00900713)
    "6f004000"  # j +4              (0x0040006f)
    "b7031000"  # lui t2,0x100      (0x001003b7)
    "23a06300"  # sw t1,0(t2)       (0x0063a023)
    "67800000"  # ret (translated after exit store, not executed)
)
RV32_DATA = struct.pack("<I", 0x5555)

# Snapshot from the golden run: address -> whitespace-normalised disassembly
# text.  Extra instructions outside the fixture (QEMU's small virt boot ROM at
# 0x1000) are ignored; every fixture instruction must be present and equal.
EXPECTED = {
    "riscv": {
        0x80000000: 'auipc t0,0 # 0x80000000',
        0x80000004: 'lw t1,256(t0)',
        0x80000008: 'add t2,t1,t0',
        0x8000000c: 'sub t3,t2,t1',
        0x80000010: 'slli t3,t3,3',
        0x80000014: 'srli t4,t3,1',
        0x80000018: 'srai t4,t4,1',
        0x8000001c: 'mv a0,t1',
        0x80000020: 'mul t5,t4,t1',
        0x80000024: 'div t6,t5,t1',
        0x80000028: 'rem a1,t5,t1',
        0x8000002c: 'xori a2,a1,85',
        0x80000030: 'lui a3,74565',
        0x80000034: 'beq a1,a1,4 # 0x80000038',
        0x80000038: 'bnez a1,4 # 0x8000003c',
        0x8000003c: 'jal ra,4 # 0x80000040',
        0x80000040: 'addi a4,zero,9',
        0x80000044: 'j 4 # 0x80000048',
        0x80000048: 'lui t2,256',
        0x8000004c: 'sw t1,0(t2)',
        0x80000050: 'ret',
    },
}


def make_elf32(machine, entry, flags, segments):
    """Build a minimal ELF32 little-endian executable with PT_LOAD segments."""
    ehsize, phentsize = 52, 32
    phoff = ehsize
    dataoff = (phoff + phentsize * len(segments) + 3) & ~3
    ident = b"\x7fELF" + bytes([1, 1, 1, 0]) + b"\0" * 8
    header = struct.pack(
        "<16sHHIIIIIHHHHHH", ident, 2, machine, 1, entry, phoff, 0, flags,
        ehsize, phentsize, len(segments), 0, 0, 0)
    phdrs = bytearray()
    images = bytearray()
    for vaddr, data, memsz, pflags in segments:
        off = dataoff + len(images)
        phdrs += struct.pack("<IIIIIIII", 1, off, vaddr, vaddr,
                             len(data), memsz, pflags, 0x1000)
        images += data
        images += b"\0" * ((-len(images)) & 3)
    return header + bytes(phdrs) + b"\0" * (dataoff - phoff - len(phdrs)) + bytes(images)


def compile_flat(path):
    subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "tmc.py"),
                    FLAT_MODEL, "-o", path], check=True, capture_output=True)


def capture(qemu, cmd_args, elf_path, marker, env, tmpdir):
    tm = os.path.join(tmpdir, "flat.tm")
    if not os.path.exists(tm):
        compile_flat(tm)
    outfile = os.path.join(tmpdir, "plugin.log")
    plugin = (f"{PLUGIN},model={tm},marker={marker},trace=on,report=off")
    cmd = [qemu, *cmd_args, "-kernel", elf_path,
           "-monitor", "none", "-serial", "none",
           "-plugin", plugin, "-d", "plugin", "-D", outfile]
    proc = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, timeout=30)
    if proc.returncode != 0:
        raise RuntimeError(f"QEMU failed ({proc.returncode}):\n{proc.stderr[-2000:]}")
    seen = {}
    for line in proc.stderr.splitlines():
        if not line.startswith("TRANS "):
            continue
        m = re.match(r"TRANS\s+(0x[0-9a-f]+)\s+(.*?)\s+rule=", line)
        if not m:
            raise RuntimeError(f"cannot parse trace line: {line!r}")
        pc = int(m.group(1), 16)
        text = re.sub(r"\s+", " ", m.group(2)).strip()
        if pc in seen and seen[pc] != text:
            raise RuntimeError(f"inconsistent disassembly at 0x{pc:x}: {seen[pc]!r} vs {text!r}")
        seen[pc] = text
    return seen


def check_one(name, actual):
    expected = EXPECTED[name]
    bad = []
    for pc, text in expected.items():
        got = actual.get(pc)
        if got != text:
            bad.append(f"  0x{pc:x}: expected {text!r}, got {got!r}")
    if bad:
        print(f"{name}: FAIL ({len(bad)} difference(s))")
        print("\n".join(bad))
        return False
    print(f"{name}: ok ({len(expected)} instructions)")
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--show-actual", action="store_true",
                    help="print the captured snapshot and exit 0")
    args = ap.parse_args()

    env = dict(os.environ)
    libdir = os.path.join(os.environ.get("HOME", ""), "local", "lib")
    env["LD_LIBRARY_PATH"] = libdir + (":" + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else "")

    results = []
    with tempfile.TemporaryDirectory(prefix="check_disasm.") as tmpdir:
        compile_flat(os.path.join(tmpdir, "flat.tm"))

        if os.path.exists(QEMU_RV):
            elf = make_elf32(EM_RISCV, 0x80000000, 0, [
                (0x80000000, RV32_CODE, len(RV32_CODE), 5),
                (0x80000100, RV32_DATA, len(RV32_DATA), 4),
            ])
            path = os.path.join(tmpdir, "rv32.elf")
            open(path, "wb").write(elf)
            actual = capture(
                QEMU_RV,
                ["-M", "virt", "-bios", "none", "-nographic", "-m", "16M", "-cpu", "rv32"],
                path, "0x800FFFF0", env, tmpdir)
            if args.show_actual:
                print("riscv =", {f"0x{k:x}": v for k, v in sorted(actual.items())})
            else:
                results.append(check_one("riscv", actual))
        else:
            print("riscv: SKIP (build-qemu/qemu-system-riscv32 missing)")

    if args.show_actual:
        return 0
    if not results:
        return 1
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
