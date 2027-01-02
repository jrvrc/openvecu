#!/usr/bin/env python3
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
"""Checks for svd2vecu.py, the synthetic SVD fixture and svd_stub_peer.py.

Runs without QEMU: generates all artifacts, verifies description stripping,
validates soc.toml with tmc.py, exercises negative input errors, tests the
register-backed stub peer semantics (RO/RW/WO/W1C/write-once) and performs a
small wire-protocol smoke test over a Unix socket.
"""
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import tomllib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT_DIR = os.path.join(ROOT, "scripts")
SVD2VECU = os.path.join(SCRIPT_DIR, "svd2vecu.py")
STUB_PEER = os.path.join(SCRIPT_DIR, "svd_stub_peer.py")
TMC = os.path.join(SCRIPT_DIR, "tmc.py")
SVD = os.path.join(ROOT, "tests", "fixtures", "openvecu_demo.svd")
BOARD = os.path.join(ROOT, "tests", "fixtures", "openvecu_demo_board.toml")
SENTINEL = "OPENVECU_PROSE_SENTINEL"

sys.path.insert(0, SCRIPT_DIR)
import svd_stub_peer  # noqa: E402


def check(cond, msg):
    if not cond:
        sys.exit(f"check_svd2vecu: FAIL: {msg}")


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def parse_cfg(path):
    out = {}
    with open(path, encoding="utf-8") as f:
        for lineno, line in enumerate(f, 1):
            line = line.rstrip("\n")
            if not line or line.startswith("#"):
                continue
            check(line.count("=") == 1, f"chip.cfg:{lineno}: not key=value")
            key, val = line.split("=", 1)
            check(key and val, f"chip.cfg:{lineno}: empty key/value")
            check(key not in out, f"chip.cfg:{lineno}: duplicate key {key}")
            out[key] = val
    return out


def find_reg(regs, periph, name):
    for p in regs["peripherals"]:
        if p["name"] == periph:
            for r in p["registers"]:
                if r["name"] == name:
                    return r
    raise AssertionError(f"missing register {periph}.{name}")


