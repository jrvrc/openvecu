#!/bin/bash
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
#
# End-to-end test for declarative behavior.toml on openvecu-generic:
#   - svd_stub_peer.py --behavior --bound mid drives SYSCTRL
#     delayed handshake, periodic timer + read-to-clear + PLIC IRQ, and
#     watchdog kick/expiry decisions purely from virtual QEMU cycles.
#   - fw_rp/behavior_probe.elf is an unmodified bare-metal ELF; existing
#     rp_test/rt_demo/svd_probe firmwares are untouched.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

QEMU="${QEMU:-$ROOT/build-qemu/qemu-system-riscv32}"
PLUGIN="${PLUGIN:-$ROOT/plugin/libcyclemodel.so}"
[ -x "$QEMU" ] || { echo "test_behavior_demo: missing $QEMU" >&2; exit 1; }
[ -f "$PLUGIN" ] || bash scripts/build_plugin.sh > /dev/null

TMP="$(mktemp -d "${TMPDIR:-/tmp}/behavior_demo.XXXXXX")"
declare -a BG_PIDS=()
cleanup() {
    for p in "${BG_PIDS[@]:-}"; do
        kill "$p" 2> /dev/null || true
    done
    wait 2> /dev/null || true
    rm -rf "$TMP"
}
trap cleanup EXIT

wait_socket() {
    local sock="$1"
    for _ in $(seq 1 300); do
        [ -S "$sock" ] && return 0
        sleep 0.01
    done
    echo "test_behavior_demo: socket $sock did not appear" >&2
    return 1
}

wait_peer_exit() {
    local pid="$1" sock="$2" rc=0
    for _ in $(seq 1 300); do
        if ! kill -0 "$pid" 2> /dev/null; then
            wait "$pid" || rc=$?
            if [ "$rc" -ne 0 ]; then
                echo "test_behavior_demo: peer exited with $rc" >&2
                return 1
            fi
            if [ -e "$sock" ]; then
                echo "test_behavior_demo: stale socket $sock remains" >&2
                return 1
            fi
            return 0
        fi
        sleep 0.01
    done
    echo "test_behavior_demo: peer pid $pid did not exit" >&2
    kill -9 "$pid" 2> /dev/null || true
    return 1
}

make -C fw_rp behavior_probe.elf > /dev/null
python3 scripts/tmc.py models/picorv32.toml -o "$TMP/pico.tm" 2> /dev/null
OUT="$TMP/out"
python3 scripts/svd2vecu.py --svd tests/fixtures/openvecu_demo.svd \
    --board tests/fixtures/openvecu_demo_board.toml --out-dir "$OUT" \
    > /dev/null 2>&1

SOCK="$TMP/behavior.sock"
UART="$TMP/behavior.uart"
PEERLOG="$TMP/behavior.jsonl"
PLUGINLOG="$TMP/plugin.log"
python3 scripts/svd_stub_peer.py --socket "$SOCK" --regs "$OUT/regs.json" \
    --behavior tests/fixtures/openvecu_demo_behavior.toml --bound mid \
    --log "$PEERLOG" --hz 100000000 > "$TMP/peer.err" 2>&1 &
PID=$!
BG_PIDS+=("$PID")
wait_socket "$SOCK"

if timeout -s KILL 30 env LD_LIBRARY_PATH="$HOME/local/lib:${LD_LIBRARY_PATH:-}" \
    "$QEMU" \
    -M "openvecu-generic,chip=$OUT/chip.cfg,rp-proxy-socket=$SOCK" \
    -bios none -nographic -kernel "$ROOT/fw_rp/behavior_probe.elf" \
    -monitor none -serial "file:$UART" \
    -plugin "$PLUGIN,model=$TMP/pico.tm,timectl=off,rp=on,quantum=500,trace=off,report=off,bound=min" \
    -d plugin -D "$PLUGINLOG" > "$TMP/qemu.out" 2>&1; then
    rc=0
else
    rc=$?
fi
if [ "$rc" -ne 0 ]; then
    echo "test_behavior_demo: QEMU run exited $rc" >&2
    cat "$TMP/qemu.out" >&2 || true
    cat "$TMP/peer.err" >&2 || true
    cat "$UART" >&2 || true
    exit 1
fi
wait_peer_exit "$PID" "$SOCK"
grep -q '^BEHAVIOR_PROBE PASS' "$UART"
! grep -q '^BEHAVIOR_PROBE FAIL' "$UART"
for name in delayed_lock_set delayed_lock_clear timer_irq_guest_isr \
            timer_count_advanced watchdog_kick_keeps_alive watchdog_expired; do
    grep -q "PASS $name" "$UART"
done

python3 - "$PEERLOG" "$UART" "$PLUGINLOG" <<'PY'
import json
import re
import sys

events = [json.loads(line) for line in
          open(sys.argv[1], encoding="utf-8") if line.strip()]
