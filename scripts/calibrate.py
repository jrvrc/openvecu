#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 jrvrc
"""Compare a timing model against ground-truth interval cycles and rank suspects.

usage:
  calibrate.py MODEL.toml PLUGIN_REPORT.json GROUND_TRUTH [options]

GROUND_TRUTH may be:
  * Verilator/QEMU marker output (`MARK <id> <cycle>` lines);
  * a JSON log with `markers` / `marks`, `intervals` or `windows` (silicone
    DWT->CYCCNT / mcycle captures use the same schema);
  * a JSON object with a single `cycles`/`total` number.

The plugin report is the schema `cyclemodel.report.v1` JSON written by
`out=<file.json>`.  Calibration never overwrites the documented model bounds:
it only prints residuals and suggested, separately tracked calibrated values
(see `calibrated_cycles` in docs/timing_spec.md).
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tmc  # noqa: E402

END_MARKER = 0xFFFFFF00


def marker_intervals(pairs):
    """pairs: [(id, cycle)] -> list of (id, cycles) between consecutive markers."""
    out = []
    for (ia, ca), (ib, cb) in zip(pairs, pairs[1:]):
        if ib >= END_MARKER or ia >= END_MARKER:
            continue
        out.append((ib, cb - ca))
    return out


def parse_marker_lines(text):
    pairs = []
    for line in text.splitlines():
        p = line.split()
        if len(p) == 3 and p[0] == "MARK":
            try:
                pairs.append((int(p[1], 0), int(p[2], 0)))
            except ValueError:
                pass
    return pairs


def load_ground_truth(path):
    """Return dict with keys: intervals [(label, cycles)], total, source."""
    raw = open(path, encoding="utf-8", errors="replace").read()
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        obj = None

    if obj is not None:
        if isinstance(obj, list):
            if all(isinstance(x, (int, float)) for x in obj):
                iv = [(f"i{i}", int(x)) for i, x in enumerate(obj)]
                return {"intervals": iv, "total": sum(int(x) for x in obj)}
            if all(isinstance(x, dict) for x in obj):
                iv = []
                for i, x in enumerate(obj):
                    c = x.get("cycles", x.get("cycles_driven"))
                    if c is not None:
                        iv.append((x.get("name", x.get("id", f"i{i}")), int(c)))
                if iv:
                    return {"intervals": iv, "total": sum(c for _, c in iv)}
        if isinstance(obj, dict):
            if "markers" in obj or "marks" in obj:
                ms = obj.get("markers", obj.get("marks"))
                pairs = []
                for m in ms:
                    if isinstance(m, dict):
                        pairs.append((int(m.get("id", 0)), int(m.get("cycle", 0))))
                    elif isinstance(m, (list, tuple)) and len(m) >= 2:
                        pairs.append((int(m[0]), int(m[1])))
                if pairs:
                    iv = marker_intervals(pairs)
                    return {"intervals": iv, "total": sum(c for _, c in iv)}
            if "intervals" in obj:
                iv = []
                for i, x in enumerate(obj["intervals"]):
                    if isinstance(x, dict):
                        c = x.get("cycles", x.get("cycles_driven", x.get("total")))
                        if c is not None:
                            iv.append((x.get("name", x.get("id", f"i{i}")), int(c)))
                    else:
                        iv.append((f"i{i}", int(x)))
                if iv:
                    return {"intervals": iv, "total": sum(c for _, c in iv)}
            if "windows" in obj:
                iv = []
                for i, w in enumerate(obj["windows"]):
                    c = w.get("cycles", w.get("cycles_driven"))
                    if c is not None:
                        iv.append((w.get("name", w.get("start", f"w{i}")), int(c)))
                if iv:
                    return {"intervals": iv, "total": sum(c for _, c in iv)}
            for key in ("cycles", "total", "cycles_driven"):
                if isinstance(obj.get(key), (int, float)):
                    return {"intervals": [("total", int(obj[key]))],
                            "total": int(obj[key])}

    pairs = parse_marker_lines(raw)
    if pairs:
        iv = marker_intervals(pairs)
        return {"intervals": iv, "total": sum(c for _, c in iv)}
    # Plain list of numbers in a text file (one interval per line).
    vals = []
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.isdigit():
            vals.append(int(line))
    if vals:
        iv = [(f"i{i}", v) for i, v in enumerate(vals)]
        return {"intervals": iv, "total": sum(vals)}
    raise SystemExit(f"calibrate: cannot parse ground truth {path}")


def load_plugin_report(path):
    obj = json.load(open(path, encoding="utf-8"))
    if obj.get("schema") != "cyclemodel.report.v1":
        print(f"calibrate: warning: {path} has schema {obj.get('schema')!r}",
              file=sys.stderr)
    iv = []
    ms = obj.get("markers")
    if isinstance(ms, list) and ms:
        pairs = [(int(m["id"]), int(m["cycle"])) for m in ms
                 if isinstance(m, dict) and "id" in m and "cycle" in m]
        iv = marker_intervals(pairs)
    if not iv:
        wins = obj.get("windows")
        if isinstance(wins, list) and wins:
            iv = []
            for i, w in enumerate(wins):
                if isinstance(w, dict):
                    c = w.get("cycles_driven", w.get("cycles"))
                    if c is not None:
                        iv.append((w.get("start", f"w{i}"), int(c)))
    return obj, iv


def model_rule_info(model):
    info = {}
    for r in model.get("rule", []):
        dynamic = False
        if "n" in r and isinstance(r["n"], str) and r["n"].startswith("reg:"):
            dynamic = True
        if isinstance(r.get("cycles"), str):
            if "n" in tmc.expr_idents(r["cycles"]):
                dynamic = True
        if "branch_taken_extra" in r:
            dynamic = True
        info[r.get("name")] = {"dynamic": dynamic, "toml": r}
    return info


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("model")
    ap.add_argument("report", nargs="?")
    ap.add_argument("ground_truth", nargs="?")
    ap.add_argument("--json", "--report", dest="report_opt")
    ap.add_argument("--ground-truth", "--rtl", "--gt", dest="gt_opt")
    ap.add_argument("--top", type=int, default=8)
    args = ap.parse_args()
    report_path = args.report_opt or args.report
    gt_path = args.gt_opt or args.ground_truth
    if not report_path or not gt_path:
        ap.error("MODEL, plugin JSON report and ground truth are required")

    model = tmc.load_toml(args.model)
    report, plugin_iv = load_plugin_report(report_path)
    gt = load_ground_truth(gt_path)
    rule_info = model_rule_info(model)

    totals = report.get("totals", {})
    rules = report.get("rules", [])
    params_json = {p.get("name"): p for p in report.get("params", []) if isinstance(p, dict)}

    # Prefer marker-aligned interval totals; otherwise use the plugin report total.
    if plugin_iv and len(plugin_iv) == len(gt["intervals"]):
        model_cycles = sum(c for _, c in plugin_iv)
        basis = "marker intervals"
        interval_res = [
            (gt["intervals"][i][0], gt["intervals"][i][1], plugin_iv[i][1],
             gt["intervals"][i][1] - plugin_iv[i][1])
            for i in range(len(plugin_iv))
        ]
    else:
        model_cycles = int(totals.get("cycles_driven",
                                      totals.get("cycles", 0)))
        basis = "report total"
        interval_res = []

    gt_cycles = int(gt["total"])
    residual = gt_cycles - model_cycles
    pct = 100.0 * residual / gt_cycles if gt_cycles else 0.0
    print(f"calibrate: model={args.model}")
    print(f"calibrate: ground truth={gt_cycles} cycles ({len(gt['intervals'])} intervals)")
    print(f"calibrate: model {basis}={model_cycles} cycles")
    print(f"calibrate: residual (ground_truth - model) = {residual:+d} cycles ({pct:+.3f}%)")

    if interval_res:
        bad = sorted(interval_res, key=lambda x: -abs(x[3]))[:5]
        if any(x[3] for x in bad):
            print("interval residuals (largest first):")
            for name, gtc, mc, d in bad:
                if d:
                    print(f"  {name}: ground_truth={gtc} model={mc} residual={d:+d}")

    # Rank rules that could explain the residual by an integer cycles/instruction
    # adjustment.  Dynamic/expression rules are preferred when hits tie because
    # constants such as mulh and a divisor-dependent div can share the same hit
    # count (39 in Ibex's muldiv workload).
    cands = []
    for r in rules:
        name = r.get("name")
        hits = int(r.get("hits", 0))
        cyc = int(r.get("cycles_driven", r.get("cycles", 0)))
        if name == "<default>" or hits <= 0 or cyc <= 0:
            continue
        unit = cyc / hits
        delta = int(round(residual / hits))
        if delta == 0:
            continue
        predicted = delta * hits
        remainder = residual - predicted
        info = rule_info.get(name, {})
        dynamic = bool(info.get("dynamic", False))
        # Exact integer-per-hit explanations rank first, then dynamic rules,
        # then smaller unexplained remainder.
        cands.append((abs(remainder), 0 if dynamic else 1, -hits, name,
                      hits, cyc, unit, delta, predicted, remainder, dynamic))
    cands.sort(key=lambda x: (x[0], x[1], x[2]))
    print(f"top rules explaining residual ({args.top}):")
    if not cands:
        print("  (none; residual is zero or smaller than one cycle over every rule)")
    flagged = []
    for rank, (absrem, _dynsort, _nh, name, hits, cyc, unit, delta,
               predicted, remainder, dynamic) in enumerate(cands[:args.top], 1):
        suggested = unit + delta
        tag = []
        if dynamic:
            tag.append("dynamic operand/expression")
        if remainder == 0:
            tag.append("exact integer per-hit fit")
        print(f"  {rank}. {name}: hits={hits} model_cycles={cyc} "
              f"({unit:.3f}/insn) delta={delta:+d}/insn "
              f"predicted_residual={predicted:+d} unexplained={remainder:+d}"
              f"{' [' + ', '.join(tag) + ']' if tag else ''}")
        if remainder == 0:
            lo = hi = None
            if abs(unit - round(unit)) < 1e-9:
                lo = hi = int(round(unit)) + delta
            elif isinstance(dynamic, bool):
                lo = unit + delta
                hi = unit + delta
            flagged.append((name, hits, unit, delta, lo, hi, dynamic))

    # Prefer dynamic/expression rules for the headline flag when a static rule
    # happens to share the same hit count (e.g. Ibex's div and mulh both run 39
    # times in muldiv); still keep static exact candidates in the top table.
    if any(x[6] for x in flagged):
        flagged = [x for x in flagged if x[6]]

    # Parameter attribution.  Documented and calibrated cycles stay separate.
    print("top params:")
    any_param = False
    for p in model.get("param", []):
        pj = params_json.get(p.get("name"), {})
        spread = pj.get("spread_cycles", 0)
        doc = pj.get("documented_cycles")
        cal = pj.get("calibrated_cycles")
        kind = pj.get("kind", p.get("kind", "range"))
        if spread or doc or cal or kind == "conflict":
            any_param = True
            extra = []
            if doc:
                extra.append(f"documented_cycles={doc}")
            if cal:
                extra.append(f"calibrated_cycles={cal}")
            if kind == "conflict":
                extra.append("kind=conflict")
            print(f"  {p.get('name')}: documented=[{p.get('min')}..{p.get('max')}] "
                  f"spread_cycles={spread} " + " ".join(extra))
    if not any_param:
        print("  (none declared)")

    if residual == 0:
        print("calibrate: no residual; model matches ground truth on this capture")
    else:
        for name, hits, unit, delta, lo, hi, _dynamic in flagged:
            if lo is not None and lo == hi and abs(lo - round(lo)) < 1e-9:
                print(f"FLAGGED: rule '{name}': {hits} hits x {delta:+d} cycle/insn "
                      f"= residual {residual:+d}; documented cost "
                      f"{unit:.3f} -> suggested calibrated_cycles={int(round(lo))}")
            else:
                print(f"FLAGGED: rule '{name}': {hits} hits x {delta:+d} cycle/insn "
                      f"= residual {residual:+d}; suggested calibrated_cycles ~ "
                      f"{lo:.3f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
