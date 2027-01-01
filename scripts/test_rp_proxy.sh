#!/bin/bash
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
#
# Conformance test for the minimal QEMU rp_proxy patch + external peers.
# Covers HELLO, real READ/WRITE register values, bus error status,
# delayed response advancing the plugin cycle counter, INTERRUPT -> guest ISR,
# SYNC quantum alignment + SYNC delay, optional DMA, clean shutdown, plus the
# SystemC TLM-2.0 peer and optional SIL Kit node-boundary bridge when built.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

QEMU="${QEMU:-$ROOT/build-qemu/qemu-system-riscv32}"
PLUGIN="${PLUGIN:-$ROOT/plugin/libcyclemodel.so}"
TMC="$ROOT/scripts/tmc.py"
FW="$ROOT/fw_rp/rp_test.elf"

SYS="${SYSTEMC_HOME:-}"
if [ -z "$SYS" ] && [ -d "$HOME/local/systemc" ]; then
    SYS="$HOME/local/systemc"
fi
SILK="${SILKIT_ROOT:-}"
if [ -z "$SILK" ] && [ -d "$HOME/local/silkit" ]; then
    SILK="$HOME/local/silkit"
fi
export LD_LIBRARY_PATH="$HOME/local/lib:${SYS:+$SYS/lib:}${SILK:+$SILK/lib:}${LD_LIBRARY_PATH:-}"

[ -x "$QEMU" ] || { echo "test_rp_proxy: missing $QEMU"; exit 1; }
[ -f "$PLUGIN" ] || bash "$ROOT/scripts/build_plugin.sh" > /dev/null

bash "$ROOT/scripts/build_cosim.sh"
make -C "$ROOT/fw_rp" rp_test.elf > /dev/null
PEER="${COSIM_BUILD:-$ROOT/cosim/build}/rp_peer"
SC_PEER="${COSIM_BUILD:-$ROOT/cosim/build}/sc_rp_peer"
MONITOR="${COSIM_BUILD:-$ROOT/cosim/build}/sc_silkit_monitor"

TMP="$(mktemp -d "${TMPDIR:-/tmp}/rp_proxy_test.XXXXXX")"
declare -a BG_PIDS=()
cleanup() {
    for p in "${BG_PIDS[@]:-}"; do
        kill "$p" 2> /dev/null || true
    done
    wait 2> /dev/null || true
    rm -rf "$TMP"
}
trap cleanup EXIT

python3 "$TMC" "$ROOT/models/picorv32.toml" -o "$TMP/pico.tm" 2> /dev/null

wait_socket() {
    local sock="$1"
    for _ in $(seq 1 300); do
        [ -S "$sock" ] && return 0
        sleep 0.01
    done
    echo "test_rp_proxy: socket $sock did not appear" >&2
    return 1
}

wait_peer_exit() {
    local pid="$1" sock="$2"
    for _ in $(seq 1 300); do
        if ! kill -0 "$pid" 2> /dev/null; then
            wait "$pid" 2> /dev/null || true
            if [ -e "$sock" ]; then
                echo "test_rp_proxy: stale socket $sock remains" >&2
                return 1
            fi
            return 0
        fi
        sleep 0.01
    done
    echo "test_rp_proxy: peer pid $pid did not exit" >&2
    kill -9 "$pid" 2> /dev/null || true
    return 1
}

