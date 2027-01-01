#!/bin/bash
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
#
# Level 4 killer demo: the SAME unmodified bare-metal ELF and the SAME external
# peer peripheral are run against:
#   A. models/flat.toml (1-cycle baseline)                         -> PASS
#   B. models/picorv32.toml + fetch/data wait states + peer delay  -> FAIL
#      (real deadline overrun with exact cycle timestamp)
# A separate speed probe confirms timectl=off + rp_proxy runs faster than
# 1x wall-clock real time.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

QEMU="${QEMU:-$ROOT/build-qemu/qemu-system-riscv32}"
PLUGIN="${PLUGIN:-$ROOT/plugin/libcyclemodel.so}"
TMC="$ROOT/scripts/tmc.py"
FW="$ROOT/fw_rp/rt_demo.elf"
RUN_DIR="${RUN_DIR:-$ROOT/silkit/run/level4}"
mkdir -p "$RUN_DIR"

SYS="${SYSTEMC_HOME:-}"
if [ -z "$SYS" ] && [ -d "$HOME/local/systemc" ]; then SYS="$HOME/local/systemc"; fi
SILK="${SILKIT_ROOT:-}"
if [ -z "$SILK" ] && [ -d "$HOME/local/silkit" ]; then SILK="$HOME/local/silkit"; fi
export LD_LIBRARY_PATH="$HOME/local/lib:${SYS:+$SYS/lib:}${SILK:+$SILK/lib:}${LD_LIBRARY_PATH:-}"

[ -x "$QEMU" ] || { echo "demo_level4: missing $QEMU"; exit 1; }
[ -f "$PLUGIN" ] || bash "$ROOT/scripts/build_plugin.sh" > /dev/null
bash "$ROOT/scripts/build_cosim.sh" > /dev/null
make -C "$ROOT/fw_rp" rt_demo.elf > /dev/null
make -C "$ROOT/fw" bench_loop.elf > /dev/null
python3 "$TMC" "$ROOT/models/flat.toml" -o "$RUN_DIR/flat.tm" 2> /dev/null
python3 "$TMC" "$ROOT/models/picorv32.toml" -o "$RUN_DIR/picorv32.tm" 2> /dev/null

PEER_DIR="${COSIM_BUILD:-$ROOT/cosim/build}"
if [ -x "$PEER_DIR/sc_rp_peer" ]; then
    PEER_BIN="$PEER_DIR/sc_rp_peer"
    PEER_ARGS=(--hz 100000000 --delay-ns 200 --watchdog-cycles 30000)
    PEER_KIND="SystemC TLM-2.0 mock peer (b_transport 200 ns = 20 cycles @ 100 MHz)"
else
    PEER_BIN="$PEER_DIR/rp_peer"
    PEER_ARGS=(--hz 100000000 --delay-cycles 20 --watchdog-cycles 30000)
    PEER_KIND="standalone C Remote-Port peer (20 cycles delay)"
fi

