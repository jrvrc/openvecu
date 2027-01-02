#!/usr/bin/env python3
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
"""Validate a TOML timing description and compile it to the plugin's .tm format.

usage: tmc.py model.toml [-o model.tm]

Checks the schema (unknown keys, types, regexes, expressions), requires a
source for every rule, and prints a coverage summary (how many rules are
quoted from the documentation and how many are assumptions).

Phase 2 additions:
  * extends = "path/to/core.toml" composes core/SOC overlays recursively.
  * optional [fetch] / [bus] tables describe the instruction fetch engine
    (width_bits, buffer_bytes, overlap_exec, branch_flushes, optional
    base_latency and branch_overlaps_data).
  * [[memory]] accepts width_bits and prefetch in addition to the legacy
    base/size/fetch_ws/data_ws fields.
  * [[param]] supports kind = "conflict" with sources = [...] and optional
    documented_cycles / calibrated_cycles metadata (calibration never
    overwrites documented bounds).
  * [[pair]] supports discount or penalty, wildcard next = ["*"],
    independent/dependent predicates and on_prev attribution.
"""
import argparse
import os
import re
import sys
import tomllib

RULE_KEYS = {
    "name", "match", "mnemonic", "text", "cycles", "n",
    "branch_taken_extra", "mem", "redirect", "source", "assumed",
}
TOP_KEYS = {
    "extends", "core", "hz", "default", "default_source", "default_assumed",
    "memory", "rule", "param", "pair", "fetch", "bus",
}
MEM_KEYS = {
    "name", "base", "size", "width_bits", "fetch_ws", "data_ws", "prefetch",
    "source", "assumed",
}
PARAM_KEYS = {
    "name", "min", "max", "source", "sources", "kind",
    "documented_cycles", "calibrated_cycles", "assumed",
}
PAIR_KEYS = {"name", "prev", "next", "discount", "penalty",
             "independent", "dependent", "on_prev", "source"}
FETCH_KEYS = {
    "width_bits", "buffer_bytes", "overlap_exec", "branch_flushes",
    "base_latency", "branch_overlaps_data", "source", "assumed",
}
EXPR_RE = re.compile(r"^[0-9a-zA-Z_\s()+\-*/%<>&|^=!]+$")
N_RE = re.compile(r"^(imm|reg):(\d+):(\d+)$")
NUM_RE = re.compile(r"0[xX][0-9a-fA-F]+|\d+")
IDENT_RE = re.compile(r"[A-Za-z_]\w*")


def fail(msg):
    sys.exit(f"tmc: error: {msg}")


def expr_idents(expr):
    return set(IDENT_RE.findall(NUM_RE.sub("0", expr)))


def check_expr(expr, where, params, allow_n=True):
    if not EXPR_RE.match(expr):
        fail(f"{where}: invalid characters in expression {expr!r}")
    ids = expr_idents(expr)
    for ident in ids:
        if ident == "n":
            if not allow_n:
                fail(f"{where}: expression {expr!r} must not use the operand n")
        elif ident not in params:
            fail(f"{where}: unknown identifier {ident!r} in expression {expr!r} (declare it with [[param]])")
    py = IDENT_RE.sub("0", NUM_RE.sub("0", expr))
    try:
        compile(py, "<expr>", "eval")
    except SyntaxError as e:
        fail(f"{where}: bad expression {expr!r}: {e}")


