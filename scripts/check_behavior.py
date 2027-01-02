#!/usr/bin/env python3
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
"""Fast checks for behavior_engine.py, the synthetic behavior fixture and
svd_stub_peer.py --behavior. Runs without QEMU or Verilator.
"""
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT_DIR = os.path.join(ROOT, "scripts")
SVD2VECU = os.path.join(SCRIPT_DIR, "svd2vecu.py")
STUB_PEER = os.path.join(SCRIPT_DIR, "svd_stub_peer.py")
CHECK_SOURCES = os.path.join(SCRIPT_DIR, "check_sources.py")
REDACT_SOURCES = os.path.join(SCRIPT_DIR, "redact_sources.py")
SVD = os.path.join(ROOT, "tests", "fixtures", "openvecu_demo.svd")
BOARD = os.path.join(ROOT, "tests", "fixtures", "openvecu_demo_board.toml")
BEHAVIOR = os.path.join(ROOT, "tests", "fixtures",
                        "openvecu_demo_behavior.toml")

RP_MAGIC = 0x31585052
RP_MSG_HELLO = 1
RP_MSG_HELLO_ACK = 2
RP_MSG_READ = 3
RP_MSG_READ_RESP = 4
RP_MSG_WRITE = 5
RP_MSG_WRITE_RESP = 6
RP_MSG_INTERRUPT = 7
RP_MSG_SYNC = 8
RP_MSG_SYNC_RESP = 9

sys.path.insert(0, SCRIPT_DIR)
import behavior_engine  # noqa: E402
import svd_stub_peer  # noqa: E402


def check(cond, msg):
    if not cond:
        sys.exit(f"check_behavior: FAIL: {msg}")


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def load_regs(out_dir):
    with open(os.path.join(out_dir, "regs.json"), encoding="utf-8") as f:
        return json.load(f)


def make_model(regs):
    return svd_stub_peer.RegisterModel(regs)


def offsets(model, periph="SYSCTRL"):
    out = {}
    for name, reg in model.all_by_periph[periph].items():
        if reg.offset_in_window is not None:
            out[name] = reg.offset_in_window
    return out


def fresh_engine(regs, behavior, bound="mid"):
    model = make_model(regs)
    eng = behavior_engine.BehaviorEngine(model, behavior, bound=bound)
    return eng, offsets(model)


