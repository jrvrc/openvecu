#!/bin/bash
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
#
# End-to-end test for the config-driven openvecu-generic machine:
#  1. svd2vecu.py generates chip.cfg/regs.json from the synthetic SVD fixture;
#     an unmodified svd_probe.elf checks RO/RW/WO/W1C/write-once registers on
#     the SYSCTRL block through svd_stub_peer, plus TLB/unimplemented STUBREG.
#  2. The same generated memory map boots unmodified fw_rp/rp_test.elf against
#     the standalone rp_peer (real ID/scratch, bus error, PLIC ISR, DMA).
#  3. A malformed chip.cfg is rejected with a clean error.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

QEMU="${QEMU:-$ROOT/build-qemu/qemu-system-riscv32}"
[ -x "$QEMU" ] || { echo "test_generic_machine: missing $QEMU" >&2; exit 1; }

TMP="$(mktemp -d "${TMPDIR:-/tmp}/generic_machine_test.XXXXXX")"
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
    echo "test_generic_machine: socket $sock did not appear" >&2
    return 1
}

wait_peer_exit() {
    local pid="$1" sock="$2" rc=0
    for _ in $(seq 1 300); do
        if ! kill -0 "$pid" 2> /dev/null; then
            wait "$pid" || rc=$?
            if [ "$rc" -ne 0 ]; then
                echo "test_generic_machine: peer exited with $rc" >&2
                return 1
            fi
            if [ -e "$sock" ]; then
                echo "test_generic_machine: stale socket $sock remains" >&2
                return 1
            fi
            return 0
        fi
        sleep 0.01
    done
    echo "test_generic_machine: peer pid $pid did not exit" >&2
    kill -9 "$pid" 2> /dev/null || true
    return 1
}

make -C fw_rp svd_probe.elf > /dev/null
bash scripts/build_cosim.sh > /dev/null
OUT="$TMP/out"
python3 scripts/svd2vecu.py --svd tests/fixtures/openvecu_demo.svd \
    --board tests/fixtures/openvecu_demo_board.toml --out-dir "$OUT"

echo "== generic machine: svd_stub_peer + svd_probe.elf (RO/RW/WO/W1C)"
SOCK="$TMP/stub.sock"
UART="$TMP/svd_probe.uart"
PEERLOG="$TMP/stub.jsonl"
QLOG="$TMP/svd_probe.qemu.log"
python3 scripts/svd_stub_peer.py --socket "$SOCK" --regs "$OUT/regs.json" \
    --log "$PEERLOG" --hz 100000000 > "$TMP/stub.err" 2>&1 &
PID=$!
BG_PIDS+=("$PID")
wait_socket "$SOCK"
if timeout -s KILL 20 "$QEMU" \
    -M "openvecu-generic,chip=$OUT/chip.cfg,rp-proxy-socket=$SOCK" \
    -bios none -nographic -kernel "$ROOT/fw_rp/svd_probe.elf" \
    -monitor none -serial "file:$UART" -d unimp,guest_errors \
    -D "$QLOG" > "$TMP/svd_probe.qemu" 2>&1; then
    rc=0
else
    rc=$?
fi
if [ "$rc" -ne 0 ]; then
    echo "test_generic_machine: stub-peer QEMU run exited $rc" >&2
    cat "$TMP/svd_probe.qemu" >&2 || true
    cat "$TMP/stub.err" >&2 || true
    exit 1
fi
wait_peer_exit "$PID" "$SOCK"
grep -q '^SVD_PROBE PASS' "$UART"
! grep -q '^SVD_PROBE FAIL' "$UART"
grep -q '^STUBREG: unimplemented device read' "$QLOG"
python3 - "$PEERLOG" "$UART" <<'PY'
import json
import sys

events = [json.loads(line) for line in
          open(sys.argv[1], encoding="utf-8") if line.strip()]
uart = open(sys.argv[2], encoding="utf-8").read()
assert "SVD_PROBE PASS" in uart
names = {e.get("event") for e in events}
assert {"hello", "accept", "read", "write", "close"} <= names, names

def accesses(kind, periph, reg):
    return [e for e in events if e.get("event") == kind and
            e.get("peripheral") == periph and e.get("register") == reg]

rp_id = accesses("read", "RP", "ID")
assert any(e["data"] == 0x52500001 and e["status"] == 0 for e in rp_id)

ctrl_w = accesses("write", "SYSCTRL", "CTRL")
assert any(set(e["changed_fields"]) == {"MODE", "IRQ_EN"} for e in ctrl_w), ctrl_w
assert any(e["data"] == 0xffffffff and e["value"] == 0xf for e in ctrl_w)