def check_artifacts(out_dir):
    expected = {"chip.toml", "chip.cfg", "regs.json", "soc.toml"}
    for name in expected:
        path = os.path.join(out_dir, name)
        check(os.path.isfile(path) and os.path.getsize(path) > 0,
              f"missing/empty output {name}")

    # No SVD prose leaks by default.
    for name in expected:
        text = open(os.path.join(out_dir, name), encoding="utf-8").read()
        check(SENTINEL not in text,
              f"default output {name} leaked SVD <description> prose")

    # chip.toml
    with open(os.path.join(out_dir, "chip.toml"), "rb") as f:
        chip = tomllib.load(f)
    check(chip["schema"] == "openvecu.chip.v1", "bad chip.toml schema")
    check(chip["name"] == "openvecu-demo" and chip["arch"] == "riscv32" and
          chip["cpu"] == "rv32" and chip["hz"] == "100m" and
          chip["hz_hz"] == 100000000, "chip metadata mismatch")
    check(chip["license"] == "Apache-2.0", "chip license label missing")
    check(chip["descriptions"] == "stripped", "descriptions flag wrong")
    sha = hashlib.sha256(open(SVD, "rb").read()).hexdigest()
    check(chip["svd_sha256"] == sha, "svd_sha256 mismatch")
    soc = chip["soc"]
    check(soc["rp_proxy_base"] == 0x10002000 and
          soc["rp_proxy_size"] == 0x1000 and soc["rp_proxy_irq"] == 12,
          "chip.toml rp_proxy window metadata wrong")
    check(soc["plic_base"] == 0x0c000000 and soc["plic_num_sources"] == 64,
          "chip.toml PLIC metadata wrong")
    mems = {m["name"]: m for m in chip["memory"]}
    check(set(mems) == {"flash", "sram"} and mems["sram"]["kind"] == "ram" and
          mems["flash"]["kind"] == "rom", "chip.toml memory regions wrong")
    periphs = {p["name"]: p for p in chip["peripheral"]}
    check(set(periphs) == {"RP", "SYSCTRL", "STUBREG"},
          "chip.toml peripherals wrong")
    check(periphs["RP"]["kind"] == "rp_proxy" and
          periphs["RP"]["irq"] == 12, "RP kind/irq wrong")
    check(periphs["SYSCTRL"]["base"] == 0x10002400 and
          periphs["SYSCTRL"]["kind"] == "rp_proxy", "SYSCTRL mapping wrong")
    check(periphs["STUBREG"]["kind"] == "stub", "STUBREG kind wrong")
    rp_regs = {r["name"]: r for r in periphs["RP"]["register"]}
    check(rp_regs["ID"]["reset_value"] == 0x52500001 and
          rp_regs["ID"]["access"] == "read-only", "RP ID metadata wrong")
    ctrl_regs = {r["name"]: r for r in periphs["SYSCTRL"]["register"]}
    check(ctrl_regs["CTRL"]["reset_value"] == 0x1, "CTRL reset wrong")
    check(ctrl_regs["IRQ_STATUS"]["w1c_mask"] == 0x3 and
          ctrl_regs["IRQ_STATUS"]["modified_write_values"] == "oneToClear",
          "IRQ_STATUS W1C metadata wrong")
    check(ctrl_regs["LOCK_KEY"]["write_once_mask"] == 0xffffffff,
          "LOCK_KEY write-once metadata wrong")
    check(ctrl_regs["COMMAND"]["wo_mask"] == 0x3 and
          ctrl_regs["COMMAND"]["read_mask"] == 0, "COMMAND WO metadata wrong")

    # chip.cfg
    cfg = parse_cfg(os.path.join(out_dir, "chip.cfg"))
    check(cfg["version"] == "1" and cfg["name"] == "openvecu-demo" and
          cfg["arch"] == "riscv32" and cfg["cpu"] == "rv32" and
          cfg["hz"] == "100000000", "chip.cfg header mismatch")
    check(cfg["plic.base"] == "0x0c000000" and
          cfg["plic.num_sources"] == "64", "chip.cfg PLIC mismatch")
    check(cfg["memory.0.name"] == "flash" and
          cfg["memory.0.kind"] == "rom" and
          cfg["memory.1.name"] == "sram" and
          cfg["memory.1.kind"] == "ram" and
          cfg["memory.1.base"] == "0x80000000", "chip.cfg memory mismatch")
    check(cfg["peripheral.0.name"] == "RP" and
          cfg["peripheral.0.kind"] == "rp_proxy", "chip.cfg RP mismatch")
    check(cfg["peripheral.1.name"] == "SYSCTRL" and
          cfg["peripheral.1.base"] == "0x10002400", "chip.cfg SYSCTRL mismatch")
    check(cfg["peripheral.2.name"] == "STUBREG" and
          cfg["peripheral.2.kind"] == "stub", "chip.cfg STUBREG mismatch")
    check(cfg["rp_proxy.base"] == "0x10002000" and
          cfg["rp_proxy.size"] == "0x00001000" and
          cfg["rp_proxy.irq"] == "12", "chip.cfg rp_proxy mismatch")

    # regs.json
    regs = json.load(open(os.path.join(out_dir, "regs.json"),
                          encoding="utf-8"))
    check(regs["schema"] == "openvecu.regs.v1" and
          regs["source_sha256"] == sha, "regs.json header mismatch")
    check(regs["window"] == {"base": 0x10002000, "size": 0x1000},
          "regs.json window mismatch")
    status = find_reg(regs, "SYSCTRL", "STATUS")
    irq_status = find_reg(regs, "SYSCTRL", "IRQ_STATUS")
    command = find_reg(regs, "SYSCTRL", "COMMAND")
    lock_key = find_reg(regs, "SYSCTRL", "LOCK_KEY")
    ctrl = find_reg(regs, "SYSCTRL", "CTRL")
    rp_id = find_reg(regs, "RP", "ID")
    check(rp_id["reset_value"] == 0x52500001 and
          rp_id["offset_in_window"] == 0, "regs.json RP ID wrong")
    check(ctrl["reset_value"] == 1 and ctrl["write_mask"] == 0xf,
          "regs.json CTRL masks wrong")
    check(status["write_mask"] == 0 and status["reset_value"] == 5,
          "regs.json STATUS RO masks wrong")
    check(irq_status["w1c_mask"] == 3 and
          irq_status["reset_value"] == 3, "regs.json W1C masks wrong")
    check(command["read_mask"] == 0 and command["wo_mask"] == 3,
          "regs.json WO masks wrong")
    check(lock_key["write_once_mask"] == 0xffffffff,
          "regs.json write-once mask wrong")
    check(status["offset_in_window"] == 0x404 and
          irq_status["offset_in_window"] == 0x408,
          "regs.json window offsets wrong")

    # soc.toml validated by tmc.py.
    with open(os.path.join(out_dir, "soc.toml"), "rb") as f:
        soc_model = tomllib.load(f)
    ext = soc_model["extends"]
    check(os.path.isfile(os.path.join(out_dir, ext)),
          f"soc.toml extends target not found: {ext}")
    check(len(soc_model["memory"]) == 2 and
          all(m.get("assumed") is True for m in soc_model["memory"]),
          "soc.toml memory skeleton wrong")
    tm = os.path.join(out_dir, "soc.tm")
    p = run([sys.executable, TMC, os.path.join(out_dir, "soc.toml"),
             "-o", tm])
    check(p.returncode == 0, f"tmc rejected generated soc.toml: {p.stderr}")
    tm_text = open(tm, encoding="utf-8").read()
    check("wait 2147483648 1048576 0 0 32 1" in tm_text,
          "compiled soc.tm missing sram wait directive")
    return regs


