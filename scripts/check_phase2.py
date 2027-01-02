#!/usr/bin/env python3
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
"""Regression checks for the Phase 2 model format and plugin metadata.

Checks:
  * [fetch]/[bus], extended [[memory]], extends overlays and conflict params
  * conflict param metadata (documented_cycles vs calibrated_cycles) in JSON
  * check_sources.py / redact_sources.py with multi-line sources arrays
  * split core/soc model files and stable legacy model paths
  * backward compatibility: models without [fetch]/[bus] still compile flat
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
CHECK_SRC = os.path.join(ROOT, "scripts", "check_sources.py")
REDACT = os.path.join(ROOT, "scripts", "redact_sources.py")


def env_with_lib():
    env = dict(os.environ)
    lib = os.path.join(os.environ.get("HOME", ""), "local", "lib")
    env["LD_LIBRARY_PATH"] = lib + (
        ":" + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else "")
    return env


ENV = env_with_lib()


def check(cond, msg):
    if not cond:
        sys.exit(f"check_phase2: FAIL: {msg}")


def run(cmd, **kw):
    return subprocess.run(cmd, env=ENV, capture_output=True, text=True, **kw)


def main():
    with tempfile.TemporaryDirectory(prefix="check_phase2.") as tmp:
        # 1. Split core/soc + extends + fetch/bus + extended memory.
        core = os.path.join(tmp, "core.toml")
        open(core, "w").write('''core = "test-core"
hz = "100m"
default = 1
default_source = "test default"
[fetch]
width_bits = 32
buffer_bytes = 8
overlap_exec = true
branch_flushes = true
base_latency = 1
branch_overlaps_data = true
assumed = true
source = "test fetch model"
[bus]
width_bits = 32
[[rule]]
name = "alu"
match = [[0x7f, 0x13]]
cycles = 3
source = "test rule"
[[pair]]
name = "alu_use"
prev = ["alu"]
next = ["*"]
penalty = 1
dependent = true
on_prev = true
source = "test pair"
''')
        soc = os.path.join(tmp, "soc.toml")
        open(soc, "w").write('''extends = "core.toml"
[[memory]]
base = 0x80000000
size = 0x100000
width_bits = 32
fetch_ws = 0
data_ws = 0
prefetch = true
source = "test memory"
''')
        tm = os.path.join(tmp, "soc.tm")
        p = run([sys.executable, TMC, soc, "-o", tm])
        check(p.returncode == 0, f"tmc split/extends failed: {p.stderr}")
        text = open(tm).read()
        check("fetch 32 8 1 1 1 32 1" in text, "fetch directive missing")
        check(re.search(r"wait 2147483648 1048576 0 0 32 1", text),
              "extended wait/memory directive missing")
        check("rule alu" in text, "extends did not inherit rules")
        check("pair alu_use" in text and "next *" in text and
              "penalty 1" in text and "dependent" in text and
              "on_prev" in text, "pair extension directives missing")

        # Legacy model without [fetch]/[bus] keeps compiling flat.
        flat_tm = os.path.join(tmp, "flat.tm")
        p = run([sys.executable, TMC, os.path.join(ROOT, "models/flat.toml"),
                 "-o", flat_tm])
        check(p.returncode == 0, f"legacy flat model failed: {p.stderr}")
        check("fetch " not in open(flat_tm).read(),
              "legacy model unexpectedly emitted fetch directive")

        # 2. Conflict parameter + provenance redaction round-trip.
        ds = os.path.join(tmp, "sheet.txt")
        open(ds, "w").write(
            "=====PDF PAGE 1=====\n"
            "The instruction takes two cycles in the timing table.\n"
            "=====PDF PAGE 2=====\n"
            "In prose the same instruction is said to take three cycles.\n")
        model = os.path.join(tmp, "conflict.toml")
        open(model, "w").write('''core = "test-conflict"
default = 1
default_source = "test default"
[[param]]
name = "P"
kind = "conflict"
min = 2
max = 3
sources = [
  "table: 'takes two cycles' (PDF PAGE 1)",
  "prose: 'take three cycles' (PDF PAGE 2)",
]
documented_cycles = { min = 2, max = 3 }
calibrated_cycles = 2
assumed = true
[[rule]]
name = "alu"
match = [[0x7f, 0x13]]
cycles = "P"
source = "test rule"
''')
        p = run([sys.executable, CHECK_SRC, model, ds])
        check(p.returncode == 0, f"check_sources failed on conflict sources: {p.stdout}{p.stderr}")
        redacted = os.path.join(tmp, "conflict_redacted.toml")
        p = run([sys.executable, REDACT, model, ds, redacted])
        check(p.returncode == 0, f"redact_sources failed: {p.stderr}")
        rtext = open(redacted).read()
        check("take three cycles" not in rtext and "[p.1 #" in rtext,
              "redaction did not replace multi-line source quotations")
        p = run([sys.executable, CHECK_SRC, redacted, ds])
        check(p.returncode == 0, f"check_sources failed after redaction: {p.stdout}")

        # A conflict parameter must cite at least two sources.
        bad = os.path.join(tmp, "bad_conflict.toml")
        open(bad, "w").write('''core = "bad"
default = 1
[[param]]
name = "P"
kind = "conflict"
min = 1
max = 2
sources = ["only one passage"]
[[rule]]
name = "alu"
match = [[0x7f, 0x13]]
cycles = "P"
source = "test"
''')
        p = run([sys.executable, TMC, bad, "-o", os.path.join(tmp, "bad.tm")])
        check(p.returncode != 0, "conflict param with one source was accepted")

        # 3. Plugin metadata: conflict param provenance + fetch metadata in JSON.
        run_model = os.path.join(tmp, "run.toml")
        open(run_model, "w").write('''core = "test-run"
default = 1
default_source = "test"
[fetch]
width_bits = 32
buffer_bytes = 4
overlap_exec = true
branch_flushes = true
base_latency = 3
branch_overlaps_data = true
assumed = true
source = "test"
[[param]]
name = "P"
kind = "conflict"
min = 2
max = 3
sources = ["passage one", "passage two"]
documented_cycles = 3
calibrated_cycles = 2
assumed = true
[[rule]]
name = "alu"
match = [[0x7f, 0x13]]
cycles = "P"
source = "test"
[[rule]]
name = "store"
match = [[0x7f, 0x23]]
cycles = 1
mem = true
source = "test"
''')
        tm = os.path.join(tmp, "run.tm")
        p = run([sys.executable, TMC, run_model, "-o", tm])
        check(p.returncode == 0, f"run model compile failed: {p.stderr}")
        out_json = os.path.join(tmp, "run.json")
        log = os.path.join(tmp, "run.log")
        cmd = [QEMU_RV, "-M", "virt", "-bios", "none", "-nographic", "-m",
               "16M", "-cpu", "rv32", "-kernel",
               os.path.join(ROOT, "fw", "bench.elf"), "-monitor", "none",
               "-serial", "none", "-plugin",
               PLUGIN + f",model={tm},marker=0x800FFFF0,trace=off,report=off,out={out_json}",
               "-d", "plugin", "-D", log]
        p = run(cmd, timeout=60)
        check(p.returncode == 0, f"QEMU failed: {p.stderr}")
        rep = json.load(open(out_json, encoding="utf-8"))
        check(rep.get("schema") == "cyclemodel.report.v1", "JSON schema changed")
        fetch = rep["model"].get("fetch", {})
        check(fetch.get("enabled") is True and fetch.get("width_bits") == 32 and
              fetch.get("buffer_bytes") == 4 and fetch.get("overlap_exec") is True and
              fetch.get("branch_flushes") is True and
              fetch.get("branch_overlaps_data") is True,
              "fetch metadata missing in JSON")
        par = rep["model"]["params"][0]
        check(par.get("kind") == "conflict" and
              par.get("documented_cycles") == {"min": 3, "max": 3} and
              par.get("calibrated_cycles") == {"min": 2, "max": 2} and
              par.get("min") == 2 and par.get("max") == 3,
              "conflict/documented/calibrated metadata not preserved")
        check(rep["model"]["params"][0].get("assumed") is True,
              "parameter assumed flag missing")
        check(len(rep.get("markers", [])) > 0, "JSON marker intervals missing")

        # 4. Split models exist and stable paths still validate/compile.
        for rel in ("models/core/picorv32.toml", "models/soc/picorv32.toml",
                    "models/core/ibex_small.toml", "models/soc/ibex_small.toml",
                    "models/core/hazard3.toml", "models/soc/hazard3.toml"):
            check(os.path.exists(os.path.join(ROOT, rel)), f"missing {rel}")
        for rel in ("models/picorv32.toml", "models/ibex_small.toml",
                    "models/picorv32_mn.toml", "models/hazard3.toml"):
            p = run([sys.executable, TMC, os.path.join(ROOT, rel),
                     "-o", os.path.join(tmp, os.path.basename(rel) + ".tm")])
            check(p.returncode == 0, f"{rel} failed to compile: {p.stderr}")

    print("phase2: ok (fetch/bus, extends core/soc, memory, conflict "
          "provenance/calibration, redaction)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