def load_toml(path, stack=()):
    """Load a model with extends resolved relative to the including file."""
    real = os.path.realpath(path)
    if real in stack:
        fail(f"extends cycle: {' -> '.join(stack + (real,))}")
    try:
        with open(path, "rb") as f:
            m = tomllib.load(f)
    except OSError as e:
        fail(f"cannot read {path}: {e}")
    except tomllib.TOMLDecodeError as e:
        fail(f"{path}: invalid TOML: {e}")
    base_path = m.get("extends")
    if base_path is None:
        return m
    if not isinstance(base_path, str) or not base_path:
        fail(f"{path}: 'extends' must be a non-empty path string")
    if os.path.isabs(base_path):
        target = base_path
    else:
        target = os.path.join(os.path.dirname(os.path.abspath(path)), base_path)
    base = load_toml(target, stack + (real,))
    merged = dict(base)

    # Scalar keys override. extends itself is consumed.
    for key in ("core", "hz", "default", "default_source", "default_assumed"):
        if key in m:
            merged[key] = m[key]

    # fetch / bus are merged key-by-key so an SOC can refine a core table.
    for section in ("fetch", "bus"):
        if section in m:
            if not isinstance(m[section], dict):
                fail(f"{path}: [{section}] must be a table")
            table = dict(merged.get(section, {}))
            table.update(m[section])
            merged[section] = table

    # Named collections replace an entry of the same name in place, otherwise
    # append. This keeps base rule ordering (first match wins) intact while
    # allowing an SOC overlay to override a parameter or rule.
    for key in ("rule", "param", "pair"):
        if key in m:
            if not isinstance(m[key], list):
                fail(f"{path}: {key} must be an array of tables")
            out = list(merged.get(key, []))
            index = {e.get("name"): i for i, e in enumerate(out)
                     if isinstance(e, dict) and "name" in e}
            for e in m[key]:
                name = e.get("name") if isinstance(e, dict) else None
                if name is not None and name in index:
                    out[index[name]] = e
                else:
                    if name is not None:
                        index[name] = len(out)
                    out.append(e)
            merged[key] = out

    # Memory regions add to (and follow) the base regions.
    if "memory" in m:
        if not isinstance(m["memory"], list):
            fail(f"{path}: memory must be an array of tables")
        out = list(merged.get("memory", []))
        out.extend(m["memory"])
        merged["memory"] = out
    return merged


def int_range(v, where, what):
    """Normalize documented_cycles/calibrated_cycles to (lo, hi, text)."""
    if isinstance(v, bool):
        fail(f"{where}: {what} must be an integer, range table or string")
    if isinstance(v, int):
        if v < 0:
            fail(f"{where}: {what} must be non-negative")
        return v, v, None
    if isinstance(v, str):
        if not v.strip():
            fail(f"{where}: {what} must not be empty")
        return None, None, v
    if isinstance(v, list):
        if len(v) != 2 or not all(isinstance(x, int) and not isinstance(x, bool)
                                  for x in v):
            fail(f"{where}: {what} list must contain two integers")
        lo, hi = v
        if not 0 <= lo <= hi:
            fail(f"{where}: {what} min/max must satisfy 0 <= min <= max")
        return lo, hi, None
    if isinstance(v, dict):
        if set(v) - {"min", "max"} or not {"min", "max"} <= set(v):
            fail(f"{where}: {what} table keys must be min and max")
        lo, hi = v["min"], v["max"]
        if not (isinstance(lo, int) and isinstance(hi, int) and
                not isinstance(lo, bool) and not isinstance(hi, bool) and
                0 <= lo <= hi):
            fail(f"{where}: {what} min/max must be integers with 0 <= min <= max")
        return lo, hi, None
    fail(f"{where}: {what} must be an integer, a min/max table or a string")