def check_stub_peer_unit(regs):
    def off(periph, name):
        r = find_reg(regs, periph, name)
        check(r["offset_in_window"] is not None,
              f"{periph}.{name} has no window offset")
        return r["offset_in_window"], r["size"]

    model = svd_stub_peer.RegisterModel(regs)
    id_off, id_size = off("RP", "ID")
    data, status, ev = model.read(id_off, id_size)
    check(data == 0x52500001 and status == 0 and
          ev["peripheral"] == "RP" and ev["register"] == "ID",
          "stub peer RP ID reset/symbolic name failed")

    ctrl_off, ctrl_size = off("SYSCTRL", "CTRL")
    data, status, ev = model.read(ctrl_off, ctrl_size)
    check(data == 1 and status == 0, "CTRL reset value wrong")
    status, ev = model.write(ctrl_off, 0xF, ctrl_size)
    check(status == 0 and set(ev["changed_fields"]) == {"MODE", "IRQ_EN"},
          f"CTRL RW changed fields wrong: {ev}")
    data, status, _ = model.read(ctrl_off, ctrl_size)
    check(data == 0xF, "CTRL RW readback wrong")

    st_off, st_size = off("SYSCTRL", "STATUS")
    status, ev = model.write(st_off, 0xFFFFFFFF, st_size)
    check(status == 0 and ev.get("ignored_ro") is True and
          ev["changed_fields"] == [], "RO write not ignored")
    data, status, _ = model.read(st_off, st_size)
    check(data == 5, "RO register value changed after write")

    irq_off, irq_size = off("SYSCTRL", "IRQ_STATUS")
    data, status, _ = model.read(irq_off, irq_size)
    check(data == 3, "W1C reset value wrong")
    status, ev = model.write(irq_off, 0x1, irq_size)
    check(status == 0 and ev["changed_fields"] == ["OVERFLOW"],
          f"W1C clear OVERFLOW event wrong: {ev}")
    data, _, _ = model.read(irq_off, irq_size)
    check(data == 2, "W1C clear OVERFLOW readback wrong")
    status, ev = model.write(irq_off, 0x0, irq_size)
    check(status == 0 and ev["changed_fields"] == [], "W1C write-0 changed bits")
    data, _, _ = model.read(irq_off, irq_size)
    check(data == 2, "W1C write-0 did not preserve bits")
    status, ev = model.write(irq_off, 0x2, irq_size)
    check(status == 0 and ev["changed_fields"] == ["TIMEOUT"],
          "W1C clear TIMEOUT event wrong")
    data, _, _ = model.read(irq_off, irq_size)
    check(data == 0, "W1C clear TIMEOUT readback wrong")

    en_off, en_size = off("SYSCTRL", "IRQ_ENABLE")
    model.write(en_off, 0x3, en_size)
    data, _, _ = model.read(en_off, en_size)
    check(data == 0x3, "IRQ_ENABLE RW readback wrong")

    cmd_off, cmd_size = off("SYSCTRL", "COMMAND")
    model.write(cmd_off, 0x1, cmd_size)
    data, status, ev = model.read(cmd_off, cmd_size)
    check(data == 0 and status == 0 and ev.get("write_only") is True,
          "WO read did not return zero")
    err_model = svd_stub_peer.RegisterModel(regs, wo_read="error")
    data, status, ev = err_model.read(cmd_off, cmd_size)
    check(status == 1 and data == 0, "WO read error mode failed")

    lock_off, lock_size = off("SYSCTRL", "LOCK_KEY")
    model.write(lock_off, 0x1234, lock_size)
    data, _, _ = model.read(lock_off, lock_size)
    check(data == 0x1234, "write-once first write failed")
    status, ev = model.write(lock_off, 0x5678, lock_size)
    check(status == 0 and ev.get("ignored") == "write-once" and
          ev["changed_fields"] == [], "write-once second write not ignored")
    data, _, _ = model.read(lock_off, lock_size)
    check(data == 0x1234, "write-once value changed on second write")

    data, status, ev = model.read(0x100, 4)
    check(status == 1 and data == 0 and ev.get("error") == "unmapped",
          "unmapped read did not return error")


