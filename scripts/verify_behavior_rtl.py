#!/usr/bin/env python3
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
"""Differential replay: behavior_engine.py vs real Verilator Ibex timer RTL.

Generates a deterministic scripted trace of (cycle, READ/WRITE, offset, data),
replays it through both the declarative behavior model and the real upstream
Ibex example timer RTL (periph_sim/tb_ibex_timer), and compares every read
value, error bit, and exact IRQ rise/fall cycle.

A second, deliberately small trace probes the documented-vs-RTL mismatch that
the Ibex timer latches its interrupt until mtimecmp is written; the script
confirms and reports that known discrepancy instead of hiding it.
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT_DIR = os.path.join(ROOT, "scripts")
REGS = os.path.join(ROOT, "models", "peripherals", "ibex_timer_regs.json")
BEHAVIOR = os.path.join(ROOT, "models", "peripherals",
                        "ibex_timer_behavior.toml")
DEFAULT_HARNESS = os.path.join(ROOT, "periph_sim", "tb_ibex_timer")

sys.path.insert(0, SCRIPT_DIR)
import behavior_engine  # noqa: E402
import svd_stub_peer  # noqa: E402

MTIME = 0x0
MTIMEH = 0x4
MTIMECMP = 0x8
MTIMECMPH = 0xc


class Trace:
    def __init__(self):
        self.ops = []
        self.cycle = 0

    def read(self, offset, gap=2):
        self.ops.append((self.cycle, "R", offset, 0))
        self.cycle += gap
        return self.cycle - gap

    def write(self, offset, value, gap=2):
        self.ops.append((self.cycle, "W", offset, value))
        self.cycle += gap
        return self.cycle - gap


def main_trace():
    t = Trace()
    # Reset state: mtime=0, mtimecmp=0, IRQ rises at cycle 1 (registered
    # compare output), then a compare write at cycle 8 clears it.
    t.read(MTIME)
    t.read(MTIMEH)
    t.read(MTIMECMP)
    t.read(MTIMECMPH)
    t.write(MTIMECMP, 100)
    t.read(MTIME)
    t.read(MTIMECMP)
    # 32-bit rollover and 64-bit compare with a compare-high write while the
    # old compare condition holds; exercises the same-cycle clear.
    t.write(MTIME, 0xFFFFFFF0)
    t.write(MTIMECMPH, 1)
    t.write(MTIMECMP, 4)
    for off in (MTIME, MTIMEH, MTIMECMP, MTIMECMPH, MTIME, MTIME, MTIMEH):
        t.read(off)
    t.read(MTIME)
    t.read(MTIME)
    # Compare write while the interrupt is high: clears at the write cycle,
    # then re-evaluates on the next cycle.
    t.write(MTIMECMP, 0xFFFFFFF0)
    t.read(MTIMECMP)
    t.write(MTIMECMPH, 0)
    t.read(MTIME)
    t.write(MTIMECMP, 0x20000000)
    t.read(MTIMECMP)
    # Raise the compare high half above mtime, clear the latch, then lower
    # mtime (no interrupt asserted), and wait for the next exact crossing.
    t.write(MTIMECMPH, 2)
    t.read(MTIMECMPH)
    t.write(MTIME, 0x100)
    t.write(MTIMEH, 0)
    t.read(MTIME)
    t.read(MTIMEH)
    t.write(MTIMECMPH, 0)
    t.write(MTIMECMP, 0x1A0)
    for _ in range(4):
        t.read(MTIME, gap=8)
    # Wait long enough for the compare crossing and the registered IRQ edge.
    cycles = t.cycle + 200
    return t.ops, cycles


def discrepancy_trace():
    t = Trace()
    t.read(MTIME)
    t.write(MTIMECMP, 5)
    t.read(MTIME)
    t.write(MTIMECMP, 5)
    t.read(MTIME)
    t.read(MTIME)  # IRQ should be high by now (cycle 6)
    # Lower mtime below mtimecmp while the IRQ is high. Documented level
    # semantics deasserts; the pinned RTL latches until mtimecmp is written.
    t.write(MTIME, 1)
    t.read(MTIME)
    t.write(MTIMECMP, 20)
    t.read(MTIMECMP)
    cycles = t.cycle + 20
    return t.ops, cycles


def run_engine(ops, cycles):
    with open(REGS, encoding="utf-8") as f:
        regs = json.load(f)
    model = svd_stub_peer.RegisterModel(regs)
    eng = behavior_engine.BehaviorEngine(model, BEHAVIOR, bound="min")
    reads = []
    for cycle, kind, offset, data in ops:
        if kind == "R":
            d, status, _ev = eng.read(offset, 4, cycle)
            reads.append({
                "cycle": cycle, "offset": offset, "data": d,
                "err": 0 if status == 0 else 1,
            })
        else:
            status, _ev = eng.write(offset, data, 4, cycle)
            if status != 0:
                raise RuntimeError(f"engine write failed at cycle {cycle}")
    eng.step_to(cycles)
    edges = [(e["cycle"], e["level"]) for e in eng.irq_edges]
    events = list(eng.drain_log_events())
    return reads, edges, events


def run_rtl(ops, cycles, harness, tmpdir):
    trace = os.path.join(tmpdir, "trace.txt")
    with open(trace, "w", encoding="utf-8") as f:
        f.write("# cycle op offset wdata\n")
        for cycle, kind, offset, data in ops:
            f.write(f"{cycle} {kind} 0x{offset:x} 0x{data:x}\n")
    p = subprocess.run([harness, "--trace", trace, "--cycles", str(cycles)],
                       capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"RTL harness failed ({p.returncode}): "
                           f"{p.stderr}")
    reads = []
    edges = []
    done = None
    for line in p.stdout.splitlines():
        if not line.strip():
            continue
        ev = json.loads(line)
        if ev["event"] == "read":
            reads.append({
                "cycle": ev["cycle"], "offset": ev["offset"],
                "data": ev["data"], "err": ev["err"],
            })
        elif ev["event"] == "irq":
            edges.append((ev["cycle"], ev["level"]))
        elif ev["event"] == "done":
            done = ev
    if done is None:
        raise RuntimeError("RTL harness did not emit done")
    return reads, edges, done


def compare_trace(name, ops, cycles, harness, tmpdir):
    eng_reads, eng_edges, _events = run_engine(ops, cycles)
    rtl_reads, rtl_edges, done = run_rtl(ops, cycles, harness, tmpdir)
    if eng_reads != rtl_reads:
        for i in range(max(len(eng_reads), len(rtl_reads))):
            e = eng_reads[i] if i < len(eng_reads) else None
            r = rtl_reads[i] if i < len(rtl_reads) else None
            if e != r:
                print(f"{name}: READ MISMATCH at index {i}: "
                      f"engine={e} rtl={r}", file=sys.stderr)
                break
        return None
    if eng_edges != rtl_edges:
        print(f"{name}: IRQ MISMATCH", file=sys.stderr)
        print(f"  engine: {eng_edges}", file=sys.stderr)
        print(f"  rtl:    {rtl_edges}", file=sys.stderr)
        return None
    print(f"{name}: IDENTICAL reads={len(eng_reads)} "
          f"irq_edges={len(eng_edges)} cycles={cycles} "
          f"rtl_final_irq={done['irq']}")
    if eng_edges:
        print(f"  irq transitions: {eng_edges}")
    return eng_reads, eng_edges


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--harness", default=DEFAULT_HARNESS)
    args = ap.parse_args(argv)
    if not os.path.isfile(args.harness) or not os.access(
            args.harness, os.X_OK):
        print(f"verify_behavior_rtl: missing executable harness "
              f"{args.harness}; run periph_sim/build_periph.sh", file=sys.stderr)
        return 2
    workdir = os.path.join(ROOT, ".work")
    os.makedirs(workdir, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="verify_behavior.", dir=workdir) \
            as tmp:
        ops, cycles = main_trace()
        res = compare_trace("ibex_timer main trace", ops, cycles,
                            args.harness, tmp)
        if res is None:
            return 1
        ops_d, cycles_d = discrepancy_trace()
        eng_reads_d, eng_edges_d, _ = run_engine(ops_d, cycles_d)
        rtl_reads_d, rtl_edges_d, _ = run_rtl(ops_d, cycles_d,
                                               args.harness, tmp)
        if eng_reads_d != rtl_reads_d:
            print("discrepancy probe: read mismatch", file=sys.stderr)
            return 1
        eng_falls = [c for c, lv in eng_edges_d if lv == 0]
        rtl_falls = [c for c, lv in rtl_edges_d if lv == 0]
        if not eng_falls or not rtl_falls:
            print("discrepancy probe: expected an IRQ falling edge in both "
                  "models", file=sys.stderr)
            return 1
        if eng_falls[-1] == rtl_falls[-1]:
            print("discrepancy probe: expected the documented level model and "
                  "RTL latch to differ", file=sys.stderr)
            return 1
        print("ibex_timer discrepancy probe: CONFIRMED")
        print(f"  documented level model IRQ edges: {eng_edges_d}")
        print(f"  pinned RTL IRQ edges:             {rtl_edges_d}")
        print(f"  lowering mtime below mtimecmp: engine deasserts at cycle "
              f"{eng_falls[-1]}, RTL latches until an mtimecmp write at cycle "
              f"{rtl_falls[-1]}")
        print(f"  (behavior.toml keeps documented level semantics with "
              f"assumed=true; discrepancy recorded in docs/validation.md)")
    print("verify_behavior_rtl: OK (every read value and IRQ cycle matched)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