status_w = accesses("write", "SYSCTRL", "STATUS")
assert any(e.get("ignored_ro") is True and e["changed_fields"] == [] and
           e["value"] == 5 for e in status_w), status_w

irq_w = accesses("write", "SYSCTRL", "IRQ_STATUS")
assert any(e["data"] == 1 and e["changed_fields"] == ["OVERFLOW"] and
           e["value"] == 2 for e in irq_w), irq_w
assert any(e["data"] == 2 and e["changed_fields"] == ["TIMEOUT"] and
           e["value"] == 0 for e in irq_w), irq_w
assert any(e["data"] == 0 and e["changed_fields"] == [] for e in irq_w), irq_w

cmd_w = accesses("write", "SYSCTRL", "COMMAND")
assert any(e["written_fields"] == ["TRIGGER"] for e in cmd_w), cmd_w
cmd_r = accesses("read", "SYSCTRL", "COMMAND")
assert any(e["data"] == 0 and e.get("write_only") is True for e in cmd_r), cmd_r

lock_w = accesses("write", "SYSCTRL", "LOCK_KEY")
assert any(e.get("ignored") == "write-once" and e["changed_fields"] == [] and
           e["value"] == 0x12345678 for e in lock_w), lock_w

ver_w = accesses("write", "SYSCTRL", "VERSION")
assert any(e.get("ignored_ro") is True and e["value"] == 0x00010203
           for e in ver_w), ver_w
print(f"stub-peer: ok events={len(events)} symbolic SYSCTRL RO/RW/WO/W1C/"
      "write-once verified")
PY

echo "== generic machine: rp_peer + fw_rp/rp_test.elf"
SOCK2="$TMP/rp.sock"
UART2="$TMP/rp_test.uart"
PEERLOG2="$TMP/rp.jsonl"
./cosim/build/rp_peer --socket "$SOCK2" --log "$PEERLOG2" \
    --hz 100000000 > "$TMP/rp.err" 2>&1 &
PID2=$!
BG_PIDS+=("$PID2")
wait_socket "$SOCK2"
if timeout -s KILL 20 "$QEMU" \
    -M "openvecu-generic,chip=$OUT/chip.cfg,rp-proxy-socket=$SOCK2" \
    -bios none -nographic -kernel "$ROOT/fw_rp/rp_test.elf" \
    -monitor none -serial "file:$UART2" > "$TMP/rp_test.qemu" 2>&1; then
    rc=0
else
    rc=$?
fi
if [ "$rc" -ne 0 ]; then
    echo "test_generic_machine: rp_peer QEMU run exited $rc" >&2
    cat "$TMP/rp_test.qemu" >&2 || true
    cat "$TMP/rp.err" >&2 || true
    exit 1
fi
wait_peer_exit "$PID2" "$SOCK2"
grep -q '^RP_TEST PASS' "$UART2"
for name in read_id read_write_scratch bus_error_status \
            interrupt_guest_isr transactions dma_write_ram; do
    grep -q "PASS $name" "$UART2"
done
python3 - "$PEERLOG2" "$UART2" <<'PY'
import json
import sys
events = [json.loads(line) for line in
          open(sys.argv[1], encoding="utf-8") if line.strip()]
names = {e.get("event") for e in events}
assert {"hello", "accept", "read", "write", "interrupt", "dma_write"} <= names
assert any(e.get("event") == "read" and e["addr"] == 0 and
           e["data"] == 0x52500001 for e in events)
assert any(e.get("event") == "read" and e["addr"] == 0x100 and
           e["status"] == 1 for e in events)
assert "RP_TEST PASS" in open(sys.argv[2], encoding="utf-8").read()
print(f"rp_peer: ok events={len(events)} RP_TEST PASS")
PY

echo "== generic machine: malformed chip.cfg rejected cleanly"
cp "$OUT/chip.cfg" "$TMP/bad.cfg"
echo "bogus.key=1" >> "$TMP/bad.cfg"
if timeout -s KILL 5 "$QEMU" -M "openvecu-generic,chip=$TMP/bad.cfg" \
    -bios none -nographic -kernel "$ROOT/fw_rp/rp_test.elf" \
    -monitor none -serial none > "$TMP/bad.out" 2>&1; then
    echo "test_generic_machine: malformed chip.cfg was accepted" >&2
    exit 1
fi
grep -q "chip.cfg" "$TMP/bad.out"
grep -q "unknown key 'bogus.key'" "$TMP/bad.out"

echo "test_generic_machine: OK (svd_stub_peer RO/RW/WO/W1C + rp_peer RP_TEST, clean shutdown)"
