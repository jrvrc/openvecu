#!/bin/bash
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
#
# Fast checks that do not rebuild QEMU.  Intended for local use and GitHub
# Actions: validates every timing model, provenance/redaction round-trips,
# JSON report diff/calibration tools, the standalone Remote-Port peer, the
# QEMU patch series (forbidden paths + diffstat), and Python syntax.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
TMP="$(mktemp -d "${TMPDIR:-/tmp}/ci_fast.XXXXXX")"
cleanup() {
    rm -rf "$TMP"
}
trap cleanup EXIT
export PYTHONDONTWRITEBYTECODE=1

echo "== [1/10] green-only tracked-file audit (pdf/xsd/verbatim/svd)"
ROOT="$ROOT" python3 - <<'PYAUDIT'
import os
import subprocess

root = os.environ["ROOT"]
try:
    out = subprocess.run(
        ["git", "-C", root, "ls-files", "-z", "--cached", "--others",
         "--exclude-standard"], check=True, capture_output=True).stdout
except (OSError, subprocess.CalledProcessError):
    out = subprocess.run(
        ["git", "-C", root, "ls-files", "-z"], check=True,
        capture_output=True).stdout
paths = [p for p in out.decode().split("\0") if p]
allowed_svd = "tests/fixtures/openvecu_demo.svd"
bad = []
for path in paths:
    base = os.path.basename(path)
    if base.endswith(".pdf") or base.endswith(".xsd") or \
            ".verbatim." in base:
        bad.append(path)
    if base.endswith(".svd") and path != allowed_svd:
        bad.append(path)
assert not bad, f"disallowed files present: {sorted(bad)}"
print(f"green-only files: ok ({len(paths)} paths; only {allowed_svd} allowed)")
PYAUDIT

echo "== [2/10] Python syntax (py_compile)"
ROOT="$ROOT" python3 - <<'PY'
import glob
import os
import py_compile
import tempfile

root = os.environ["ROOT"]
files = sorted(glob.glob(os.path.join(root, "scripts", "*.py")))
assert files, "no Python files found"
with tempfile.TemporaryDirectory(prefix="ci_pyc.") as td:
    for i, path in enumerate(files):
        py_compile.compile(path, cfile=os.path.join(td, f"{i}.pyc"),
                           doraise=True)
print(f"py_compile: ok ({len(files)} files)")
PY

echo "== [3/10] tmc.py schema: all models, core/soc extends, conflict params"
ROOT="$ROOT" TMP="$TMP" python3 - <<'PY'
import glob
import os
import subprocess
import sys

root = os.environ["ROOT"]
tmp = os.environ["TMP"]
tmc = os.path.join(root, "scripts", "tmc.py")
models = []
for pattern in ("models/*.toml", "models/core/*.toml",
                "models/soc/*.toml"):
    models.extend(sorted(glob.glob(os.path.join(root, pattern))))
assert models, "no models found"
for i, path in enumerate(models):
    out = os.path.join(tmp, f"model_{i}.tm")
    p = subprocess.run([sys.executable, tmc, path, "-o", out],
                       capture_output=True, text=True)
    assert p.returncode == 0, f"{path} failed: {p.stderr}"
    assert os.path.getsize(out) > 0, f"{path} produced an empty .tm"

