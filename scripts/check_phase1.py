#!/usr/bin/env python3
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
"""Regression checks for the Phase 1 plugin features.

Checks:
  * symbol helper + repeatable window= + JSON schema/report output
  * single-run cycles_min/cycles_max/cycles_driven versus bound=min/max runs
  * per-rule and per-param spread attribution sums
  * diff_runs.py text diff and folded / Chrome trace exports
  * cross-TB [[pair]] carry-over (normal TBs versus one-insn-per-tb)
"""
import json
import os
import re
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QEMU_RV = os.path.join(ROOT, "build-qemu", "qemu-system-riscv32")
PLUGIN = os.path.join(ROOT, "plugin", "libcyclemodel.so")
TMC = os.path.join(ROOT, "scripts", "tmc.py")
SYMS = os.path.join(ROOT, "scripts", "elf_symbols.py")
DIFF = os.path.join(ROOT, "scripts", "diff_runs.py")
CYCLES_RE = re.compile(r"^CYCLES total=(\d+) insns=(\d+) time_ns=\S+ "
                       r"cycles_min=(\d+) cycles_max=(\d+) cycles_driven=(\d+)",
                       re.M)


def env_with_lib():
    env = dict(os.environ)
    lib = os.path.join(os.environ.get("HOME", ""), "local", "lib")
    env["LD_LIBRARY_PATH"] = lib + (
        ":" + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else "")
    return env


ENV = env_with_lib()


def check(cond, msg):
    if not cond:
        sys.exit(f"check_phase1: FAIL: {msg}")


def compile_model(model, out):
    subprocess.run([sys.executable, TMC, os.path.join(ROOT, model), "-o", out],
                   check=True, capture_output=True, text=True)


def run_qemu(qemu, machine, elf, plugin_args, log):
    if os.path.exists(log):
        os.remove(log)
    cmd = [qemu, *machine, "-kernel", elf, "-monitor", "none",
           "-serial", "none", "-plugin", PLUGIN + "," + ",".join(plugin_args),
           "-d", "plugin", "-D", log]
    p = subprocess.run(cmd, env=ENV, capture_output=True, text=True,
                       timeout=60)
    check(p.returncode == 0, f"QEMU exited {p.returncode}: {' '.join(cmd)}")
    text = open(log, encoding="utf-8", errors="replace").read()
    m = CYCLES_RE.search(text)
    check(m is not None, f"no CYCLES line in {log}:\n{text}")
    return text, tuple(int(m.group(i)) for i in range(1, 6))


def marks(text):
    out = []
    for line in text.splitlines():
        if line.startswith("MARK "):
            out.append(line)
    return out