def check_fixture_engine(regs, tmp):
    # Delayed handshake with all three bounds.
    for bound, delay in (("min", 4), ("mid", 5), ("max", 6)):
        eng, off = fresh_engine(regs, BEHAVIOR, bound=bound)
        status, ev = eng.write(off["COMMAND"], 1, 4, 100)
        check(status == 0 and "command_trigger_delayed_lock" in
              ev.get("behavior_rules", []), "trigger rule did not fire")
        d, s, ev = eng.read(off["STATUS"], 4, 100 + delay - 1)
        check(s == 0 and d == 0x5, f"LOCKED set too early (bound {bound})")
        d, s, ev = eng.read(off["STATUS"], 4, 100 + delay)
        check(s == 0 and d == 0x7,
              f"LOCKED not set at delay {delay} (bound {bound}): {d:#x}")
        logs = eng.drain_log_events()
        check(any(e.get("event") == "action_scheduled" and
                  e.get("fire_cycle") == 100 + delay for e in logs),
              "action_scheduled cycle mismatch")
        check(any(e.get("event") == "action_applied" and
                  e.get("cycle") == 100 + delay for e in logs),
              "action_applied cycle mismatch")
        status, ev = eng.write(off["COMMAND"], 2, 4, 200)
        check("command_reset_delayed_unlock" in
              ev.get("behavior_rules", []), "reset rule did not fire")
        d, _, _ = eng.read(off["STATUS"], 4, 200 + delay - 1)
        check(d == 0x7, "LOCKED cleared too early")
        d, _, _ = eng.read(off["STATUS"], 4, 200 + delay)
        check(d == 0x5, "LOCKED not cleared at delay")

    # Periodic timer, read-to-clear status and IRQ mask/pending logic.
    eng, off = fresh_engine(regs, BEHAVIOR, bound="mid")
    check(eng.irq_level(12) == 0, "IRQ asserted at reset")
    eng.write(off["CTRL"], 0x9, 4, 100)          # ENABLE | IRQ_EN
    eng.write(off["TIMER_CTRL"], 1, 4, 102)      # start timer
    check(eng.next_event_cycle() == 110, "first timer expiry cycle wrong")
    d, s, _ = eng.read(off["TIMER_COUNT"], 4, 105)
    check(s == 0 and d == 3, f"TIMER_COUNT at cycle 105 wrong: {d}")
    eng.drain_irq_edges()
    eng.step_to(109)
    check(eng.irq_level(12) == 0 and eng.drain_irq_edges() == [],
          "IRQ rose before timer expiry")
    eng.step_to(110)
    check(eng.irq_level(12) == 1, "IRQ did not rise at timer expiry")
    edges = eng.drain_irq_edges()
    check(edges == [{"line": 12, "level": 1, "cycle": 110,
                     "reason": "behavior_irq"}], f"bad rising edge {edges}")
    logs = eng.drain_log_events()
    check(any(e.get("event") == "timer_expire" and e.get("cycle") == 110
              for e in logs), "timer_expire log missing")
    d, s, ev = eng.read(off["TIMER_STATUS"], 4, 111)
    check(d == 1 and "timer_status_read_to_clear" in
          ev.get("behavior_rules", []), "TIMER_STATUS read did not return 1")
    check(eng.irq_level(12) == 0, "IRQ did not deassert after read-to-clear")
    edges = eng.drain_irq_edges()
    check(edges == [{"line": 12, "level": 0, "cycle": 111,
                     "reason": "behavior_irq"}], f"bad falling edge {edges}")
    d, _, _ = eng.read(off["TIMER_STATUS"], 4, 112)
    check(d == 0, "TIMER_STATUS PENDING was not cleared by read")
    # Next periodic expiry at 118 re-latches PENDING and raises IRQ.
    eng.step_to(118)
    check(eng.irq_level(12) == 1, "periodic timer did not re-assert IRQ")
    d, _, _ = eng.read(off["TIMER_STATUS"], 4, 119)
    check(d == 1 and eng.irq_level(12) == 0, "second read-to-clear failed")
    # Masking CTRL.IRQ_EN prevents the IRQ line from asserting.
    eng.write(off["CTRL"], 0x1, 4, 120)
    eng.step_to(134)  # expiry at 134/142 etc.
    check(eng.irq_level(12) == 0, "IRQ asserted while CTRL.IRQ_EN=0")
    eng.write(off["TIMER_CTRL"], 0, 4, 140)

    # Watchdog: kick reloads the countdown, missing kick fires watchdog_reset.
    eng, off = fresh_engine(regs, BEHAVIOR, bound="mid")
    eng.write(off["WDOG_TIMEOUT"], 15, 4, 100)
    eng.write(off["WDOG_CTRL"], 1, 4, 101)       # arm -> expiry 116
    eng.write(off["WDOG_KICK"], 1, 4, 110)       # reload -> expiry 125
    eng.step_to(115)
    eng.write(off["WDOG_KICK"], 0, 4, 115)       # no kick (bit 0 = 0)
    check(not any(e.get("event") == "watchdog_expire"
                  for e in eng.log_events), "watchdog expired early")
    eng.write(off["WDOG_KICK"], 1, 4, 120)       # reload -> expiry 135
    eng.drain_log_events()
    eng.step_to(134)
    check(not any(e.get("event") == "watchdog_expire"
                  for e in eng.drain_log_events()),
          "watchdog expired before reloaded timeout")
    eng.step_to(135)
    logs = eng.drain_log_events()
    check(any(e.get("event") == "watchdog_expire" and
              e.get("cycle") == 135 for e in logs),
          "watchdog expiry cycle wrong")
    check(any(e.get("event") == "behavior_event" and
              e.get("name") == "watchdog_reset" and
              e.get("cycle") == 135 for e in logs),
          "watchdog_reset event missing")
    d, _, _ = eng.read(off["WDOG_STATUS"], 4, 136)
    check(d == 1, "WDOG_STATUS.EXPIRED not set on expiry")

    # Missing kick from a fresh enable expires at enable_cycle + timeout.
    eng, off = fresh_engine(regs, BEHAVIOR, bound="mid")
    eng.write(off["WDOG_TIMEOUT"], 10, 4, 200)
    eng.write(off["WDOG_CTRL"], 1, 4, 201)
    check(eng.next_event_cycle() == 211, "watchdog next_event wrong")
    eng.step_to(211)
    logs = eng.drain_log_events()
    check(any(e.get("event") == "watchdog_expire" and
              e.get("cycle") == 211 for e in logs),
          "watchdog missing-kick expiry wrong")

    # Delay conflict provenance and action ops / on_read helpers.
    custom = os.path.join(tmp, "custom_behavior.toml")
    with open(custom, "w", encoding="utf-8") as f:
        f.write('''version = 1
license = "Apache-2.0"
source = "check_behavior synthetic test"

[peripheral.SYSCTRL]

[[peripheral.SYSCTRL.on_write]]
name = "ops"
reg = "COMMAND"
when = "(val & 1) != 0"
kind = "conflict"
sources = ["first reading says 1 cycle", "second reading says 3 cycles"]
delay_cycles = { min = 1, max = 3 }

[[peripheral.SYSCTRL.on_write.actions]]
op = "set"
target = "STATUS.LOCKED"

[[peripheral.SYSCTRL.on_write.actions]]
op = "toggle"
target = "CTRL.MODE"
value = "3"

[[peripheral.SYSCTRL.on_write.actions]]
op = "copy"
target = "COUNTER.COUNT"
value = "(val & 0x3) << 8 | 0x34"

[[peripheral.SYSCTRL.on_write.actions]]
op = "write"
target = "WDOG_TIMEOUT.TIMEOUT"
value = "(val & 0x3) + 7"

[[peripheral.SYSCTRL.on_write.actions]]
op = "write"
target = "STATUS.READY"
value = "0"

[[peripheral.SYSCTRL.on_read]]
reg = "TIMER_COUNT"
auto_inc = { target = "TIMER_COUNT.COUNT", step = 2 }
set = [{ target = "STATUS.FAULT", value = "1" }]
return_expr = "0x1234"

[[peripheral.SYSCTRL.on_read]]
reg = "COUNTER"
clear_bits = "0xff00"
''')
    for bound, delay in (("min", 1), ("mid", 2), ("max", 3)):
        eng, off = fresh_engine(regs, custom, bound=bound)
        # Enable WDOG? no; timeout write just updates register.
        d0, _, _ = eng.read(off["CTRL"], 4, 0)
        check(d0 == 1, "CTRL reset changed")
        eng.write(off["COMMAND"], 1, 4, 10)
        eng.step_to(10 + delay)
        d, _, _ = eng.read(off["STATUS"], 4, 10 + delay)
        check(d & 2, f"conflict bound delay wrong for {bound}")
        d, _, _ = eng.read(off["CTRL"], 4, 10 + delay)
        # CTRL reset: ENABLE=1, MODE=0 -> toggle MODE with 3 -> MODE=3 => 0x7
        check(d == 0x7, f"toggle action failed: {d:#x}")
        d, _, _ = eng.read(off["COUNTER"], 4, 10 + delay)
        # COUNTER.COUNT = (1&3)<<8 | 0x34 = 0x134; read then clears 0xff00.
        check((d & 0xffff) == 0x134, f"copy/read clear failed: {d:#x}")
        d, _, _ = eng.read(off["WDOG_TIMEOUT"], 4, 10 + delay)
        check((d & 0xffff) == 8, f"write action failed: {d:#x}")
        d, _, _ = eng.read(off["STATUS"], 4, 10 + delay)
        check((d & 1) == 1, "write action to read-only field was not ignored")
        d1, _, _ = eng.read(off["TIMER_COUNT"], 4, 20)
        check(d1 == 0x1234, f"return_expr failed: {d1:#x}")
        d2, _, _ = eng.read(off["TIMER_COUNT"], 4, 21)
        check(d2 == 0x1234, "return_expr second read failed")
        # auto_inc increments the underlying field after each read (step 2).
        reg = eng.model.all_by_periph["SYSCTRL"]["TIMER_COUNT"]
        check((reg.value & 0xffff) == 4, "auto_inc did not run twice")
        d3, _, _ = eng.read(off["STATUS"], 4, 22)
        check((d3 & 4) == 4, "on_read set action did not set FAULT")