def write(name, text):
    path = os.path.join(tmp, name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path

def run_tmc(path, out):
    return subprocess.run([sys.executable, tmc, path, "-o", out],
                          capture_output=True, text=True)

core = write("core.toml", '''core = "fast-core"
hz = "100m"
default = 1
default_source = "test default"
[fetch]
width_bits = 32
buffer_bytes = 8
overlap_exec = true
branch_flushes = true
base_latency = 2
assumed = true
source = "test fetch"
[bus]
width_bits = 32
[[param]]
name = "P"
kind = "conflict"
min = 2
max = 3
sources = ["passage one", "passage two"]
documented_cycles = { min = 2, max = 3 }
calibrated_cycles = 2
assumed = true
[[rule]]
name = "alu"
match = [[0x7f, 0x13]]
cycles = "P"
source = "test rule"
''')
soc = write("soc.toml", '''extends = "core.toml"
[[memory]]
base = 0x80000000
size = 0x100000
width_bits = 32
fetch_ws = 1
data_ws = 2
prefetch = true
source = "test memory"
assumed = true
''')
out = os.path.join(tmp, "soc.tm")
p = run_tmc(soc, out)
assert p.returncode == 0, f"synthetic soc failed: {p.stderr}"
text = open(out, encoding="utf-8").read()
for needle in ("fetch 32 8 1 1 2 32",
               "wait 2147483648 1048576 1 2 32 1",
               "param P 2 3",
               "param_meta P conflict 2 3 2 2 1 1 1",
               "rule alu"):
    assert needle in text, f"missing {needle!r} in compiled synthetic model"

bad_one_source = write("bad_conflict.toml", '''core = "bad"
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
assert run_tmc(bad_one_source, os.path.join(tmp, "bad.tm")).returncode != 0, \
    "conflict parameter with one source was accepted"

bad_key = write("bad_key.toml", '''core = "bad"
default = 1
unknown_key = 3
[[rule]]
name = "alu"
match = [[0x7f, 0x13]]
cycles = 1
source = "test"
''')
assert run_tmc(bad_key, os.path.join(tmp, "bad_key.tm")).returncode != 0, \
    "unknown top-level key was accepted"

a = write("cycle_a.toml", 'extends = "cycle_b.toml"\n')
write("cycle_b.toml", 'extends = "cycle_a.toml"\n')
assert run_tmc(a, os.path.join(tmp, "cycle.tm")).returncode != 0, \
    "extends cycle was accepted"
print(f"tmc: ok ({len(models)} shipped models + synthetic extends/conflict checks)")
PY

echo "== [4/10] check_sources.py + redact_sources.py round-trip"
ROOT="$ROOT" TMP="$TMP" python3 - <<'PY'
import os
import subprocess
import sys

root = os.environ["ROOT"]
tmp = os.environ["TMP"]
check_src = os.path.join(root, "scripts", "check_sources.py")
redact = os.path.join(root, "scripts", "redact_sources.py")

ds = os.path.join(tmp, "sheet.txt")
with open(ds, "w", encoding="utf-8") as f:
    f.write("=====PDF PAGE 1=====\n"
            "The ALU instruction takes one cycle in the timing table.\n"
            "=====PDF PAGE 2=====\n"
            "The manual prose says the same multiply takes three cycles.\n")

model = os.path.join(tmp, "model.toml")
with open(model, "w", encoding="utf-8") as f:
    f.write('''core = "synthetic"
default = 1
default_source = "default: 'ALU instruction takes one cycle' (PDF PAGE 1)"
[fetch]
width_bits = 32
assumed = true
source = "fetch: 'same multiply takes three cycles' (PDF PAGE 2)"
[[param]]
name = "P"
kind = "conflict"
min = 1
max = 3
sources = [
  "table: 'ALU instruction takes one cycle' (PDF PAGE 1)",
  "prose: 'multiply takes three cycles' (PDF PAGE 2)",
]
documented_cycles = { min = 1, max = 3 }
calibrated_cycles = 1
assumed = true
[[memory]]
base = 0x80000000
size = 0x100000
fetch_ws = 0
data_ws = 0
source = "memory: 'ALU instruction takes one cycle' (PDF PAGE 1)"
[[rule]]
name = "alu"
match = [[0x7f, 0x13]]
cycles = "P"
source = "rule: 'multiply takes three cycles' (PDF PAGE 2)"
''')

p = subprocess.run([sys.executable, check_src, model, ds],
                   capture_output=True, text=True)
assert p.returncode == 0, f"check_sources failed: {p.stdout}{p.stderr}"
redacted = os.path.join(tmp, "redacted.toml")
p = subprocess.run([sys.executable, redact, model, ds, redacted],
                   capture_output=True, text=True)
assert p.returncode == 0, f"redact_sources failed: {p.stdout}{p.stderr}"
rtext = open(redacted, encoding="utf-8").read()
for quote in ("takes one cycle", "takes three cycles"):
    assert quote not in rtext, f"unredacted quotation remained: {quote!r}"
assert "[p.1 #" in rtext and "[p.2 #" in rtext, "hashed page references missing"
p = subprocess.run([sys.executable, check_src, redacted, ds],
                   capture_output=True, text=True)
assert p.returncode == 0, f"check_sources failed after redaction: {p.stdout}{p.stderr}"

bad = os.path.join(tmp, "bad.toml")
with open(bad, "w", encoding="utf-8") as f:
    f.write('''core = "bad"
default = 1
default_source = "missing: 'this quotation is absent from the sheet'"
[[rule]]
name = "alu"
match = [[0x7f, 0x13]]
cycles = 1
source = "rule: 'this quotation is absent from the sheet'"
''')
p = subprocess.run([sys.executable, check_src, bad, ds],
                   capture_output=True, text=True)
assert p.returncode != 0, "check_sources accepted an absent quotation"
print("sources/redact: ok (quotes checked, redacted, re-checked, bad quote rejected)")
PY

echo "== [5/10] diff_runs.py + calibrate.py unit/smoke checks"
ROOT="$ROOT" TMP="$TMP" python3 - <<'PY'
import json
import os
import subprocess
import sys

root = os.environ["ROOT"]
tmp = os.environ["TMP"]
diff_runs = os.path.join(root, "scripts", "diff_runs.py")
calibrate = os.path.join(root, "scripts", "calibrate.py")

report_a = {
    "schema": "cyclemodel.report.v1",
    "schema_version": 1,
    "model": {"hz": 100000000},
    "totals": {"cycles_driven": 100, "cycles_min": 90, "cycles_max": 110,
               "spread": 20, "insns": 50, "time_ns": 1000},
    "windows": [{"start": "0x80000000", "stop": "0x80000100",
                 "cycles_driven": 100, "insns": 50}],
    "rules": [
        {"name": "alu", "hits": 40, "cycles_driven": 40, "spread": 0},
        {"name": "load", "hits": 10, "cycles_driven": 60, "spread": 20},
    ],
    "params": [{"name": "P", "spread_cycles": 20}],
    "markers": [],
}
report_b = {
    "schema": "cyclemodel.report.v1",
    "schema_version": 1,
    "model": {"hz": 100000000},
    "totals": {"cycles_driven": 130, "cycles_min": 90, "cycles_max": 150,
               "spread": 60, "insns": 50, "time_ns": 1300},
    "windows": [{"start": "0x80000000", "stop": "0x80000100",
                 "cycles_driven": 130, "insns": 50}],
    "rules": [
        {"name": "alu", "hits": 40, "cycles_driven": 40, "spread": 0},
        {"name": "load", "hits": 10, "cycles_driven": 90, "spread": 60},
    ],
    "params": [{"name": "P", "spread_cycles": 60}],
    "markers": [],
}
pa = os.path.join(tmp, "a.json")
pb = os.path.join(tmp, "b.json")
json.dump(report_a, open(pa, "w", encoding="utf-8"))
json.dump(report_b, open(pb, "w", encoding="utf-8"))
folded = os.path.join(tmp, "out.folded")
trace = os.path.join(tmp, "out.trace")
p = subprocess.run([sys.executable, diff_runs, pa, pb,
                    "--folded", folded, "--trace", trace, "--label-a", "A",
                    "--label-b", "B"], capture_output=True, text=True)
assert p.returncode == 0, f"diff_runs failed: {p.stdout}{p.stderr}"
assert "== totals: A -> B ==" in p.stdout and "delta=" in p.stdout
assert "load" in p.stdout and "P" in p.stdout
assert "cyclemodel;B;load 90" in open(folded, encoding="utf-8").read()
t = json.load(open(trace, encoding="utf-8"))
assert t.get("traceEvents") and any(e.get("ph") == "X" for e in t["traceEvents"])

model = os.path.join(tmp, "calmodel.toml")
with open(model, "w", encoding="utf-8") as f:
    f.write('''core = "cal"
default = 1
default_source = "test"
[[rule]]
name = "div"
match = [[0x7f, 0x33]]
cycles = 38
source = "test"
''')
report = {
    "schema": "cyclemodel.report.v1",
    "schema_version": 1,
    "model": {"hz": 100000000},
    "totals": {"cycles_driven": 114, "cycles_min": 114, "cycles_max": 114,
               "spread": 0, "insns": 3, "time_ns": 1140},
    "rules": [{"name": "div", "hits": 3, "cycles_driven": 114,
               "cycles_min": 114, "cycles_max": 114, "spread": 0}],
    "params": [],
    "markers": [],
}
pr = os.path.join(tmp, "cal.json")
json.dump(report, open(pr, "w", encoding="utf-8"))
gt = os.path.join(tmp, "gt.json")
json.dump({"cycles": 111}, open(gt, "w", encoding="utf-8"))
p = subprocess.run([sys.executable, calibrate, model, pr, gt],
                   capture_output=True, text=True)
assert p.returncode == 0, f"calibrate failed: {p.stdout}{p.stderr}"
assert "residual (ground_truth - model) = -3" in p.stdout
assert "FLAGGED: rule 'div'" in p.stdout and "calibrated_cycles=37" in p.stdout
json.dump({"cycles": 114}, open(gt, "w", encoding="utf-8"))
p = subprocess.run([sys.executable, calibrate, model, pr, gt],
                   capture_output=True, text=True)
assert p.returncode == 0 and "no residual" in p.stdout
print("diff_runs/calibrate: ok (text/folded/trace diff + residual flagging)")
PY

echo "== [6/10] rp_wire.h / standalone rp_peer build + protocol smoke"
if command -v cmake > /dev/null 2>&1 && command -v gcc > /dev/null 2>&1; then
    COSIM_BUILD="$TMP/cosim-build" bash scripts/build_cosim.sh
    test -x "$TMP/cosim-build/rp_peer"
    ROOT="$ROOT" TMP="$TMP" python3 - <<'PY'
import os
import socket
import struct
import subprocess
import time

tmp = os.environ["TMP"]
sock_path = os.path.join(tmp, "rp.sock")
log_path = os.path.join(tmp, "rp.jsonl")
peer = os.path.join(tmp, "cosim-build", "rp_peer")
proc = subprocess.Popen(
    [peer, "--socket", sock_path, "--log", log_path, "--hz", "100000000"],
    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
try:
    for _ in range(500):
        if os.path.exists(sock_path):
            break
        if proc.poll() is not None:
            raise RuntimeError("rp_peer exited before creating socket")
        time.sleep(0.01)
    else:
        raise RuntimeError("rp_peer socket did not appear")

    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5)
    s.connect(sock_path)

    def send(msg_type, seq, payload):
        s.sendall(struct.pack("<IHHII", 0x31585052, msg_type, 0, seq,
                              len(payload)) + payload)

    def recv():
        def rfull(n):
            buf = b""
            while len(buf) < n:
                chunk = s.recv(n - len(buf))
                if not chunk:
                    raise RuntimeError("unexpected EOF from rp_peer")
                buf += chunk
            return buf
        magic, msg_type, flags, seq, length = struct.unpack("<IHHII", rfull(16))
        assert magic == 0x31585052 and flags == 0, "bad header"
        return msg_type, seq, rfull(length)

    hello = struct.pack("<IIQ", 1, 7, 100000000) + b"ci_fast".ljust(48, b"\0")
    send(1, 1, hello)
    typ, seq, pl = recv()
    assert typ == 2 and seq == 1 and len(pl) == 64, "bad HELLO_ACK"
    ver, status, features, _ = struct.unpack("<IIII", pl[:16])
    assert ver == 1 and status == 0 and features & 4, "bad HELLO_ACK fields"

    send(3, 2, struct.pack("<QQQII", 1000, 10000, 0, 4, 0))
    typ, seq, pl = recv()
    assert typ == 4 and seq == 2, "bad READ_RESP"
    data, delay, _, status, _ = struct.unpack("<QQQII", pl[:32])
    assert data == 0x52500001 and delay == 0 and status == 0, "bad ID read"

    send(5, 3, struct.pack("<QQQQII", 2000, 20000, 4, 0xa5a55a5a, 4, 0))
    typ, seq, pl = recv()
    assert typ == 6 and seq == 3, "bad WRITE_RESP"
    send(3, 4, struct.pack("<QQQII", 3000, 30000, 4, 4, 0))
    typ, seq, pl = recv()
    data, _, _, status, _ = struct.unpack("<QQQII", pl[:32])
    assert typ == 4 and seq == 4 and data == 0xa5a55a5a and status == 0

    send(8, 5, struct.pack("<QQ", 4000, 40000))
    typ, seq, pl = recv()
    assert typ == 9 and seq == 5, "bad SYNC_RESP"
    s.close()
    rc = proc.wait(timeout=5)
    assert rc == 0, f"rp_peer exited {rc}"
    assert not os.path.exists(sock_path), "stale socket after peer exit"
    log = open(log_path, encoding="utf-8").read()
    for event in ("hello", "read", "write", "sync", "close"):
        assert f'"event":"{event}"' in log, f"missing {event} log event"
    print("rp peer smoke: ok (HELLO/READ/WRITE/SYNC, clean shutdown)")
finally:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
PY
else
    echo "SYNC: rp_peer build skipped (cmake and/or gcc not installed)"
fi

echo "== [7/10] svd2vecu.py + svd_stub_peer.py checks (no QEMU)"
python3 scripts/check_svd2vecu.py

echo "== [8/10] behavior_engine.py + fixture + stub peer checks (no QEMU)"
python3 scripts/check_behavior.py

echo "== [9/10] QEMU patch series: forbidden paths + diffstat"
ROOT="$ROOT" TMP="$TMP" python3 - <<'PY'
import glob
import os
import re
import subprocess

root = os.environ["ROOT"]
patches = sorted(glob.glob(os.path.join(root, "patches", "qemu-*", "*.patch")))
assert patches, "no QEMU patch series found"
forbidden_re = re.compile(r"^(target|tcg|accel|softmmu)/|^vl\.c$")
files = {}
try:
    out = subprocess.run(["git", "apply", "--numstat", *patches],
                         cwd=root, check=True, capture_output=True,
                         text=True).stdout
    for line in out.splitlines():
        added, removed, path = line.split("\t", 2)
        pa, pr = files.get(path, (0, 0))
        files[path] = (pa + int(added), pr + int(removed))
except (OSError, subprocess.CalledProcessError):
    # Fallback for environments without git: list files from diff headers.
    for patch in patches:
        for line in open(patch, encoding="utf-8"):
            if line.startswith("diff --git a/"):
                files[line.split()[2][2:]] = (0, 0)
forbidden = sorted(f for f in files if forbidden_re.match(f))
assert not forbidden, f"forbidden QEMU paths in patch series: {forbidden}"
added = sum(v[0] for v in files.values())
removed = sum(v[1] for v in files.values())
print(f"patches: {len(patches)} patches, {len(files)} files, "
      f"+{added}/-{removed}; forbidden paths: NONE")
for f in sorted(files):
    print(f"  {f} (+{files[f][0]}/-{files[f][1]})")
PY

echo "== [10/10] QEMU disassembly snapshot"
if [ -x build-qemu/qemu-system-riscv32 ] && \
   [ -f plugin/libcyclemodel.so ]; then
    python3 scripts/check_disasm.py
else
    echo "SKIP: check_disasm.py (build-qemu targets or plugin/libcyclemodel.so missing)"
fi

echo "ci_fast: OK"