def main():
    with tempfile.TemporaryDirectory(prefix="check_phase1.") as tmp:
        rv_model = os.path.join(tmp, "picorv32.tm")
        compile_model("models/picorv32.toml", rv_model)

        # A temporary RISC-V model with a documented range parameter and a
        # pairing rule to exercise min/max/spread and cross-TB pairing.
        range_toml = os.path.join(tmp, "picorv32_range.toml")
        open(range_toml, "w").write(f'''extends = "{os.path.join(ROOT, "models/core/picorv32.toml")}"
[[param]]
name = "P"
min = 2
max = 4
source = "synthetic test range"
[[rule]]
name = "alu_reg_imm"
match = [[0x0000007f, 0x00000013]]
cycles = "P"
source = "synthetic test rule"
[[pair]]
name = "alu_pair"
prev = ["alu_reg_reg"]
next = ["alu_reg_imm"]
discount = 1
independent = true
source = "synthetic test pair"
''')
        range_model = os.path.join(tmp, "picorv32_range.tm")
        compile_model(range_toml, range_model)

        # 1. Symbol resolution, repeatable windows, JSON report.
        rv_elf = os.path.join(ROOT, "fw", "bench.elf")
        rng = subprocess.run(
            [sys.executable, SYMS, "--resolve", rv_elf, "main:_stack_top"],
            env=ENV, check=True, capture_output=True, text=True).stdout.strip()
        check(re.fullmatch(r"0x[0-9a-f]+:0x[0-9a-f]+", rng) is not None,
              f"bad resolved range {rng!r}")
        args = [f"model={rv_model}", "marker=0x800FFFF0", "trace=off",
                "report=off", f"window={rng}", "window=0x80000000:0x80000900",
                f"out={os.path.join(tmp, 'rv.json')}"]
        _, (_, _, _, _, _) = run_qemu(
            QEMU_RV, ["-M", "virt", "-bios", "none", "-nographic", "-m",
                      "16M", "-cpu", "rv32"], rv_elf, args,
            os.path.join(tmp, "rv.log"))
        rv = json.load(open(os.path.join(tmp, "rv.json"), encoding="utf-8"))
        check(rv.get("schema") == "cyclemodel.report.v1" and
              rv.get("schema_version") == 1, "JSON schema/version missing")
        check(len(rv.get("windows", [])) == 2, "repeatable windows missing")
        check(all(w["cycles_driven"] > 0 for w in rv["windows"]),
              "window should have counted cycles")
        check(sum(w["cycles_driven"] for w in rv["windows"]) <=
              rv["totals"]["cycles_driven"],
              "window cycles exceed total")
        check(all(w["cycles_min"] <= w["cycles_driven"] <= w["cycles_max"]
                  for w in rv["windows"]), "window min/max order")
        # A literal hex window gives the same result as the symbol-resolved one.
        rng_lit = subprocess.run(
            [sys.executable, SYMS, "--resolve", rv_elf, f"{rng}"],
            env=ENV, check=True, capture_output=True, text=True).stdout.strip()
        check(rng_lit == rng, "literal resolution mismatch")
        args2 = [f"model={rv_model}", "marker=0x800FFFF0", "trace=off",
                 "report=off", f"window={rng_lit}",
                 f"out={os.path.join(tmp, 'rv2.json')}"]
        run_qemu(QEMU_RV, ["-M", "virt", "-bios", "none", "-nographic", "-m",
                           "16M", "-cpu", "rv32"], rv_elf, args2,
                 os.path.join(tmp, "rv2.log"))
        rv2 = json.load(open(os.path.join(tmp, "rv2.json"), encoding="utf-8"))
        check(rv["windows"][0]["cycles_driven"] ==
              rv2["windows"][0]["cycles_driven"],
              "symbol and literal window differ")

        # 2. Single-run [min,max] versus separate bound=min/bound=max runs.
        rv_machine = ["-M", "virt", "-bios", "none", "-nographic", "-m",
                      "16M", "-cpu", "rv32"]
        min_json = os.path.join(tmp, "range_min.json")
        max_json = os.path.join(tmp, "range_max.json")
        _, cmin = run_qemu(QEMU_RV, rv_machine, rv_elf, [
            f"model={range_model}", "marker=0x800FFFF0", "bound=min",
            "trace=off", "report=off", f"out={min_json}"],
            os.path.join(tmp, "range_min.log"))
        _, cmax = run_qemu(QEMU_RV, rv_machine, rv_elf, [
            f"model={range_model}", "marker=0x800FFFF0", "bound=max",
            "trace=off", "report=off", f"out={max_json}"],
            os.path.join(tmp, "range_max.log"))
        a = json.load(open(min_json, encoding="utf-8"))
        b = json.load(open(max_json, encoding="utf-8"))
        ta, tb = a["totals"], b["totals"]
        check(ta["cycles_driven"] == cmin[0] == cmin[4] == ta["cycles_min"],
              "bound=min driven/min mismatch")
        check(tb["cycles_driven"] == cmax[0] == cmax[4] == tb["cycles_max"],
              "bound=max driven/max mismatch")
        check(ta["cycles_min"] == tb["cycles_min"] and
              ta["cycles_max"] == tb["cycles_max"] and
              ta["cycles_max"] == cmax[0] and
              ta["spread"] == ta["cycles_max"] - ta["cycles_min"],
              "single-run min/max disagree with separate runs")
        check(sum(r["cycles_driven"] for r in a["rules"]) ==
              ta["cycles_driven"], "per-rule cycles do not sum to total")
        check(sum(p["spread_cycles"] for p in a["params"]) ==
              ta["spread"], "per-param spread does not sum to total spread")
        check(any(r["spread"] for r in a["rules"]) and
              any(p["spread_cycles"] for p in a["params"]),
              "spread attribution is empty")

        # 3. diff_runs.py + folded stack + Chrome trace.
        trace_path = os.path.join(tmp, "diff.trace")
        folded_path = os.path.join(tmp, "diff.folded")
        diff = subprocess.run(
            [sys.executable, DIFF, min_json, max_json,
             "--trace", trace_path, "--folded", folded_path],
            env=ENV, check=True, capture_output=True, text=True).stdout
        check("== totals:" in diff and "== rules" in diff and
              "cycles_driven" in diff, "diff_runs text output incomplete")
        traces = json.load(open(trace_path, encoding="utf-8"))
        check("traceEvents" in traces and len(traces["traceEvents"]) > 0,
              "Chrome trace export empty")
        folded = open(folded_path, encoding="utf-8").read()
        check("cyclemodel;" in folded and "alu_reg_imm" in folded,
              "folded stack export incomplete")

        # 4. Cross-TB [[pair]] carry-over: one instruction per TB must
        #    give exactly the same marker cycle counts as normal TBs.
        base_plugin = [f"model={range_model}", "marker=0x800FFFF0",
                       "bound=min", "trace=off", "report=off"]
        normal, _ = run_qemu(QEMU_RV, rv_machine, rv_elf, base_plugin,
                             os.path.join(tmp, "pair_normal.log"))
        log = os.path.join(tmp, "pair_one.log")
        if os.path.exists(log):
            os.remove(log)
        cmd = [QEMU_RV, *rv_machine, "-accel", "tcg,one-insn-per-tb=on",
               "-kernel", rv_elf, "-monitor", "none", "-serial", "none",
               "-plugin", PLUGIN + "," + ",".join(base_plugin),
               "-d", "plugin", "-D", log]
        p = subprocess.run(cmd, env=ENV, capture_output=True, text=True,
                           timeout=60)
        check(p.returncode == 0, "one-insn-per-tb QEMU run failed")
        one = open(log, encoding="utf-8", errors="replace").read()
        mn, mo = marks(normal), marks(one)
        check(len(mn) > 0 and mn == mo,
              "cross-TB pairing mismatch between normal and one-insn-per-tb")

    print("phase1: ok (windows+JSON, single-run min/max, spread, diff/trace, "
          "cross-TB pairing)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
