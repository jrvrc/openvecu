#!/usr/bin/env python3
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
"""Compare two cyclemodel JSON reports and optionally export profiles.

usage: diff_runs.py A.json B.json [--trace out.json] [--folded out.folded]

Prints total, per-window and per-rule cycle deltas (B - A).  --trace writes a
Perfetto/Chrome Trace Event JSON; --folded writes a folded-stack profile.
"""
import argparse
import json
import sys


def load(path):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if data.get("schema") != "cyclemodel.report.v1":
        sys.exit(f"{path}: unsupported schema {data.get('schema')!r}")
    return data


def rule_map(report):
    return {r["name"]: r for r in report.get("rules", [])}


def window_map(report):
    out = {}
    for i, w in enumerate(report.get("windows", [])):
        out[(w.get("start"), w.get("stop"), i)] = w
    return out


def delta(a, b):
    return int(b or 0) - int(a or 0)


def print_diff(a, b, label_a, label_b):
    ta, tb = a.get("totals", {}), b.get("totals", {})
    print(f"== totals: {label_a} -> {label_b} ==")
    for key in ("cycles_driven", "cycles_min", "cycles_max", "spread",
                "insns", "time_ns"):
        if key in ta or key in tb:
            av, bv = ta.get(key), tb.get(key)
            if isinstance(av, (int, float)) and isinstance(bv, (int, float)):
                d = bv - av
                print(f"  {key:14} {label_a}={av:>14g}  {label_b}={bv:>14g}  "
                      f"delta={d:>+14g}")
            else:
                print(f"  {key:14} {label_a}={av}  {label_b}={bv}")

    wa = a.get("windows", [])
    wb = b.get("windows", [])
    if wa or wb:
        print("\n== windows ==")
        n = max(len(wa), len(wb))
        for i in range(n):
            x = wa[i] if i < len(wa) else None
            y = wb[i] if i < len(wb) else None
            range_s = (f"{x.get('start') if x else '?'}.."
                       f"{x.get('stop') if x else '?'} / "
                       f"{y.get('start') if y else '?'}.."
                       f"{y.get('stop') if y else '?'}")
            ax = int(x.get("cycles_driven", 0)) if x else 0
            bx = int(y.get("cycles_driven", 0)) if y else 0
            print(f"  window[{i}] {range_s}: cycles {ax} -> {bx} "
                  f"({bx - ax:+d}), insns {x.get('insns', 0) if x else 0} -> "
                  f"{y.get('insns', 0) if y else 0}")

    ra, rb = rule_map(a), rule_map(b)
    names = sorted(set(ra) | set(rb))
    rows = []
    for name in names:
        x = ra.get(name, {})
        y = rb.get(name, {})
        ca = int(x.get("cycles_driven", x.get("cycles", 0)))
        cb = int(y.get("cycles_driven", y.get("cycles", 0)))
        ha = int(x.get("hits", 0))
        hb = int(y.get("hits", 0))
        sa = int(x.get("spread", 0))
        sb = int(y.get("spread", 0))
        rows.append((name, ha, hb, ca, cb, sa, sb))
    rows.sort(key=lambda r: (-abs(r[4] - r[3]), r[0]))
    print("\n== rules (sorted by |cycle delta|) ==")
    print(f"  {'rule':28} {'hits A':>9} {'hits B':>9} {'cycles A':>11} "
          f"{'cycles B':>11} {'delta':>10} {'spread A':>9} {'spread B':>9}")
    for name, ha, hb, ca, cb, sa, sb in rows:
        if not (ha or hb or ca or cb or sa or sb):
            continue
        print(f"  {name:28} {ha:9d} {hb:9d} {ca:11d} {cb:11d} "
              f"{cb - ca:+10d} {sa:9d} {sb:9d}")

    pa = {p["name"]: p for p in a.get("params", [])}
    pb = {p["name"]: p for p in b.get("params", [])}
    if pa or pb:
        print("\n== params (spread attribution) ==")
        for name in sorted(set(pa) | set(pb)):
            x = pa.get(name, {})
            y = pb.get(name, {})
            xa = int(x.get("spread_cycles", 0))
            xb = int(y.get("spread_cycles", 0))
            if xa or xb:
                print(f"  {name:12} {xa:10d} -> {xb:10d} ({xb - xa:+d})")


def write_folded(path, reports):
    with open(path, "w", encoding="utf-8") as f:
        for label, r in reports:
            for i, w in enumerate(r.get("windows", [])):
                c = int(w.get("cycles_driven", 0))
                if c:
                    f.write(f"cyclemodel;{label};window_{i} {c}\n")
            for rule in r.get("rules", []):
                c = int(rule.get("cycles_driven", rule.get("cycles", 0)))
                if c:
                    f.write(f"cyclemodel;{label};{rule['name']} {c}\n")


def write_trace(path, reports):
    events = []
    for pid, (label, r) in enumerate(reports, start=1):
        events.append({
            "name": f"process_name", "ph": "M", "pid": pid, "tid": 0,
            "args": {"name": label},
        })
        hz = float(r.get("model", {}).get("hz") or 100000000)
        def dur_us(cycles):
            return float(cycles) * 1e9 / hz / 1000.0
        totals = r.get("totals", {})
        events.append({
            "name": f"{label}: total", "ph": "X", "pid": pid, "tid": 1,
            "ts": 0.0, "dur": dur_us(totals.get("cycles_driven", 0)),
            "args": {"cycles": totals.get("cycles_driven", 0),
                     "cycles_min": totals.get("cycles_min", 0),
                     "cycles_max": totals.get("cycles_max", 0)},
        })
        for rule in r.get("rules", []):
            c = int(rule.get("cycles_driven", rule.get("cycles", 0)))
            if not c:
                continue
            events.append({
                "name": f"{label}: {rule['name']}", "ph": "X", "pid": pid,
                "tid": 2 if rule["name"] == "<default>" else 2,
                "ts": 0.0, "dur": dur_us(c),
                "args": {
                    "hits": rule.get("hits", 0),
                    "cycles": c,
                    "cycles_min": rule.get("cycles_min", 0),
                    "cycles_max": rule.get("cycles_max", 0),
                    "spread": rule.get("spread", 0),
                },
            })
        for i, w in enumerate(r.get("windows", [])):
            c = int(w.get("cycles_driven", 0))
            if not c:
                continue
            events.append({
                "name": f"{label}: window_{i} {w.get('start')}..{w.get('stop')}",
                "ph": "X", "pid": pid, "tid": 3, "ts": 0.0,
                "dur": dur_us(c),
                "args": {"cycles": c, "insns": w.get("insns", 0)},
            })
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"traceEvents": events, "displayTimeUnit": "ns"}, f,
                  indent=2)
        f.write("\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("report_a")
    ap.add_argument("report_b")
    ap.add_argument("--trace", metavar="FILE",
                    help="write Perfetto/Chrome Trace Event JSON")
    ap.add_argument("--folded", metavar="FILE",
                    help="write folded-stack profile")
    ap.add_argument("--label-a", default=None)
    ap.add_argument("--label-b", default=None)
    args = ap.parse_args()
    a, b = load(args.report_a), load(args.report_b)
    label_a = args.label_a or args.report_a
    label_b = args.label_b or args.report_b
    print_diff(a, b, label_a, label_b)
    if args.folded:
        write_folded(args.folded, [(label_a, a), (label_b, b)])
        print(f"\nwrote folded stack: {args.folded}")
    if args.trace:
        write_trace(args.trace, [(label_a, a), (label_b, b)])
        print(f"wrote Chrome trace: {args.trace}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