def check_stub_peer_protocol(regs, tmp):
    sock_path = os.path.join(tmp, "stub.sock")
    log_path = os.path.join(tmp, "stub.jsonl")
    regs_path = os.path.join(tmp, "regs.json")
    proc = subprocess.Popen(
        [sys.executable, STUB_PEER, "--socket", sock_path, "--regs",
         regs_path, "--log", log_path, "--hz", "100000000"],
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
            s.sendall(struct.pack("<IHHII", 0x31585052, msg_type, 0, seq,
                                  len(payload)) + payload)

        def recv():
            def rfull(n):
                buf = b""
                while len(buf) < n:
                    chunk = s.recv(n - len(buf))
                    if not chunk:
                        raise RuntimeError("unexpected EOF from stub peer")
                    buf += chunk
                return buf
            magic, msg_type, flags, seq, length = struct.unpack(
                "<IHHII", rfull(16))
            check(magic == 0x31585052 and flags == 0, "bad stub frame header")
            return msg_type, seq, rfull(length)

        send(1, 1, struct.pack("<IIQ", 1, 7, 100000000) +
             b"check".ljust(48, b"\0"))
        typ, seq, pl = recv()
        check(typ == 2 and seq == 1 and len(pl) == 64, "bad HELLO_ACK")
        ver, status, features, _ = struct.unpack("<IIII", pl[:16])
        check(ver == 1 and status == 0 and features == 7, "bad HELLO_ACK fields")

        rp_id = find_reg(regs, "RP", "ID")
        send(3, 2, struct.pack("<QQQII", 1000, 10000,
                               rp_id["offset_in_window"], 4, 0))
        typ, seq, pl = recv()
        data, delay, dns, status, _ = struct.unpack("<QQQII", pl[:32])
        check(typ == 4 and seq == 2 and data == 0x52500001 and
              delay == 0 and dns == 0 and status == 0, "bad READ_RESP")

        ctrl = find_reg(regs, "SYSCTRL", "CTRL")
        send(5, 3, struct.pack("<QQQQII", 2000, 20000,
                               ctrl["offset_in_window"], 0xF, 4, 0))
        typ, seq, pl = recv()
        delay, dns, status, _ = struct.unpack("<QQII", pl[:24])
        check(typ == 6 and seq == 3 and delay == 0 and status == 0,
              "bad WRITE_RESP")
        send(3, 4, struct.pack("<QQQII", 3000, 30000,
                               ctrl["offset_in_window"], 4, 0))
        typ, seq, pl = recv()
        data, _, _, status, _ = struct.unpack("<QQQII", pl[:32])
        check(typ == 4 and seq == 4 and data == 0xF and status == 0,
              "stub peer RW readback failed")

        send(8, 5, struct.pack("<QQ", 4000, 40000))
        typ, seq, pl = recv()
        check(typ == 9 and seq == 5 and len(pl) == 24, "bad SYNC_RESP")
        s.close()
        rc = proc.wait(timeout=5)
        check(rc == 0, f"svd_stub_peer exited {rc}")
        check(not os.path.exists(sock_path), "stale stub peer socket")
        log = [json.loads(line) for line in
               open(log_path, encoding="utf-8") if line.strip()]
        events = {e.get("event") for e in log}
        check({"hello", "read", "write", "sync", "close"} <= events,
              f"missing stub log events: {events}")
        check(any(e.get("peripheral") == "SYSCTRL" and
                  e.get("register") == "CTRL" and
                  "MODE" in e.get("changed_fields", [])
                  for e in log), "symbolic register/changed field log missing")
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def main():
    workdir = os.path.join(ROOT, ".work")
    os.makedirs(workdir, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="svd2vecu.", dir=workdir) as tmp:
        out = os.path.join(tmp, "out")
        p = run([sys.executable, SVD2VECU, "--svd", SVD, "--board", BOARD,
                 "--out-dir", out])
        check(p.returncode == 0, f"svd2vecu failed: {p.stderr}")
        regs = check_artifacts(out)

        # --keep-descriptions only affects chip.toml/regs.json.
        out_keep = os.path.join(tmp, "out_keep")
        p = run([sys.executable, SVD2VECU, "--svd", SVD, "--board", BOARD,
                 "--out-dir", out_keep, "--keep-descriptions"])
        check(p.returncode == 0, f"svd2vecu --keep-descriptions failed: {p.stderr}")
        for name in ("chip.toml", "regs.json"):
            text = open(os.path.join(out_keep, name), encoding="utf-8").read()
            check(SENTINEL in text, f"--keep-descriptions missing in {name}")
        for name in ("chip.cfg", "soc.toml"):
            text = open(os.path.join(out_keep, name), encoding="utf-8").read()
            check(SENTINEL not in text,
                  f"{name} must never contain descriptions")

        # Negative: overlapping memory region.
        board_text = open(BOARD, encoding="utf-8").read()
        bad_overlap = os.path.join(tmp, "bad_overlap.toml")
        with open(bad_overlap, "w", encoding="utf-8") as f:
            f.write(board_text + '''
[[memory]]
name = "overlap"
kind = "rom"
base = 0x80000000
size = 0x00001000
width_bits = 32
fetch_ws = 0
data_ws = 0
''')
        p = run([sys.executable, SVD2VECU, "--svd", SVD, "--board",
                 bad_overlap, "--out-dir", os.path.join(tmp, "o1")])
        check(p.returncode != 0 and "overlap" in p.stderr.lower(),
              f"overlapping memory not rejected cleanly: {p.stderr}")

        # Negative: missing required board field.
        bad_missing = os.path.join(tmp, "bad_missing.toml")
        with open(bad_missing, "w", encoding="utf-8") as f:
            for line in board_text.splitlines():
                if line.startswith("cpu ="):
                    continue
                f.write(line + "\n")
        p = run([sys.executable, SVD2VECU, "--svd", SVD, "--board",
                 bad_missing, "--out-dir", os.path.join(tmp, "o2")])
        check(p.returncode != 0 and "cpu" in p.stderr,
              f"missing board field not rejected cleanly: {p.stderr}")

        # Negative: unsupported derivedFrom must fail clearly.
        svd_text = open(SVD, encoding="utf-8").read()
        bad_svd = os.path.join(tmp, "derived.svd")
        with open(bad_svd, "w", encoding="utf-8") as f:
            f.write(svd_text.replace("<register>",
                                     '<register derivedFrom="RP.ID">', 1))
        p = run([sys.executable, SVD2VECU, "--svd", bad_svd, "--board",
                 BOARD, "--out-dir", os.path.join(tmp, "o3")])
        check(p.returncode != 0 and "derivedFrom" in p.stderr,
              f"derivedFrom not rejected cleanly: {p.stderr}")

        # Negative: unsupported register width.
        bad_width = os.path.join(tmp, "bad_width.svd")
        with open(bad_width, "w", encoding="utf-8") as f:
            f.write(svd_text.replace("<size>32</size>", "<size>64</size>", 1))
        p = run([sys.executable, SVD2VECU, "--svd", bad_width, "--board",
                 BOARD, "--out-dir", os.path.join(tmp, "o4")])
        check(p.returncode != 0 and "width" in p.stderr,
              f"invalid width not rejected cleanly: {p.stderr}")

        # Stub peer unit and wire smoke tests.
        shutil.copyfile(os.path.join(out, "regs.json"),
                        os.path.join(tmp, "regs.json"))
        check_stub_peer_unit(regs)
        check_stub_peer_protocol(regs, tmp)

    print("svd2vecu: ok (artifacts, stripper, tmc overlay, negatives, "
          "stub peer RO/RW/WO/W1C/write-once)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