def validate_fetch_table(m, section, path):
    if section not in m:
        return None
    t = m[section]
    where = f"{path}: [{section}]"
    if not isinstance(t, dict):
        fail(f"{where}: must be a table")
    extra = set(t) - FETCH_KEYS
    if extra:
        fail(f"{where}: unknown keys {sorted(extra)}")
    if "width_bits" in t:
        if not isinstance(t["width_bits"], int) or isinstance(t["width_bits"], bool) or \
                not (8 <= t["width_bits"] <= 1024 and t["width_bits"] % 8 == 0):
            fail(f"{where}: width_bits must be a multiple of 8 between 8 and 1024")
    if "buffer_bytes" in t:
        if not isinstance(t["buffer_bytes"], int) or isinstance(t["buffer_bytes"], bool) or \
                t["buffer_bytes"] < 0:
            fail(f"{where}: buffer_bytes must be a non-negative integer")
    if "base_latency" in t:
        if not isinstance(t["base_latency"], int) or isinstance(t["base_latency"], bool) or \
                t["base_latency"] < 0:
            fail(f"{where}: base_latency must be a non-negative integer")
    for key in ("overlap_exec", "branch_flushes", "branch_overlaps_data",
                "assumed"):
        if key in t and not isinstance(t[key], bool):
            fail(f"{where}: {key} must be true or false")
    if "source" in t and (not isinstance(t["source"], str) or not t["source"].strip()):
        fail(f"{where}: source must be a non-empty string")
    return t


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("model")
    ap.add_argument("-o", "--output")
    args = ap.parse_args()

    m = load_toml(args.model)

    extra = set(m) - (TOP_KEYS - {"extends"})
    if extra:
        fail(f"unknown top-level keys: {sorted(extra)}")
    for key in ("core", "default"):
        if key not in m:
            fail(f"missing '{key}'")
    if not isinstance(m["default"], int) or isinstance(m["default"], bool) or \
            m["default"] < 0:
        fail("'default' must be a non-negative integer")

    fetch_tbl = validate_fetch_table(m, "fetch", args.model)
    bus_tbl = validate_fetch_table(m, "bus", args.model)
    has_fetch = fetch_tbl is not None or bus_tbl is not None
    fetch_width = 32
    bus_width = 32
    buffer_bytes = 0
    overlap_exec = False
    branch_flushes = False
    branch_overlaps_data = False
    base_latency = 1
    if has_fetch:
        ft = fetch_tbl or {}
        bt = bus_tbl or {}
        fetch_width = ft.get("width_bits", bt.get("width_bits", 32))
        bus_width = bt.get("width_bits", ft.get("width_bits", fetch_width))
        buffer_bytes = ft.get("buffer_bytes", bt.get("buffer_bytes", 0))
        overlap_exec = ft.get("overlap_exec", bt.get("overlap_exec", False))
        branch_flushes = ft.get("branch_flushes",
                               bt.get("branch_flushes", False))
        branch_overlaps_data = ft.get(
            "branch_overlaps_data", bt.get("branch_overlaps_data", False))
        base_latency = ft.get("base_latency", bt.get("base_latency", 1))

    out = [f"# generated by tmc.py from {args.model}", f"# core: {m['core']}"]
    if "hz" in m:
        out.append(f"hz {m['hz']}")
    out.append(f"default {m['default']}")
    if has_fetch:
        fetch = "fetch %d %d %d %d %d %d" % (
            fetch_width, buffer_bytes, int(overlap_exec),
            int(branch_flushes), base_latency, bus_width)
        if branch_overlaps_data:
            fetch += " 1"
        out.append(fetch)

    params = {}
    for i, p in enumerate(m.get("param", [])):
        where = f"param[{i}]"
        extra = set(p) - PARAM_KEYS
        if extra:
            fail(f"{where}: unknown keys {sorted(extra)}")
        kind = p.get("kind", "range")
        if kind not in ("range", "conflict"):
            fail(f"{where}: kind must be 'range' or 'conflict'")
        if "name" not in p:
            fail(f"{where}: missing 'name'")
        if ("min" not in p or "max" not in p) and kind == "conflict" and \
                "documented_cycles" in p:
            dr = int_range(p["documented_cycles"], where, "documented_cycles")
            if dr[0] is None:
                fail(f"{where}: min/max required when documented_cycles is a string")
            p = dict(p)
            p.setdefault("min", dr[0])
            p.setdefault("max", dr[1])
        for key in ("min", "max"):
            if key not in p:
                fail(f"{where}: missing '{key}'")
        if not IDENT_RE.fullmatch(p["name"]) or p["name"] == "n":
            fail(f"{where}: bad parameter name {p['name']!r}")
        if not (isinstance(p["min"], int) and isinstance(p["max"], int) and
                not isinstance(p["min"], bool) and not isinstance(p["max"], bool)
                and 0 <= p["min"] <= p["max"]):
            fail(f"{where}: min/max must be integers with 0 <= min <= max")
        if p["name"] in params:
            fail(f"{where}: duplicate parameter {p['name']!r}")
        if kind not in ("range", "conflict"):
            fail(f"{where}: kind must be 'range' or 'conflict'")
        if "source" in p and (not isinstance(p["source"], str) or not p["source"].strip()):
            fail(f"{where}: source must be a non-empty string")
        sources = p.get("sources")
        if sources is not None:
            if not isinstance(sources, list) or not sources or \
                    any(not isinstance(s, str) or not s.strip() for s in sources):
                fail(f"{where}: sources must be a non-empty array of non-empty strings")
        if "source" not in p and sources is None:
            fail(f"{where}: missing 'source' or 'sources'")
        if kind == "conflict":
            if not sources or len(sources) < 2:
                fail(f"{where}: conflict parameter needs sources = [passage1, passage2, ...] citing both readings")
        if "assumed" in p and not isinstance(p["assumed"], bool):
            fail(f"{where}: assumed must be true or false")
        doc = cal = None
        if "documented_cycles" in p:
            doc = int_range(p["documented_cycles"], where, "documented_cycles")
        if "calibrated_cycles" in p:
            cal = int_range(p["calibrated_cycles"], where, "calibrated_cycles")
        params[p["name"]] = p
        out.append(f"param {p['name']} {p['min']} {p['max']}")
        # Preserve the old .tm format for ordinary legacy parameters; emit
        # metadata only when Phase 2 provenance/conflict fields are present.
        if any(k in p for k in ("kind", "sources", "documented_cycles",
                                "calibrated_cycles", "assumed")):
            def nums(r):
                if r is None or r[0] is None:
                    return -1, -1
                return r[0], r[1]
            dl, dh = nums(doc)
            cl, ch = nums(cal)
            out.append(
                "param_meta %s %s %d %d %d %d %d %d %d" % (
                    p["name"], kind, dl, dh, cl, ch,
                    1 if p.get("assumed", False) else 0,
                    1 if doc is not None else 0,
                    1 if cal is not None else 0))

    for i, mem in enumerate(m.get("memory", [])):
        where = f"memory[{i}]"
        extra = set(mem) - MEM_KEYS
        if extra:
            fail(f"{where}: unknown keys {sorted(extra)}")
        for key in ("base", "size", "fetch_ws", "data_ws"):
            if key not in mem:
                fail(f"{where}: missing '{key}'")
            if not isinstance(mem[key], int) or isinstance(mem[key], bool) or mem[key] < 0:
                fail(f"{where}: {key} must be a non-negative integer")
        width = mem.get("width_bits", fetch_width)
        if not isinstance(width, int) or isinstance(width, bool) or \
                not (8 <= width <= 1024 and width % 8 == 0):
            fail(f"{where}: width_bits must be a multiple of 8 between 8 and 1024")
        prefetch = mem.get("prefetch", False)
        if not isinstance(prefetch, bool):
            fail(f"{where}: prefetch must be true or false")
        if "assumed" in mem and not isinstance(mem["assumed"], bool):
            fail(f"{where}: assumed must be true or false")
        if "source" in mem and (not isinstance(mem["source"], str) or not mem["source"].strip()):
            fail(f"{where}: source must be a non-empty string")
        if "width_bits" in mem or "prefetch" in mem:
            out.append(
                f"wait {mem['base']} {mem['size']} {mem['fetch_ws']} "
                f"{mem['data_ws']} {width} {1 if prefetch else 0}")
        else:
            out.append(
                f"wait {mem['base']} {mem['size']} {mem['fetch_ws']} "
                f"{mem['data_ws']}")

    names = set()
    n_assumed = 0
    rules = m.get("rule", [])
    for i, r in enumerate(rules):
        where = f"rule[{i}]"
        extra = set(r) - RULE_KEYS
        if extra:
            fail(f"{where}: unknown keys {sorted(extra)}")
        for key in ("name", "cycles", "source"):
            if key not in r:
                fail(f"{where}: missing '{key}'")
        where = f"rule '{r['name']}'"
        if r["name"] in names:
            fail(f"{where}: duplicate name")
        names.add(r["name"])
        if not isinstance(r["source"], str) or not r["source"].strip():
            fail(f"{where}: source must be a non-empty string")
        if "match" not in r and "mnemonic" not in r and "text" not in r:
            fail(f"{where}: needs 'match', 'mnemonic' and/or 'text'")
        if "redirect" in r and not isinstance(r["redirect"], bool):
            fail(f"{where}: redirect must be true or false")
        if r.get("assumed", False):
            n_assumed += 1

        out.append(f"rule {r['name']}")
        for mask, value in r.get("match", []):
            if value & ~mask:
                fail(f"{where}: value 0x{value:x} has bits outside mask 0x{mask:x}")
            out.append(f"  mv {mask:#x} {value:#x}")
        if "mnemonic" in r:
            try:
                re.compile(r["mnemonic"])
            except re.error as e:
                fail(f"{where}: bad mnemonic regex: {e}")
            out.append(f"  mn {r['mnemonic']}")
        if "text" in r:
            try:
                re.compile(r["text"])
            except re.error as e:
                fail(f"{where}: bad text regex: {e}")
            out.append(f"  tx {r['text']}")
        cycles = r["cycles"]
        if isinstance(cycles, int):
            if isinstance(cycles, bool) or cycles < 0:
                fail(f"{where}: negative cycles")
        else:
            check_expr(cycles, where, params)
        out.append(f"  cycles {cycles}")
        if "n" in r:
            if r["n"] not in ("last", "reglist") and not N_RE.match(r["n"]):
                fail(f"{where}: 'n' must be 'last', 'reglist' or 'imm:<lsb>:<width>' / 'reg:<lsb>:<width>'")
            if r["n"] in ("last", "reglist"):
                out.append(f"  n {r['n']}")
            else:
                out.append("  n " + r["n"].replace(":", " "))
        elif isinstance(cycles, str) and "n" in expr_idents(cycles):
            fail(f"{where}: expression uses n but no 'n' operand is declared")
        if "branch_taken_extra" in r:
            extra = r["branch_taken_extra"]
            if isinstance(extra, str):
                check_expr(extra, where, params, allow_n=False)
            out.append(f"  branch {extra}")
        if r.get("mem", False):
            out.append("  mem")
        if r.get("redirect", False):
            out.append("  redirect")
        out.append("end")

    pair_count = 0
    for i, p in enumerate(m.get("pair", [])):
        where = f"pair[{i}]"
        extra = set(p) - PAIR_KEYS
        if extra or not {"name", "prev", "next", "source"} <= set(p):
            fail(f"{where}: keys must be {sorted(PAIR_KEYS)}")
        for side in ("prev", "next"):
            if not isinstance(p[side], list) or not p[side] or \
                    any(not isinstance(rn, str) or not rn for rn in p[side]):
                fail(f"{where}: {side} must be a non-empty array of rule names")
            for rn in p[side]:
                if rn == "*":
                    if side == "prev":
                        fail(f"{where}: wildcard '*' is only supported in next")
                    continue
                if rn not in names:
                    fail(f"{where}: {side} refers to unknown rule {rn!r}")
        has_discount = "discount" in p
        has_penalty = "penalty" in p
        if has_discount == has_penalty:
            fail(f"{where}: specify exactly one of discount or penalty")
        value_key = "discount" if has_discount else "penalty"
        if not isinstance(p[value_key], int) or isinstance(p[value_key], bool) \
                or p[value_key] < 0:
            fail(f"{where}: {value_key} must be a non-negative integer")
        for flag in ("independent", "dependent", "on_prev"):
            if flag in p and not isinstance(p[flag], bool):
                fail(f"{where}: {flag} must be true or false")
        if p.get("independent", False) and p.get("dependent", False):
            fail(f"{where}: independent and dependent are mutually exclusive")
        out.append(f"pair {p['name']}")
        out.append("  prev " + " ".join(p["prev"]))
        out.append("  next " + " ".join(p["next"]))
        out.append(f"  {value_key} {p[value_key]}")
        if p.get("independent", False):
            out.append("  independent")
        if p.get("dependent", False):
            out.append("  dependent")
        if p.get("on_prev", False):
            out.append("  on_prev")
        out.append("end")
        pair_count += 1

    text = "\n".join(out) + "\n"
    if args.output:
        with open(args.output, "w", newline="\n") as f:
            f.write(text)
    else:
        sys.stdout.write(text)
    default_assumed = m.get("default_assumed", False)
    fetch_note = ""
    if has_fetch:
        fetch_note = (
            f", fetch width={fetch_width} buffer={buffer_bytes}B "
            f"overlap={'yes' if overlap_exec else 'no'} "
            f"flush={'yes' if branch_flushes else 'no'}"
            f"{' data-redirect-overlap=yes' if branch_overlaps_data else ''}")
    print(
        f"tmc: {m['core']}: {len(rules)} rules, {n_assumed} assumed, "
        f"{len(params)} range parameters, {pair_count} pairing rules"
        f"{', default cost is an assumption' if default_assumed else ''}"
        f"{fetch_note}",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