def expect_fail(regs, tmp, name, text, needle):
    path = os.path.join(tmp, name + ".toml")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    model = make_model(regs)
    try:
        behavior_engine.BehaviorEngine(model, path, bound="min")
    except behavior_engine.BehaviorError as e:
        msg = str(e)
        check(needle.lower() in msg.lower(),
              f"{name}: error {msg!r} missing {needle!r}")
        return
    sys.exit(f"check_behavior: FAIL: {name} was accepted")


def check_negatives(regs, tmp):
    head = 'version = 1\nsource = "negative test"\n\n[peripheral.SYSCTRL]\n'
    base_rule = '''

[[peripheral.SYSCTRL.on_write]]
reg = "COMMAND"
when = "{when}"
delay_cycles = {delay}
actions = [{{ op = "set", target = "STATUS.LOCKED" }}]
'''
    expect_fail(
        regs, tmp, "unsafe_import",
        head + base_rule.format(
            when="__import__('os').system('id')", delay="1"),
        "disallowed expression construct")
    expect_fail(
        regs, tmp, "unsafe_attr_call",
        head + base_rule.format(
            when="STATUS.READY.bit_length()", delay="1"),
        "disallowed expression construct")
    expect_fail(
        regs, tmp, "unsafe_dunder_attr",
        head + base_rule.format(
            when="STATUS.READY.__class__", delay="1"),
        "attribute access")
    expect_fail(
        regs, tmp, "unsafe_eval",
        head + base_rule.format(when="eval('1+1')", delay="1"),
        "disallowed expression construct")
    expect_fail(
        regs, tmp, "unknown_register_expr",
        head + base_rule.format(when="NOPE.value", delay="1"),
        "unknown qualified name")
    expect_fail(
        regs, tmp, "unknown_field_expr",
        head + base_rule.format(when="STATUS.NOPE", delay="1"),
        "unknown field")
    expect_fail(
        regs, tmp, "missing_source",
        '''version = 1

[peripheral.SYSCTRL]

[[peripheral.SYSCTRL.on_write]]
reg = "COMMAND"
when = "1"
actions = [{ op = "set", target = "STATUS.LOCKED" }]
''', "missing source")
    expect_fail(
        regs, tmp, "invalid_irq_line",
        head + '''
[[peripheral.SYSCTRL.irq]]
line = 999
when = "1"
source = "bad line test"
''', "invalid IRQ line")
    expect_fail(
        regs, tmp, "duplicate_timer_name",
        head + '''
[[peripheral.SYSCTRL.timer]]
name = "T"
mode = "periodic"
counter_reg = "TIMER_COUNT.COUNT"
period = 5
source = "timer one"

[[peripheral.SYSCTRL.timer]]
name = "T"
mode = "periodic"
counter_reg = "TIMER_COUNT.COUNT"
period = 5
source = "timer two"
''', "duplicate timer name")
    expect_fail(
        regs, tmp, "bad_delay_range",
        head + base_rule.format(when="1", delay="{ min = 5, max = 2 }"),
        "delay_cycles requires")
    expect_fail(
        regs, tmp, "negative_delay",
        head + base_rule.format(when="1", delay="-1"),
        "non-negative")
    expect_fail(
        regs, tmp, "unknown_peripheral",
        '''version = 1
source = "negative"
[peripheral.NOPE]
''', "not in regs.json")
    expect_fail(
        regs, tmp, "unknown_action_op",
        head + '''
[[peripheral.SYSCTRL.on_write]]
reg = "COMMAND"
when = "1"
source = "op test"
actions = [{ op = "explode", target = "STATUS.LOCKED" }]
''', "op must be one of")
    expect_fail(
        regs, tmp, "unknown_top_key",
        'version = 1\nsource = "x"\nbogus = 1\n[peripheral.SYSCTRL]\n',
        "unknown top-level key")
    expect_fail(
        regs, tmp, "bad_version",
        'version = 2\nsource = "x"\n[peripheral.SYSCTRL]\n', "version must be 1")
    expect_fail(
        regs, tmp, "conflict_one_source",
        head + '''
[[peripheral.SYSCTRL.on_write]]
reg = "COMMAND"
when = "1"
kind = "conflict"
sources = ["only one reading"]
delay_cycles = { min = 1, max = 2 }
actions = [{ op = "set", target = "STATUS.LOCKED" }]
''', "needs sources")
    expect_fail(
        regs, tmp, "bad_external",
        '''version = 1
source = "negative"
[peripheral.STUBREG]
external = "qemu:foo"
''', "external must be")
    expect_fail(
        regs, tmp, "external_with_rules",
        '''version = 1
source = "negative"
[peripheral.STUBREG]
external = "silkit:stub"

[[peripheral.STUBREG.irq]]
line = 12
when = "1"
source = "conflict test"
''', "cannot also define")
    expect_fail(
        regs, tmp, "compare_width_mismatch",
        '''version = 1
source = "negative"
[peripheral.SYSCTRL]

[[peripheral.SYSCTRL.timer]]
name = "BAD"
mode = "compare"
counter_reg = "COUNTER.COUNT"
compare_reg = "COUNTER"
source = "width mismatch test"
''', "does not match counter width")
    expect_fail(
        regs, tmp, "bad_timer_name",
        head + '''
[[peripheral.SYSCTRL.timer]]
name = "CTRL"
mode = "periodic"
counter_reg = "TIMER_COUNT.COUNT"
period = 5
source = "name collision"
''', "duplicate timer name")


