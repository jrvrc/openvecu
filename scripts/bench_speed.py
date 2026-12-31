#!/usr/bin/env python3
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
"""Measure QEMU emulation speed with and without the cyclemodel plugin.

usage: bench_speed.py [--mode short|steady|both] [--runs N]
                      [--steady-runs N] [--targets riscv]

Two workload modes are measured:

* short  - fw/bench.elf (about 30k guest instructions).
           This includes the fixed QEMU process start-up (~64 ms), so it is
           dominated by startup; it is the Phase 0 short-run baseline.
* steady - fw/bench_loop.elf, a long mixed ALU/branch/load-store loop with
           >= 50M guest instructions so that the wall-clock time is dominated
           by actual emulation + plugin work (3.6M iterations = ~56M
           instructions).

For each target the script measures the median wall-clock time over N runs,
the simulated cycles reported by the plugin (`CYCLES total=... insns=...`
or the firmware's 0xFFFFFFFF end marker), the executed guest instructions,
the effective guest MIPS (instructions / wall second / 1e6) and the simulated
clock rate in MHz (model cycles / wall second / 1e6).

Stock QEMU has no plugin-driven cycle counter, so its simulated-cycle column
is not applicable. Its effective MIPS is computed with the deterministic
guest instruction count reported by the plugin run of the same ELF.
"""
import argparse
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QEMU_RV = os.path.join(ROOT, "build-qemu", "qemu-system-riscv32")
PLUGIN = os.path.join(ROOT, "plugin", "libcyclemodel.so")

TARGETS = {
    "riscv": {
        "qemu": QEMU_RV,
        "elf": os.path.join(ROOT, "fw", "bench.elf"),
        "steady_elf": os.path.join(ROOT, "fw", "bench_loop.elf"),
        "model": os.path.join(ROOT, "models", "picorv32.toml"),
        "marker": "0x800FFFF0",
        "machine": ["-M", "virt", "-bios", "none", "-nographic", "-m", "16M",
                    "-cpu", "rv32"],
        "wait": ["wait=0x80000000:0x100000:2:3"],
    },

}

CYCLES_RE = re.compile(r"^CYCLES total=(\d+) insns=(\d+) time_ns=(\S+)", re.M)
END_MARK_RE = re.compile(r"^MARK 4294967295 (\d+)$", re.M)


def compile_model(model, output):
    subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "tmc.py"),
                    model, "-o", output], check=True, capture_output=True)


def run_once(cmd, env, outfile=None):
    t0 = time.perf_counter_ns()
    proc = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          timeout=60)
    wall_ns = time.perf_counter_ns() - t0
    if proc.returncode != 0:
        raise RuntimeError(f"QEMU exited with status {proc.returncode}: {' '.join(cmd)}")
    cycles = insns = None
    if outfile:
        text = open(outfile, encoding="utf-8", errors="replace").read()
        m = CYCLES_RE.search(text)
        if not m:
            raise RuntimeError("plugin did not print a CYCLES line")
        total, insns = int(m.group(1)), int(m.group(2))
        # Prefer the cycle count at the firmware's 0xFFFFFFFF end marker:
        # QEMU's shutdown is asynchronous, so the spin loop after the finisher
        # can execute a variable number of extra instructions before exit.
        marker = END_MARK_RE.search(text)
        cycles = int(marker.group(1)) if marker else total
    return wall_ns, cycles, insns