declare -a BG_PIDS=()
cleanup() {
    for p in "${BG_PIDS[@]:-}"; do
        kill "$p" 2> /dev/null || true
    done
    wait 2> /dev/null || true
    rm -f "$RUN_DIR"/*.sock
}
trap cleanup EXIT

wait_socket() {
    local sock="$1"
    for _ in $(seq 1 300); do
        [ -S "$sock" ] && return 0
        sleep 0.01
    done
    echo "demo_level4: socket $sock did not appear" >&2
    return 1
}

run_case() {
    local name="$1" model="$2" extra="$3"
    local sock="$RUN_DIR/$name.sock"
    local uart="$RUN_DIR/$name.uart"
    local peerlog="$RUN_DIR/$name.peer.jsonl"
    local pluginlog="$RUN_DIR/$name.plugin.log"
    local qlog="$RUN_DIR/$name.qemu.log"
    local pid start_ns end_ns rc wall_ms

    rm -f "$sock" "$uart" "$peerlog" "$pluginlog" "$qlog"
    "$PEER_BIN" --socket "$sock" --log "$peerlog" "${PEER_ARGS[@]}" \
        > "$RUN_DIR/$name.peer.err" 2>&1 &
    pid=$!
    BG_PIDS+=("$pid")
    wait_socket "$sock"
    start_ns=$(date +%s%N)
    if timeout -s KILL 20 env LD_LIBRARY_PATH="$HOME/local/lib" \
        "$QEMU" -M "virt,rp-proxy-socket=$sock" -bios none -nographic \
        -m 16M -cpu rv32 -kernel "$FW" -monitor none \
        -serial "file:$uart" \
        -plugin "$PLUGIN,model=$model,timectl=off,rp=on,quantum=1000,trace=off,report=off$extra" \
        -d plugin -D "$pluginlog" > "$qlog" 2>&1; then
        rc=0
    else
        rc=$?
    fi
    end_ns=$(date +%s%N)
    wall_ms=$(( (end_ns - start_ns) / 1000000 ))
    for _ in $(seq 1 300); do
        kill -0 "$pid" 2> /dev/null || break
        sleep 0.01
    done
    if kill -0 "$pid" 2> /dev/null; then
        echo "demo_level4: peer did not exit for $name" >&2
        kill -9 "$pid" 2> /dev/null || true
        return 1
    fi
    wait "$pid" 2> /dev/null || true
    [ ! -e "$sock" ] || { echo "demo_level4: stale socket $sock" >&2; return 1; }
    echo "$rc $wall_ms"
}

echo "=== Level 4 closed-loop demo (timectl=off + rp_proxy + external peer)"
echo "ELF: $FW  sha256=$(sha256sum "$FW" | awk '{print $1}')"
echo "Peer: $PEER_KIND"
echo "Peer args: ${PEER_ARGS[*]}"
echo "Models: models/flat.toml (baseline) vs models/picorv32.toml + wait=2:2 (fetch/data)"
echo

read -r RC_A WALL_A < <(run_case flat "$RUN_DIR/flat.tm" "")
echo "--- Run A: flat 1-cycle baseline"
echo "exit=$RC_A wall=${WALL_A}ms"
cat "$RUN_DIR/flat.uart"
echo "plugin: $(grep -E '^(CYCLES|RP)' "$RUN_DIR/flat.plugin.log" | tr '\n' ' ')"
python3 - "$RUN_DIR/flat.uart" "$RUN_DIR/flat.peer.jsonl" "$RUN_DIR/flat.plugin.log" <<'PY'
import json, re, sys
uart = open(sys.argv[1]).read()
peer = [json.loads(l) for l in open(sys.argv[2])]
plugin = open(sys.argv[3]).read()
assert "RT_DEMO PASS" in uart and "FAIL" not in uart, "flat baseline did not pass"
assert not any(e.get("event") == "watchdog_expire" for e in peer)
kicks = [e for e in peer if e.get("event") == "watchdog_kick"]
timers = [e for e in peer if e.get("event") == "interrupt" and e.get("reason") == "timer"]
assert len(kicks) > 0 and len(timers) > 0, "periodic timer/watchdog activity missing"
m = re.search(r"CYCLES total=(\d+) insns=(\d+) time_ns=(\d+)", plugin)
print(f"flat-ok: passes inside budget, timer_irqs={len(timers)} watchdog_kicks={len(kicks)} "
      f"cycles={m.group(1)} sim_ms={int(m.group(3))/1e6:.3f}")
PY
echo

read -r RC_B WALL_B < <(run_case timed "$RUN_DIR/picorv32.tm" ",wait=0x80000000:0x100000:2:2")
echo "--- Run B: PicoRV32 datasheet model + fetch/data wait states + peer b_transport delay"
if [ "$RC_B" -eq 0 ]; then
    echo "exit=$RC_B wall=${WALL_B}ms"
else
    echo "exit=$RC_B (guest reported failure) wall=${WALL_B}ms"
fi
cat "$RUN_DIR/timed.uart"
echo "plugin: $(grep -E '^(CYCLES|RP)' "$RUN_DIR/timed.plugin.log" | tr '\n' ' ')"
python3 - "$RUN_DIR/timed.uart" "$RUN_DIR/timed.peer.jsonl" "$RUN_DIR/timed.plugin.log" <<'PY'
import json, re, sys
uart = open(sys.argv[1]).read()
peer = [json.loads(l) for l in open(sys.argv[2])]
plugin = open(sys.argv[3]).read()
m = re.search(r"RT_DEMO FAIL (\w+) cycle=0x([0-9a-fA-F]+)", uart)
assert m, "timed run did not catch a real failure"
kind, cyc = m.group(1), int(m.group(2), 16)
assert kind in ("deadline_overrun", "watchdog_expired")
timers = [e for e in peer if e.get("event") == "interrupt" and e.get("reason") == "timer"]
assert len(timers) > 0, "timer interrupt activity missing"
# The failure timestamp is an exact peer cycle (nanoseconds = cycle * 10 at 100 MHz).
ns = cyc * 10
print(f"timed-fail: {kind} at exact cycle=0x{cyc:x} ({cyc}) = {ns} ns")
for e in timers[:4]:
    print(f"  timer IRQ at cycle={e['cycle']} ({e['qemu_cycle']}) ns={e['ns']} level={e['level']}")
m2 = re.search(r"CYCLES total=(\d+) insns=(\d+) time_ns=(\d+)", plugin)
print(f"  plugin cycles={m2.group(1)} insns={m2.group(2)} sim_ms={int(m2.group(3))/1e6:.3f}")
PY
echo

echo "--- Speed probe: timectl=off + rp_proxy on the same timed model/peer (fw/bench_loop.elf)"
SPEED_SOCK="$RUN_DIR/speed.sock"
rm -f "$SPEED_SOCK"
"$PEER_BIN" --socket "$SPEED_SOCK" --log "$RUN_DIR/speed.peer.jsonl" "${PEER_ARGS[@]}" \
    > "$RUN_DIR/speed.peer.err" 2>&1 &
SPID=$!
BG_PIDS+=("$SPID")
wait_socket "$SPEED_SOCK"
S0=$(date +%s%N)
timeout -s KILL 60 env LD_LIBRARY_PATH="$HOME/local/lib" \
    "$QEMU" -M "virt,rp-proxy-socket=$SPEED_SOCK" -bios none -nographic \
    -m 16M -cpu rv32 -kernel "$ROOT/fw/bench_loop.elf" -monitor none -serial none \
    -plugin "$PLUGIN,model=$RUN_DIR/picorv32.tm,timectl=off,rp=on,quantum=100000,wait=0x80000000:0x100000:2:2,trace=off,report=off" \
    -d plugin -D "$RUN_DIR/speed.plugin.log" > "$RUN_DIR/speed.qemu.log" 2>&1
S1=$(date +%s%N)
for _ in $(seq 1 300); do kill -0 "$SPID" 2> /dev/null || break; sleep 0.01; done
wait "$SPID" 2> /dev/null || true
[ ! -e "$SPEED_SOCK" ] || { echo "demo_level4: stale speed socket" >&2; exit 1; }
python3 - "$RUN_DIR/speed.plugin.log" "$(( (S1 - S0) / 1000000 ))" <<'PY'
import re, sys
plugin = open(sys.argv[1]).read()
wall_ms = int(sys.argv[2])
m = re.search(r"CYCLES total=(\d+) insns=(\d+) time_ns=(\d+)", plugin)
assert m, "speed probe produced no plugin totals"
cycles, insns, ns = map(int, m.groups())
sim_s = ns / 1e9
wall_s = wall_ms / 1000.0
speedup = sim_s / wall_s if wall_s > 0 else 0
assert wall_s < sim_s, f"timectl=off+rp_proxy not faster than 1x real time: wall={wall_s:.3f}s sim={sim_s:.3f}s"
print(f"speed: simulated={sim_s:.3f}s wall={wall_s:.3f}s simulated/wall={speedup:.2f}x "
      f"cycles={cycles} insns={insns} "
      f"(timectl=off avoids the non-icount busy wait)")
PY

echo
echo "demo_level4: OK (flat passed; timed run caught deadline overrun with exact timestamp; clean shutdown)"