def check_external(regs, tmp):
    path = os.path.join(tmp, "external.toml")
    with open(path, "w", encoding="utf-8") as f:
        f.write('''version = 1
source = "external escape hatch test"

[peripheral.SYSCTRL]
external = "silkit:sysctrl"
''')
    eng, off = fresh_engine(regs, path)
    status, ev = eng.write(off["CTRL"], 1, 4, 10)
    check(status == 1 and ev.get("error") == "external_not_attached" and
          "not attached to a bridge" in ev.get("detail", ""),
          "unattached external did not report a clear error")
    logs = eng.drain_log_events()
    check(any(e.get("event") == "external_not_attached" for e in logs),
          "external_not_attached log missing")
    # Attaching a bridge handler routes accesses to it.
    seen = []

    def handler(engine, rt, kind, reg, offset, size, data, cycle):
        seen.append((kind, reg.name, offset, size, data, cycle))
        return ((0x55, 0, {"event": kind, "status": 0})
                if kind == "read" else (0, {"event": kind, "status": 0}))
    eng.attach_external("SYSCTRL", handler)
    data, status, _ev = eng.read(off["CTRL"], 4, 11)
    check(data == 0x55 and status == 0 and seen and
          seen[0][1] == "CTRL", "attached external handler not called")


def check_provenance_tools(regs, tmp):
    ds = os.path.join(tmp, "datasheet.txt")
    with open(ds, "w", encoding="utf-8") as f:
        f.write("=====PDF PAGE 1=====\n"
                "The timer handshake needs three cycles after the command.\n")
    model = os.path.join(tmp, "prov_behavior.toml")
    with open(model, "w", encoding="utf-8") as f:
        f.write('''version = 1
source = "provenance test"
[peripheral.SYSCTRL]

[[peripheral.SYSCTRL.on_write]]
reg = "COMMAND"
when = "1"
delay_cycles = 3
actions = [{ op = "set", target = "STATUS.LOCKED" }]
source = "'timer handshake needs three cycles' (PDF PAGE 1)"
''')
    p = run([sys.executable, CHECK_SOURCES, model, ds])
    check(p.returncode == 0, f"check_sources rejected behavior quote: {p.stderr}")
    redacted = os.path.join(tmp, "prov_redacted.toml")
    p = run([sys.executable, REDACT_SOURCES, model, ds, redacted])
    check(p.returncode == 0, f"redact_sources failed on behavior: {p.stderr}")
    text = open(redacted, encoding="utf-8").read()
    check("timer handshake needs three cycles" not in text and
          "[p.1 #" in text, "behavior quotation not redacted")
    p = run([sys.executable, CHECK_SOURCES, redacted, ds])
    check(p.returncode == 0, "check_sources failed after behavior redaction")
    # Fixture sources are paraphrased + assumed; check_sources exits 0 with
    # warnings and no missing quotations.
    p = run([sys.executable, CHECK_SOURCES, BEHAVIOR, "/dev/null"])
    check(p.returncode == 0 and "0 not found" in p.stdout,
          f"fixture provenance check failed: {p.stdout}{p.stderr}")