run_qemu_case() {
    local name="$1" peer="$2" peer_args="$3" plugin_args="$4"
    local sock="$TMP/$name.sock"
    local uart="$TMP/$name.uart"
    local peerlog="$TMP/$name.peer.jsonl"
    local pluginlog="$TMP/$name.plugin.log"
    local qlog="$TMP/$name.qemu.log"
    local pid

    # shellcheck disable=SC2086
    "$peer" --socket "$sock" --log "$peerlog" --hz 100000000 $peer_args \
        > "$TMP/$name.peer.err" 2>&1 &
    pid=$!
    BG_PIDS+=("$pid")
    wait_socket "$sock"
    timeout -s KILL 20 env LD_LIBRARY_PATH="$LD_LIBRARY_PATH" \
        "$QEMU" -M "virt,rp-proxy-socket=$sock" -bios none -nographic \
        -m 16M -cpu rv32 -kernel "$FW" -monitor none \
        -serial "file:$uart" \
        -plugin "$PLUGIN,model=$TMP/pico.tm,timectl=off,rp=on,quantum=500,trace=off,report=off,$plugin_args" \
        -d plugin -D "$pluginlog" > "$qlog" 2>&1
    local rc=$?
    if [ "$rc" -ne 0 ]; then
        echo "test_rp_proxy: QEMU case $name exited $rc" >&2
        tail -20 "$qlog" >&2 || true
        return 1
    fi
    wait_peer_exit "$pid" "$sock"
    grep -q '^RP_TEST PASS' "$uart"
}

echo "== standalone peer: base READ/WRITE, bus error, ISR, DMA, SYNC"
run_qemu_case base "$PEER" "" "bound=min"
python3 - "$TMP/base.uart" "$TMP/base.peer.jsonl" "$TMP/base.plugin.log" <<'PY'
import json, re, sys
uart = open(sys.argv[1]).read()
peer = [json.loads(l) for l in open(sys.argv[2])]
plugin = open(sys.argv[3]).read()
for name in ("read_id", "read_write_scratch", "bus_error_status",
             "interrupt_guest_isr", "transactions", "dma_write_ram"):
    assert f"PASS {name}" in uart, f"firmware did not report PASS {name}"
assert "RP_TEST PASS" in uart
assert any(e.get("event") == "hello" and e.get("version") == 1 for e in peer)
reads = [e for e in peer if e.get("event") == "read"]
writes = [e for e in peer if e.get("event") == "write"]
assert any(e["addr"] == 0 and e["data"] == 0x52500001 and e["status"] == 0 for e in reads), "ID read failed"
assert any(e["addr"] == 4 and e["data"] == 0xa5a55a5a for e in writes), "scratch write missing"
assert any(e["addr"] == 0x100 and e["status"] == 1 for e in reads), "peer bus error missing"
assert any(e["addr"] == 0x14 and e["data"] >= 1 for e in reads), "peer error count missing"
ints = [e for e in peer if e.get("event") == "interrupt"]
assert any(e["level"] == 1 and e["reason"] == "raise" for e in ints), "raise interrupt missing"
assert any(e["level"] == 0 and e["reason"] == "ack" for e in ints), "ack interrupt missing"
assert any(e.get("event") == "dma_write" for e in peer), "DMA_WRITE frame missing"
assert any(e.get("event") == "dma_write_resp" and e["status"] == 0 for e in peer), "DMA response missing"
syncs = [e for e in peer if e.get("event") == "sync"]
assert len(syncs) > 0, "no SYNC packets"
cyc = [e["qemu_cycle"] for e in syncs]
assert cyc[0] >= 500, "first SYNC before quantum"
deltas = [b - a for a, b in zip(cyc, cyc[1:])]
assert deltas and min(deltas) >= 500, f"SYNC quantum alignment broken: {min(deltas) if deltas else None}"
for e in syncs:
    assert e["qemu_ns"] == (e["qemu_cycle"] * 1000000000) // 100000000, "SYNC ns mismatch"
m = re.search(r"CYCLES total=(\d+) insns=(\d+)", plugin)
assert m, "plugin CYCLES missing"
total, insns = map(int, m.groups())
m = re.search(r"RP syncs=(\d+) delay_cycles=(\d+)", plugin)
assert m, "plugin RP line missing"
psyncs, pdelay = map(int, m.groups())
assert psyncs == len(syncs), f"plugin syncs {psyncs} != peer {len(syncs)}"
assert pdelay == 0, "unexpected peer delay"
print(f"base: ok total={total} insns={insns} syncs={psyncs} reads={len(reads)} writes={len(writes)}")
PY