uart = open(sys.argv[2], encoding="utf-8").read()
plugin = open(sys.argv[3], encoding="utf-8").read()
assert "BEHAVIOR_PROBE PASS" in uart
names = {e.get("event") for e in events}
for needed in ("hello", "read", "write", "sync", "rule_fired",
               "action_scheduled", "action_applied", "timer_expire",
               "irq_edge", "interrupt", "watchdog_expire",
               "behavior_event", "close"):
    assert needed in names, f"missing log event {needed}: {sorted(names)}"

def writes(reg, data=None):
    return [e for e in events if e.get("event") == "write" and
            e.get("peripheral") == "SYSCTRL" and
            e.get("register") == reg and
            (data is None or e.get("data") == data)]

# 1. Delayed handshake: bound=mid chooses 5 cycles for {min=4,max=6}.
trigger = writes("COMMAND", 1)
reset = writes("COMMAND", 2)
assert trigger and reset, "COMMAND trigger/reset writes missing"
for w in (trigger[0], reset[0]):
    cyc = w["qemu_cycle"]
    fired = [e for e in events if e.get("event") == "rule_fired" and
             e.get("register") == "COMMAND" and
             e.get("cycle") == cyc]
    assert fired and all(e["delay_cycles"] == 5 for e in fired), fired
    sched = [e for e in events if e.get("event") == "action_scheduled" and
             e.get("cycle") == cyc and e.get("delay_cycles") == 5 and
             e.get("fire_cycle") == cyc + 5]
    assert sched, f"missing delayed schedule at {cyc}+5"
    target = "STATUS.LOCKED"
    applied = [e for e in events if e.get("event") == "action_applied" and
               e.get("target") == target and e.get("cycle") == cyc + 5]
    assert applied, f"delayed action target {target} not applied at {cyc}+5"

# 2. Timer: enable write at C, first expiry exactly C+period(256), IRQ line
#    rises/falls at the exact timer/read-to-clear cycles.
enables = writes("TIMER_CTRL", 1)
assert enables, "TIMER_CTRL enable write missing"
enable_cycle = enables[0]["qemu_cycle"]
period = [e for e in events if e.get("event") == "write" and
          e.get("peripheral") == "SYSCTRL" and
          e.get("register") == "TIMER_PERIOD"]
assert period and period[0]["data"] == 256, period
expires = [e for e in events if e.get("event") == "timer_expire" and
           e.get("timer") == "TIMER" and
           e.get("cycle", -1) >= enable_cycle]
assert expires and expires[0]["cycle"] == enable_cycle + 256, \
    (enable_cycle, expires[:2])
exp_cycle = expires[0]["cycle"]
reads = [e for e in events if e.get("event") == "read" and
         e.get("peripheral") == "SYSCTRL" and
         e.get("register") == "TIMER_STATUS" and
         e.get("data", 0) & 1 and e.get("qemu_cycle", 0) >= exp_cycle]
assert reads, "timer status read-to-clear read missing"
clear_cycle = reads[0]["qemu_cycle"]
edges = [(e["line"], e["level"], e["cycle"]) for e in events
         if e.get("event") == "irq_edge"]
assert (12, 1, exp_cycle) in edges, edges
assert (12, 0, clear_cycle) in edges, edges
ints = [(e["irq"], e["level"], e["cycle"]) for e in events
        if e.get("event") == "interrupt"]
assert (12, 1, exp_cycle) in ints and (12, 0, clear_cycle) in ints, ints
for e in events:
    if e.get("event") == "interrupt":
        assert e["ns"] == (e["cycle"] * 1000000000) // 100000000

# 3. Watchdog: last kick at K, expiry exactly K + timeout(20000).
kicks = writes("WDOG_KICK", 1)
assert len(kicks) >= 3, kicks
last_kick = max(e["qemu_cycle"] for e in kicks)
wd = [e for e in events if e.get("event") == "watchdog_expire"]
assert len(wd) == 1 and wd[0]["cycle"] == last_kick + 20000, \
    (last_kick, wd)
bev = [e for e in events if e.get("event") == "behavior_event" and
       e.get("name") == "watchdog_reset"]
assert len(bev) == 1 and bev[0]["cycle"] == last_kick + 20000, bev
status_reads = [e for e in events if e.get("event") == "read" and
                e.get("peripheral") == "SYSCTRL" and
                e.get("register") == "WDOG_STATUS"]
assert any(e.get("data", 0) & 1 for e in status_reads), \
    "firmware did not observe WDOG_STATUS.EXPIRED"

m = re.search(r"CYCLES total=(\d+) insns=(\d+)", plugin)
assert m, "plugin CYCLES line missing"
print(f"behavior demo: ok events={len(events)} "
      f"handshake={trigger[0]['qemu_cycle']}->+5 "
      f"timer={enable_cycle}->{exp_cycle}->clear@{clear_cycle} "
      f"watchdog_kick={last_kick}->expire@{wd[0]['cycle']} "
      f"cycles={m.group(1)} insns={m.group(2)}")
PY

echo "test_behavior_demo: OK (behavior.toml driven handshake, timer IRQ, watchdog over rp_proxy)"
