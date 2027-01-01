#!/usr/bin/env python3
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
"""Resolve ELF symbol addresses for cyclemodel plugin arguments.

usage:
  elf_symbols.py ELF [SYMBOL ...]
  elf_symbols.py --resolve ELF START:STOP [START:STOP ...] [--arg window]

Reads symbols with pyelftools when available, otherwise with the matching
`nm` (riscv64-unknown-elf-nm / riscv-none-elf-nm / nm, or $NM).  In --resolve
mode each token of a start:stop range may be a symbol name or a numeric
address; the result is printed as window=0xSTART:0xSTOP when --arg window is
used, or as 0xSTART:0xSTOP.
"""
import argparse
import os
import re
import shutil
import struct
import subprocess
import sys

EM_RISCV = 243
SYM_RE = re.compile(r"^([0-9a-fA-F]+)\s+([A-Za-z])\s+(\S+)")


class SymbolError(Exception):
    pass


def elf_machine(path):
    try:
        with open(path, "rb") as f:
            hdr = f.read(20)
        if hdr[:4] != b"\x7fELF":
            return None
        endian = "<" if hdr[5] == 1 else ">"
        return struct.unpack(endian + "H", hdr[18:20])[0]
    except OSError:
        return None


def read_symbols_pyelftools(path):
    try:
        from elftools.elf.elffile import ELFFile
    except ImportError:
        return None
    syms = {}
    try:
        with open(path, "rb") as f:
            ef = ELFFile(f)
            for sec in ef.iter_sections():
                if sec["sh_type"] != "SHT_SYMTAB":
                    continue
                for sym in sec.iter_symbols():
                    if not sym.name or sym["st_shndx"] == "SHN_UNDEF":
                        continue
                    syms.setdefault(sym.name, int(sym["st_value"]))
    except Exception:
        return None
    return syms


def nm_candidates(path):
    env_nm = os.environ.get("NM")
    if env_nm:
        return [env_nm]
    machine = elf_machine(path)
    names = []
    if machine == EM_RISCV:
        names += ["riscv64-unknown-elf-nm", "riscv-none-elf-nm"]
    names += ["nm"]
    return names


def read_symbols_nm(path):
    errors = []
    for tool in nm_candidates(path):
        exe = shutil.which(tool)
        if not exe:
            errors.append(f"{tool}: not found")
            continue
        try:
            out = subprocess.run([exe, "--defined-only", "-n", path],
                                 check=True, capture_output=True, text=True).stdout
        except subprocess.CalledProcessError:
            try:
                out = subprocess.run([exe, "-n", path], check=True,
                                     capture_output=True, text=True).stdout
            except subprocess.CalledProcessError as e:
                errors.append(f"{tool}: {e}")
                continue
        syms = {}
        for line in out.splitlines():
            m = SYM_RE.match(line)
            if m:
                addr = int(m.group(1), 16)
                syms.setdefault(m.group(3), addr)
        if syms:
            return syms
        errors.append(f"{tool}: no symbols")
    raise SymbolError("; ".join(errors) or "no symbol table")


def read_symbols(path):
    syms = read_symbols_pyelftools(path)
    if syms is not None:
        return syms, "pyelftools"
    return read_symbols_nm(path), "nm"


def parse_addr(tok, syms):
    if re.fullmatch(r"0[xX][0-9a-fA-F]+|\d+", tok):
        return int(tok, 0)
    if tok in syms:
        return syms[tok]
    raise SymbolError(f"unknown symbol {tok!r}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--resolve", action="store_true",
                    help="resolve START:STOP (or START:STOP ...) arguments")
    ap.add_argument("--arg", default=None,
                    help="prefix resolved output, e.g. --arg window -> window=0x..:0x..")
    ap.add_argument("elf")
    ap.add_argument("items", nargs="+")
    args = ap.parse_args()
    try:
        syms, backend = read_symbols(args.elf)
        if args.arg:
            args.resolve = True
        if args.resolve:
            for spec in args.items:
                if spec.count(":") != 1:
                    raise SymbolError(f"expected START:STOP, got {spec!r}")
                a, b = spec.split(":", 1)
                start = parse_addr(a, syms)
                stop = parse_addr(b, syms)
                rng = f"0x{start:x}:0x{stop:x}"
                print(f"{args.arg}={rng}" if args.arg else rng)
        else:
            if args.items == ["*"]:
                items = sorted(syms)
            else:
                items = args.items
            for name in items:
                if name not in syms:
                    raise SymbolError(f"unknown symbol {name!r}")
                print(f"{name} 0x{syms[name]:x}")
    except SymbolError as e:
        print(f"elf_symbols: error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