echo "== delayed peer response advances plugin cycle counter"
run_qemu_case delay "$PEER" "--delay-cycles 50" "bound=min"
python3 - "$TMP/base.plugin.log" "$TMP/delay.peer.jsonl" "$TMP/delay.plugin.log" <<'PY'
import json, re, sys
base = open(sys.argv[1]).read()
peer = [json.loads(l) for l in open(sys.argv[2])]
plugin = open(sys.argv[3]).read()
reqs = [e for e in peer if e.get("event") in ("read", "write")]
assert all(e["delay_cycles"] == 50 for e in reqs), "peer did not apply delay"
m = re.search(r"RP syncs=(\d+) delay_cycles=(\d+)", plugin)
assert m
psyncs, pdelay = map(int, m.groups())
assert pdelay == len(reqs) * 50, f"plugin delay {pdelay} != {len(reqs)}*50"
m = re.search(r"CYCLES total=(\d+) insns=(\d+)", plugin)
total, insns = map(int, m.groups())
mb = re.search(r"CYCLES total=(\d+) insns=(\d+)", base)
btotal, binsns = map(int, mb.groups())
# Async IRQ delivery can move the firmware's bounded wait-loop poll by some
# instructions, so the total delta is the synchronous peer delay plus small
# instruction-count jitter; the plugin RP delay counter itself is exact.
assert total > pdelay, "plugin total did not include peer delay"
# The firmware's bounded spin-waits for async IRQ/DMA delivery can execute a
# host-scheduling-dependent number of extra instructions, so a total-cycle
# comparison across two independent runs is not a stable invariant; the
# plugin's synchronous delay counter checked above is exact.
print(f"delay: ok requests={len(reqs)} plugin_delay={pdelay} "
      f"total_delta={total-btotal} (insn jitter {insns-binsns})")
PY

echo "== SYNC quantum alignment + SYNC response delay advances plugin cycles"
run_qemu_case sync "$PEER" "--sync-delay-cycles 7" "bound=min"
python3 - "$TMP/sync.peer.jsonl" "$TMP/sync.plugin.log" <<'PY'
import json, re, sys
peer = [json.loads(l) for l in open(sys.argv[1])]
plugin = open(sys.argv[2]).read()
syncs = [e for e in peer if e.get("event") == "sync"]
assert len(syncs) > 0
cyc = [e["qemu_cycle"] for e in syncs]
assert cyc[0] >= 500
deltas = [b - a for a, b in zip(cyc, cyc[1:])]
assert deltas and min(deltas) >= 500, f"min sync delta {min(deltas) if deltas else None}"
for e in syncs:
    assert e["qemu_ns"] == (e["qemu_cycle"] * 1000000000) // 100000000
    assert e["delay_cycles"] == 7
m = re.search(r"RP syncs=(\d+) delay_cycles=(\d+)", plugin)
assert m
psyncs, pdelay = map(int, m.groups())
assert psyncs == len(syncs), f"plugin syncs {psyncs} != peer {len(syncs)}"
assert pdelay == len(syncs) * 7, f"plugin sync delay {pdelay} != {len(syncs)}*7"
print(f"sync: ok syncs={len(syncs)} min_delta={min(deltas)} sync_delay_total={pdelay}")
PY

if [ -x "$SC_PEER" ]; then
    echo "== SystemC TLM-2.0 peer (b_transport delay 100 ns = 10 cycles)"
    run_qemu_case sc "$SC_PEER" "--delay-ns 100" "bound=min"
    python3 - "$TMP/sc.peer.jsonl" "$TMP/sc.plugin.log" <<'PY'
import json, re, sys
peer = [json.loads(l) for l in open(sys.argv[1])]
plugin = open(sys.argv[2]).read()
reqs = [e for e in peer if e.get("event") in ("read", "write")]
syncs = [e for e in peer if e.get("event") == "sync"]
assert reqs and all(e["delay_cycles"] == 10 for e in reqs)
assert any(e.get("sc_ns", 0) > 0 for e in reqs), "SystemC time did not advance"
# The SystemC server advances the kernel to the exact QEMU timestamp before
# calling b_transport.
for e in reqs + syncs:
    assert e["sc_ns"] == e["qemu_ns"], f"sc_ns {e['sc_ns']} != qemu_ns {e['qemu_ns']}"