def bench_target(name, spec, runs, env, tmpdir, mode):
    elf_key = "steady_elf" if mode == "steady" else "elf"
    missing = [p for p in (spec["qemu"], spec[elf_key], spec["model"], PLUGIN)
               if not os.path.exists(p)]
    if missing:
        print(f"SKIP {name}: missing {', '.join(os.path.relpath(p, ROOT) for p in missing)}")
        return None

    tm = os.path.join(tmpdir, f"{name}.tm")
    compile_model(spec["model"], tm)
    base = [spec["qemu"], *spec["machine"], "-kernel", spec[elf_key],
            "-monitor", "none", "-serial", "none"]

    scenarios = [
        ("stock QEMU (no plugin)", False, []),
        ("plugin (trace=off report=off)", True, []),
        ("plugin + wait= (2/3)", True, spec["wait"]),
        ("plugin timectl=on", True, ["timectl=on"]),
        ("plugin timectl=off", True, ["timectl=off"]),
    ]

    rows = []
    for label, use_plugin, extra in scenarios:
        outfile = os.path.join(tmpdir, f"{name}.log") if use_plugin else None
        if use_plugin:
            args = [f"model={tm}", f"marker={spec['marker']}",
                    "trace=off", "report=off", *extra]
            cmd = base + ["-plugin", PLUGIN + "," + ",".join(args),
                          "-d", "plugin", "-D", outfile]
        else:
            cmd = base

        # One warm-up run, then the measured runs.
        run_once(cmd, env, outfile)
        samples = [run_once(cmd, env, outfile) for _ in range(runs)]
        wall_ns = int(statistics.median(s[0] for s in samples))
        cycles = int(statistics.median(s[1] for s in samples)) if use_plugin else None
        insns = int(statistics.median(s[2] for s in samples)) if use_plugin else None
        rows.append({"label": label, "wall_ns": wall_ns, "cycles": cycles,
                     "insns": insns, "use_plugin": use_plugin})
    return rows


def fmt_int(value, width=12):
    if value is None:
        return f"{'n/a':>{width}}"
    return f"{value:>{width}}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("short", "steady", "both"), default="both",
                    help="workload mode (default both)")
    ap.add_argument("--runs", type=int, default=21,
                    help="measured runs per short-run scenario (default 21)")
    ap.add_argument("--steady-runs", type=int, default=3,
                    help="measured runs per steady-state scenario (default 3)")
    ap.add_argument("--targets", default="riscv")
    args = ap.parse_args()

    env = dict(os.environ)
    libdir = os.path.join(os.environ.get("HOME", ""), "local", "lib")
    env["LD_LIBRARY_PATH"] = libdir + (":" + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else "")
    env["PYTHONPATH"] = ROOT + (":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

    targets = [t.strip() for t in args.targets.split(",") if t.strip()]
    unknown = [t for t in targets if t not in TARGETS]
    if unknown:
        sys.exit(f"unknown target(s): {', '.join(unknown)}")

    with tempfile.TemporaryDirectory(prefix="bench_speed.") as tmpdir:
        ran = 0
        modes = ["short", "steady"] if args.mode == "both" else [args.mode]
        for mode in modes:
            for name in targets:
                n_runs = args.runs if mode == "short" else args.steady_runs
                rows = bench_target(name, TARGETS[name], n_runs, env, tmpdir, mode)
                if rows is None:
                    continue
                ran += 1
                ref_insns = next(r["insns"] for r in rows if r["use_plugin"])
                elf_key = "steady_elf" if mode == "steady" else "elf"
                label = "short-run (startup-dominated)" if mode == "short" else "steady-state"
                print(f"\n== {name} [{label}] "
                      f"({os.path.relpath(TARGETS[name][elf_key], ROOT)}), "
                      f"median of {n_runs} runs ==")
                print(f"{'scenario':<32} {'wall ms':>10} {'sim cycles':>12} "
                      f"{'insns':>10} {'MIPS':>9} {'sim MHz':>9}")
                for r in rows:
                    wall_ms = r["wall_ns"] / 1e6
                    insns = ref_insns
                    mips = insns / (r["wall_ns"] * 1e-9) / 1e6
                    mhz = r["cycles"] / (r["wall_ns"] * 1e-9) / 1e6 if r["cycles"] is not None else None
                    mhz_s = f"{'n/a':>9}" if mhz is None else f"{mhz:9.3f}"
                    print(f"{r['label']:<32} {wall_ms:10.3f} "
                          f"{fmt_int(r['cycles'])} {insns:10d} {mips:9.3f} {mhz_s}")
                print("  sim cycles: plugin cycle count at the firmware 0xFFFFFFFF end marker")
                print("  MIPS: deterministic guest instruction count from the plugin run / wall time")
                print("  stock QEMU: sim cycles n/a (no plugin); MIPS uses the same guest instruction count")
    return 0 if ran else 1


if __name__ == "__main__":
    sys.exit(main())