def check_peer_protocol(regs, out_dir, tmp):
    sock_path = os.path.join(tmp, "behavior.sock")
    log_path = os.path.join(tmp, "behavior.jsonl")
    regs_path = os.path.join(tmp, "regs.json")
    proc = subprocess.Popen(
        [sys.executable, STUB_PEER, "--socket", sock_path, "--regs",
         regs_path, "--behavior", BEHAVIOR, "--bound", "mid",
         "--log", log_path, "--hz", "100000000"],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        for _ in range(500):
            if os.path.exists(sock_path):
                break
            if proc.poll() is not None:
                raise RuntimeError("svd_stub_peer exited early")
            time.sleep(0.01)
        else:
            raise RuntimeError("svd_stub_peer socket did not appear")
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(5)
        s.connect(sock_path)

        def send(msg_type, seq, payload=b""):
            s.sendall(struct.pack("<IHHII", RP_MAGIC, msg_type, 0, seq,
                                  len(payload)) + payload)

        def recv_frame():
            def rfull(n):
                buf = b""
                while len(buf) < n:
                    chunk = s.recv(n - len(buf))
                    if not chunk:
                        raise RuntimeError("unexpected EOF from peer")
                    buf += chunk
                return buf
            magic, msg_type, flags, seq, length = struct.unpack(
                "<IHHII", rfull(16))
            check(magic == RP_MAGIC and flags == 0, "bad peer frame header")
            return msg_type, seq, rfull(length)

        send(RP_MSG_HELLO, 1, struct.pack("<IIQ", 1, 7, 100000000) +
             b"behavior-check".ljust(48, b"\0"))
        typ, seq, pl = recv_frame()
        check(typ == RP_MSG_HELLO_ACK and seq == 1 and len(pl) == 64,
              "bad behavior peer HELLO_ACK")

        def request(msg_type, seq, payload, resp_type):
            send(msg_type, seq, payload)
            interrupts = []
            while True:
                typ, rseq, pl = recv_frame()
                if typ == RP_MSG_INTERRUPT:
                    interrupts.append(pl)
                    continue
                check(typ == resp_type and rseq == seq,
                      f"bad response {typ}/{rseq} expected {resp_type}/{seq}")
                return pl, interrupts

        off = offsets(make_model(regs))
        # Write COMMAND.TRIGGER at cycle 100 -> delayed action at 105 (mid).
        pl, ints = request(
            RP_MSG_WRITE, 2,
            struct.pack("<QQQQII", 100, 1000, off["COMMAND"], 1, 4, 0),
            RP_MSG_WRITE_RESP)
        check(len(pl) == 24 and struct.unpack("<QQII", pl)[2] == 0,
              "bad WRITE_RESP")
        pl, ints = request(
            RP_MSG_READ, 3,
            struct.pack("<QQQII", 104, 1040, off["STATUS"], 4, 0),
            RP_MSG_READ_RESP)
        data, delay, _, status, _ = struct.unpack("<QQQII", pl[:32])
        check(data == 0x5 and status == 0 and not ints,
              "STATUS at cycle 104 wrong")
        pl, ints = request(
            RP_MSG_READ, 4,
            struct.pack("<QQQII", 105, 1050, off["STATUS"], 4, 0),
            RP_MSG_READ_RESP)
        data, _, _, status, _ = struct.unpack("<QQQII", pl[:32])
        check(data == 0x7 and status == 0 and not ints,
              "STATUS at cycle 105 wrong")

        # Timer: mask+enable, start, poll count, read-to-clear with IRQ edges.
        request(RP_MSG_WRITE, 5,
                struct.pack("<QQQQII", 200, 2000, off["CTRL"], 0x9, 4, 0),
                RP_MSG_WRITE_RESP)
        request(RP_MSG_WRITE, 6,
                struct.pack("<QQQQII", 201, 2010, off["TIMER_CTRL"], 1,
                            4, 0), RP_MSG_WRITE_RESP)
        pl, _ = request(
            RP_MSG_READ, 7,
            struct.pack("<QQQII", 205, 2050, off["TIMER_COUNT"], 4, 0),
            RP_MSG_READ_RESP)
        data, _, _, status, _ = struct.unpack("<QQQII", pl[:32])
        check(data == 4 and status == 0, f"TIMER_COUNT at 205 wrong: {data}")
        pl, ints = request(
            RP_MSG_READ, 8,
            struct.pack("<QQQII", 210, 2100, off["TIMER_STATUS"], 4, 0),
            RP_MSG_READ_RESP)
        data, _, _, status, _ = struct.unpack("<QQQII", pl[:32])
        check(data == 1 and status == 0, "TIMER_STATUS read-to-clear wrong")
        frames = list(ints)
        while len(frames) < 2:
            typ, rseq, ip = recv_frame()
            check(typ == RP_MSG_INTERRUPT and rseq == 0,
                  "expected async INTERRUPT frame")
            frames.append(ip)
        parsed = [struct.unpack("<IIQQ", f) for f in frames]
        check(parsed == [(12, 1, 209, 2090), (12, 0, 210, 2100)],
              f"bad interrupt framing/cycles: {parsed}")
        request(RP_MSG_WRITE, 9,
                struct.pack("<QQQQII", 212, 2120, off["TIMER_CTRL"], 0,
                            4, 0), RP_MSG_WRITE_RESP)

        # Watchdog: timeout 10, enable at 301, kick at 305 -> expiry 315.
        request(RP_MSG_WRITE, 10,
                struct.pack("<QQQQII", 300, 3000, off["WDOG_TIMEOUT"], 10,
                            4, 0), RP_MSG_WRITE_RESP)
        request(RP_MSG_WRITE, 11,
                struct.pack("<QQQQII", 301, 3010, off["WDOG_CTRL"], 1, 4,
                            0), RP_MSG_WRITE_RESP)
        request(RP_MSG_WRITE, 12,
                struct.pack("<QQQQII", 305, 3050, off["WDOG_KICK"], 1, 4,
                            0), RP_MSG_WRITE_RESP)
        request(RP_MSG_WRITE, 13,
                struct.pack("<QQQQII", 306, 3060, off["WDOG_KICK"], 0, 4,
                            0), RP_MSG_WRITE_RESP)
        pl, ints = request(
            RP_MSG_SYNC, 14, struct.pack("<QQ", 325, 3250),
            RP_MSG_SYNC_RESP)
        check(len(pl) == 24 and not ints, "unexpected IRQ on watchdog sync")
        pl, _ = request(
            RP_MSG_READ, 15,
            struct.pack("<QQQII", 326, 3260, off["WDOG_STATUS"], 4, 0),
            RP_MSG_READ_RESP)
        data, _, _, status, _ = struct.unpack("<QQQII", pl[:32])
        check(data == 1 and status == 0, "WDOG_STATUS.EXPIRED wrong")

        s.close()
        rc = proc.wait(timeout=5)
        check(rc == 0, f"behavior peer exited {rc}")
        check(not os.path.exists(sock_path), "stale behavior peer socket")
        log = [json.loads(line) for line in
               open(log_path, encoding="utf-8") if line.strip()]
        names = {e.get("event") for e in log}
        for needed in ("hello", "read", "write", "sync", "rule_fired",
                       "action_scheduled", "action_applied", "timer_expire",
                       "irq_edge", "interrupt", "watchdog_expire",
                       "behavior_event", "close"):
            check(needed in names, f"missing {needed} log event")
        check(any(e.get("event") == "action_applied" and
                  e.get("target") == "STATUS.LOCKED" and
                  e.get("cycle") == 105 for e in log),
              "delayed action log cycle wrong")
        check(any(e.get("event") == "watchdog_expire" and
                  e.get("cycle") == 315 for e in log),
              "watchdog expiry log cycle wrong")
        check(any(e.get("event") == "behavior_event" and
                  e.get("name") == "watchdog_reset" and
                  e.get("cycle") == 315 for e in log),
              "watchdog_reset event log missing")
        ints_log = [e for e in log if e.get("event") == "interrupt"]
        check(len(ints_log) == 2 and
              [(e["irq"], e["level"], e["cycle"]) for e in ints_log] ==
              [(12, 1, 209), (12, 0, 210)],
              f"interrupt log mismatch: {ints_log}")
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    # Malformed behavior file is rejected cleanly before opening a socket.
    bad = os.path.join(tmp, "bad.toml")
    with open(bad, "w", encoding="utf-8") as f:
        f.write('''version = 1
[peripheral.SYSCTRL]

[[peripheral.SYSCTRL.on_write]]
reg = "COMMAND"
when = "1"
actions = [{ op = "set", target = "STATUS.LOCKED" }]
''')
    p = run([sys.executable, STUB_PEER, "--socket",
             os.path.join(tmp, "bad.sock"), "--regs", regs_path,
             "--behavior", bad], timeout=10)
    check(p.returncode != 0 and "source" in p.stderr,
          f"malformed behavior not rejected cleanly: {p.stderr}")


def main():
    workdir = os.path.join(ROOT, ".work")
    os.makedirs(workdir, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="check_behavior.",
                                     dir=workdir) as tmp:
        out = os.path.join(tmp, "out")
        p = run([sys.executable, SVD2VECU, "--svd", SVD, "--board", BOARD,
                 "--out-dir", out])
        check(p.returncode == 0, f"svd2vecu failed: {p.stderr}")
        regs = load_regs(out)
        regs_path = os.path.join(tmp, "regs.json")
        with open(regs_path, "w", encoding="utf-8") as f:
            json.dump(regs, f)
        check_fixture_engine(regs, tmp)
        check_negatives(regs, tmp)
        check_external(regs, tmp)
        check_provenance_tools(regs, tmp)
        check_peer_protocol(regs, out, tmp)
    print("behavior: ok (fixture delayed/timer/irq/watchdog, bounds, "
          "conflict provenance, action ops, AST/security negatives, "
          "external hatch, JSONL/interrupt peer protocol)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