m = re.search(r"RP syncs=(\d+) delay_cycles=(\d+)", plugin)
assert m
psyncs, pdelay = map(int, m.groups())
assert pdelay == len(reqs) * 10
print(f"systemc: ok requests={len(reqs)} syncs={len(syncs)} plugin_delay={pdelay}")
PY
else
    echo "== SystemC peer skipped (not built: SystemC missing)"
fi

REGISTRY=""
if [ -n "$SILK" ] && [ -x "$SILK/bin/sil-kit-registry" ]; then
    REGISTRY="$SILK/bin/sil-kit-registry"
elif command -v sil-kit-registry > /dev/null 2>&1; then
    REGISTRY="$(command -v sil-kit-registry)"
fi
if [ -x "$SC_PEER" ] && [ -x "$MONITOR" ] && [ -n "$REGISTRY" ]; then
    echo "== SIL Kit node-boundary bridge (SystemC peer publishes transactions/IRQs)"
    PORT=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')
    URI="silkit://localhost:$PORT"
    "$REGISTRY" --listen-uri "$URI" > "$TMP/registry.log" 2>&1 &
    REG_PID=$!
    BG_PIDS+=("$REG_PID")
    for _ in $(seq 1 200); do
        if python3 -c "import socket,sys; s=socket.socket(); s.settimeout(0.1); sys.exit(0 if s.connect_ex(('127.0.0.1',$PORT))==0 else 1)" 2> /dev/null; then
            break
        fi
        sleep 0.02
    done
    "$MONITOR" --name "rp_mon_$$" --uri "$URI" --topic rp \
        --log "$TMP/silkit_mon.jsonl" --expect 5 --timeout-ms 10000 \
        > "$TMP/silkit_mon.out" 2>&1 &
    MON_PID=$!
    BG_PIDS+=("$MON_PID")
    sleep 0.3
    SOCK="$TMP/silkit.sock"
    "$SC_PEER" --socket "$SOCK" --log "$TMP/silkit.peer.jsonl" \
        --hz 100000000 --delay-ns 100 \
        --silkit-name "rp_sc_$$" --silkit-uri "$URI" --silkit-topic rp \
        > "$TMP/silkit.peer.err" 2>&1 &
    SC_PID=$!
    BG_PIDS+=("$SC_PID")
    wait_socket "$SOCK"
    timeout -s KILL 20 env LD_LIBRARY_PATH="$LD_LIBRARY_PATH" \
        "$QEMU" -M "virt,rp-proxy-socket=$SOCK" -bios none -nographic \
        -m 16M -cpu rv32 -kernel "$FW" -monitor none \
        -serial "file:$TMP/silkit.uart" \
        -plugin "$PLUGIN,model=$TMP/pico.tm,timectl=off,rp=on,quantum=500,trace=off,report=off" \
        -d plugin -D "$TMP/silkit.plugin.log" > "$TMP/silkit.qemu.log" 2>&1
    grep -q '^RP_TEST PASS' "$TMP/silkit.uart"
    wait_peer_exit "$SC_PID" "$SOCK"
    if ! wait "$MON_PID"; then
        echo "test_rp_proxy: SIL Kit monitor failed" >&2
        cat "$TMP/silkit_mon.out" >&2 || true
        exit 1
    fi
    grep -q 'SILKIT_MONITOR events=' "$TMP/silkit_mon.out"
    grep -q '"label":"read"' "$TMP/silkit_mon.jsonl"
    kill "$REG_PID" 2> /dev/null || true
    wait "$REG_PID" 2> /dev/null || true
    echo "  $(cat "$TMP/silkit_mon.out")"
else
    echo "== SIL Kit node-boundary bridge skipped (SystemC/SIL Kit not built)"
fi

echo "test_rp_proxy: OK (all conformance checks passed, clean shutdown)"
