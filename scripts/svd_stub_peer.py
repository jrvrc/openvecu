#!/usr/bin/env python3
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
"""Register-backed Remote-Port stub peer driven by svd2vecu regs.json.

Implements the minimal openvecu Remote-Port subset (HELLO, READ, WRITE,
SYNC) over a Unix stream socket and models register semantics from the SVD
metadata: reset values, read-only (writes ignored), write-only (reads return
zero or error, selectable), read-write, write-once and oneToClear (W1C)
fields. With --behavior it also executes declarative peripheral behavior
(delayed actions, read side effects, timers, watchdogs, IRQ lines) from a
behavior TOML using virtual QEMU cycle timestamps and emits async INTERRUPT
frames. Every access is logged as JSONL with symbolic peripheral/register
names and the bitfield names that changed.
"""
import argparse
import json
import os
import signal
import socket
import struct
import sys
import time

from behavior_engine import BehaviorEngine, BehaviorError

RP_WIRE_MAGIC = 0x31585052
RP_WIRE_VERSION = 1
RP_WIRE_HEADER_SIZE = 16
RP_WIRE_MAX_PAYLOAD = 4096

RP_MSG_HELLO = 1
RP_MSG_HELLO_ACK = 2
RP_MSG_READ = 3
RP_MSG_READ_RESP = 4
RP_MSG_WRITE = 5
RP_MSG_WRITE_RESP = 6
RP_MSG_INTERRUPT = 7
RP_MSG_SYNC = 8
RP_MSG_SYNC_RESP = 9

RP_STATUS_OK = 0
RP_STATUS_ERROR = 1
RP_FEATURES = 0x7  # IRQ | DMA | SYNC


class Field:
    def __init__(self, obj):
        self.name = obj["name"]
        self.bit_offset = int(obj["bit_offset"])
        self.bit_width = int(obj["bit_width"])
        self.access = obj["access"]
        self.modified = obj.get("modified_write_values", "modify")
        self.reset_value = int(obj["reset_value"])
        self.mask = ((1 << self.bit_width) - 1) << self.bit_offset


class Register:
    def __init__(self, peripheral, obj):
        self.peripheral = peripheral
        self.name = obj["name"]
        self.offset = int(obj["offset"])
        self.address = int(obj["address"])
        self.size = int(obj["size"])
        self.size_bits = int(obj["size_bits"])
        self.access = obj["access"]
        self.modified = obj.get("modified_write_values", "modify")
        self.reset_value = int(obj["reset_value"])
        self.value = self.reset_value
        self.write_mask = int(obj["write_mask"])
        self.read_mask = int(obj["read_mask"])
        self.w1c_mask = int(obj["w1c_mask"])
        self.write_once_mask = int(obj["write_once_mask"])
        self.wo_mask = int(obj["wo_mask"])
        self.offset_in_window = obj.get("offset_in_window")
        self.fields = [Field(f) for f in obj.get("fields", [])]
        # Bits already written in write-once fields.
        self.written_once_mask = 0

    def field_names(self, value):
        return [f.name for f in self.fields if value & f.mask]


class RegisterModel:
    def __init__(self, regs, wo_read="zero"):
        if wo_read not in ("zero", "error"):
            raise ValueError("wo_read must be 'zero' or 'error'")
        self.wo_read = wo_read
        self.schema = regs.get("schema")
        if self.schema != "openvecu.regs.v1":
            raise ValueError(f"unsupported regs.json schema {self.schema!r}")
        window = regs.get("window")
        if not window or int(window.get("size", 0)) <= 0:
            raise ValueError("regs.json has no rp_proxy window")
        self.window_base = int(window["base"])
        self.window_size = int(window["size"])
        self.registers = []
        self.by_window_offset = {}
        self.all_registers = []
        self.all_by_periph = {}
        self.peripheral_defs = {}
        self.irq_values = sorted({
            int(p.get("irq", 0)) for p in regs.get("peripherals", [])
            if int(p.get("irq", 0)) > 0
        })
        self._seen_names = set()
        for periph in regs.get("peripherals", []):
            pname = periph["name"]
            self.peripheral_defs[pname] = periph
            self.all_by_periph.setdefault(pname, {})
            for r in periph.get("registers", []):
                reg = Register(pname, r)
                key = (pname, reg.name)
                if key in self._seen_names:
                    raise ValueError(f"duplicate register {pname}.{reg.name}")
                self._seen_names.add(key)
                reg.fields_by_name = {f.name: f for f in reg.fields}
                self.all_registers.append(reg)
                self.all_by_periph[pname][reg.name] = reg
                off = reg.offset_in_window
                if off is None:
                    continue
                off = int(off)
                if off < 0 or off + reg.size > self.window_size:
                    continue
                end = off + reg.size
                for other_off, other_end, other in self.registers:
                    if off < other_end and other_off < end:
                        raise ValueError(
                            f"overlapping regs.json window registers "
                            f"{other.peripheral}.{other.name} and "
                            f"{pname}.{reg.name}")
                self.registers.append((off, end, reg))
                self.by_window_offset[off] = reg
        if not self.registers:
            raise ValueError("regs.json has no registers inside rp_proxy window")

    def _lookup(self, offset, size):
        if size not in (1, 2, 4):
            return None, 0
        end = offset + size
        for reg_off, reg_end, reg in self.registers:
            if reg_off <= offset and end <= reg_end:
                return reg, offset - reg_off
        return None, 0

    def read(self, offset, size=4):
        reg, rel = self._lookup(offset, size)
        if reg is None:
            return 0, RP_STATUS_ERROR, {
                "event": "read", "offset": offset, "size": size,
                "status": RP_STATUS_ERROR, "error": "unmapped",
            }
        if reg.access == "write-only" or reg.read_mask == 0:
            if self.wo_read == "error":
                return 0, RP_STATUS_ERROR, {
                    "event": "read", "peripheral": reg.peripheral,
                    "register": reg.name, "offset": offset, "size": size,
                    "status": RP_STATUS_ERROR, "error": "write-only",
                }
            data = 0
            return data, RP_STATUS_OK, {
                "event": "read", "peripheral": reg.peripheral,
                "register": reg.name, "offset": offset, "size": size,
                "data": data, "status": RP_STATUS_OK,
                "fields": [], "write_only": True,
            }
        visible = reg.value & reg.read_mask
        shift = rel * 8
        mask = (1 << (size * 8)) - 1
        data = (visible >> shift) & mask
        event = {
            "event": "read", "peripheral": reg.peripheral,
            "register": reg.name, "offset": offset, "size": size,
            "data": data, "status": RP_STATUS_OK,
            "fields": reg.field_names(visible),
        }
        return data, RP_STATUS_OK, event

    def write(self, offset, data, size=4):
        reg, rel = self._lookup(offset, size)
        if reg is None:
            return RP_STATUS_ERROR, {
                "event": "write", "offset": offset, "size": size,
                "data": data, "status": RP_STATUS_ERROR, "error": "unmapped",
            }
        if size not in (1, 2, 4):
            return RP_STATUS_ERROR, {
                "event": "write", "offset": offset, "size": size,
                "data": data, "status": RP_STATUS_ERROR,
                "error": "bad-size",
            }
        size_mask = (1 << (size * 8)) - 1
        input_bits = (data & size_mask) << (rel * 8)
        byte_bits = size_mask << (rel * 8)
        old = reg.value
        new = old
        written_fields = []
        ignored_reason = None
        attempted = False

        if reg.write_mask == 0:
            if input_bits & size_mask:
                attempted = True
            ignored_reason = "read-only"
        else:
            for f in reg.fields:
                intersect = f.mask & byte_bits
                if not intersect:
                    continue
                if f.access == "read-only":
                    if input_bits & intersect:
                        attempted = True
                        ignored_reason = "read-only"
                    continue
                bits = input_bits & intersect
                if bits:
                    written_fields.append(f.name)
                    attempted = True
                if f.modified == "oneToClear":
                    # Keep bits untouched in this byte; clear where written 1.
                    new = new & ~bits
                elif f.access in ("writeOnce", "read-writeOnce"):
                    allowed = intersect & ~reg.written_once_mask
                    if bits & ~allowed:
                        ignored_reason = "write-once"
                    new = (new & ~allowed) | (bits & allowed)
                    reg.written_once_mask |= allowed
                else:
                    new = (new & ~intersect) | (input_bits & intersect)

        changed_fields = []
        for f in reg.fields:
            if (old ^ new) & f.mask:
                changed_fields.append(f.name)
        reg.value = new
        event = {
            "event": "write", "peripheral": reg.peripheral,
            "register": reg.name, "offset": offset, "size": size,
            "data": data & size_mask, "status": RP_STATUS_OK,
            "value": new,
            "written_fields": written_fields,
            "changed_fields": changed_fields,
            "ignored_ro": reg.write_mask == 0 or ignored_reason == "read-only",
        }
        if ignored_reason:
            event["ignored"] = ignored_reason
        return RP_STATUS_OK, event

    def reset(self):
        for reg in self.all_registers:
            reg.value = reg.reset_value
            reg.written_once_mask = 0


def load_model(regs_path, wo_read="zero"):
    with open(regs_path, encoding="utf-8") as f:
        regs = json.load(f)
    return RegisterModel(regs, wo_read=wo_read)


def _u16(buf, off):
    return struct.unpack_from("<H", buf, off)[0]


def _u32(buf, off):
    return struct.unpack_from("<I", buf, off)[0]


def _u64(buf, off):
    return struct.unpack_from("<Q", buf, off)[0]


def _put_u32(v):
    return struct.pack("<I", v & 0xFFFFFFFF)


def _put_u64(v):
    return struct.pack("<Q", v & 0xFFFFFFFFFFFFFFFF)


class StubPeerServer:
    def __init__(self, model, socket_path, log_path=None, hz=100000000,
                 name="openvecu-svd-stub", engine=None):
        self.model = model
        self.socket_path = socket_path
        self.log_path = log_path
        self.hz = hz
        self.name = name
        self.engine = engine
        self.log_file = None
        self.stop = False
        self.hello_done = False

    def log(self, event):
        if not self.log_file:
            return
        self.log_file.write(json.dumps(event, sort_keys=True) + "\n")
        self.log_file.flush()

    def flush_engine_logs(self):
        if self.engine is None:
            return
        for ev in self.engine.drain_log_events():
            self.log(ev)

    def send_irq_edges(self, conn):
        if self.engine is None:
            return
        for edge in self.engine.drain_irq_edges():
            cycle = int(edge["cycle"])
            ns = (cycle * 1000000000) // self.hz if self.hz else 0
            payload = struct.pack("<IIQQ", int(edge["line"]),
                                  int(edge["level"]) & 1, cycle, ns)
            self.send_frame(conn, RP_MSG_INTERRUPT, 0, payload)
            self.log({
                "event": "interrupt", "irq": int(edge["line"]),
                "level": int(edge["level"]) & 1, "cycle": cycle, "ns": ns,
                "qemu_cycle": self.engine.current_cycle,
                "reason": "behavior",
            })

    def send_frame(self, conn, msg_type, seq, payload=b""):
        hdr = struct.pack("<IHHII", RP_WIRE_MAGIC, msg_type, 0, seq,
                          len(payload))
        conn.sendall(hdr + payload)

    def recv_exact(self, conn, length):
        chunks = []
        got = 0
        while got < length:
            if self.stop:
                return None
            try:
                chunk = conn.recv(length - got)
            except socket.timeout:
                continue
            except OSError:
                return None
            if not chunk:
                return None
            chunks.append(chunk)
            got += len(chunk)
        return b"".join(chunks)

    def handle_frame(self, conn, msg_type, seq, payload):
        if msg_type == RP_MSG_HELLO:
            version = _u32(payload, 0) if len(payload) >= 4 else 0
            qemu_hz = _u64(payload, 8) if len(payload) >= 16 else 0
            status = (RP_STATUS_OK if version == RP_WIRE_VERSION
                      else RP_STATUS_ERROR)
            resp = struct.pack("<IIII", RP_WIRE_VERSION, status,
                               RP_FEATURES, 0)
            resp += self.name.encode("ascii")[:47].ljust(48, b"\0")
            self.send_frame(conn, RP_MSG_HELLO_ACK, seq, resp)
            self.log({"event": "hello", "version": version,
                      "qemu_hz": qemu_hz, "peer_hz": self.hz,
                      "status": status})
            if status == RP_STATUS_OK:
                self.hello_done = True
                if self.engine is not None:
                    self.flush_engine_logs()
                    self.send_irq_edges(conn)
            return True
        if not self.hello_done:
            self.log({"event": "error", "reason": "no_hello"})
            return False
        if msg_type == RP_MSG_READ:
            cycle = _u64(payload, 0) if len(payload) >= 32 else 0
            ns = _u64(payload, 8) if len(payload) >= 32 else 0
            addr = _u64(payload, 16) if len(payload) >= 32 else 0
            size = _u32(payload, 24) if len(payload) >= 32 else 4
            if self.engine is not None:
                data, status, event = self.engine.read(
                    int(addr), int(size), int(cycle))
            else:
                data, status, event = self.model.read(int(addr), int(size))
            resp = _put_u64(data) + _put_u64(0) + _put_u64(0) + \
                _put_u32(status) + _put_u32(0)
            self.send_frame(conn, RP_MSG_READ_RESP, seq, resp)
            event.update({"seq": seq, "qemu_cycle": cycle, "qemu_ns": ns,
                          "delay_cycles": 0})
            self.log(event)
            if self.engine is not None:
                self.flush_engine_logs()
                self.send_irq_edges(conn)
            return True
        if msg_type == RP_MSG_WRITE:
            cycle = _u64(payload, 0) if len(payload) >= 40 else 0
            ns = _u64(payload, 8) if len(payload) >= 40 else 0
            addr = _u64(payload, 16) if len(payload) >= 40 else 0
            value = _u64(payload, 24) if len(payload) >= 40 else 0
            size = _u32(payload, 32) if len(payload) >= 40 else 4
            if self.engine is not None:
                status, event = self.engine.write(
                    int(addr), int(value), int(size), int(cycle))
            else:
                status, event = self.model.write(
                    int(addr), int(value), int(size))
            resp = _put_u64(0) + _put_u64(0) + _put_u32(status) + _put_u32(0)
            self.send_frame(conn, RP_MSG_WRITE_RESP, seq, resp)
            event.update({"seq": seq, "qemu_cycle": cycle, "qemu_ns": ns,
                          "delay_cycles": 0})
            self.log(event)
            if self.engine is not None:
                self.flush_engine_logs()
                self.send_irq_edges(conn)
            return True
        if msg_type == RP_MSG_SYNC:
            cycle = _u64(payload, 0) if len(payload) >= 16 else 0
            ns = _u64(payload, 8) if len(payload) >= 16 else 0
            if self.engine is not None:
                try:
                    self.engine.step_to(int(cycle))
                except BehaviorError as e:
                    self.log({"event": "error", "reason": "behavior",
                              "detail": str(e)})
            resp = _put_u64(0) + _put_u64(0) + _put_u32(RP_STATUS_OK) + \
                _put_u32(0)
            self.send_frame(conn, RP_MSG_SYNC_RESP, seq, resp)
            self.log({"event": "sync", "seq": seq, "qemu_cycle": cycle,
                      "qemu_ns": ns})
            if self.engine is not None:
                self.flush_engine_logs()
                self.send_irq_edges(conn)
            return True
        self.log({"event": "error", "reason": "bad_type",
                  "type": msg_type})
        return False

    def serve(self):
        if len(self.socket_path) >= 108:
            raise ValueError("socket path too long")
        if self.log_path:
            self.log_file = open(self.log_path, "w", encoding="utf-8")
        try:
            if os.path.exists(self.socket_path):
                os.unlink(self.socket_path)
            listen_fd = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listen_fd.bind(self.socket_path)
            listen_fd.listen(1)
            listen_fd.settimeout(0.2)
            self.log({"event": "listen", "socket": self.socket_path,
                      "hz": self.hz})
            conn = None
            try:
                while not self.stop and conn is None:
                    try:
                        conn, _ = listen_fd.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        if self.stop:
                            break
                        raise
            finally:
                listen_fd.close()
            if conn is None:
                return 0
            conn.settimeout(0.2)
            self.log({"event": "accept"})
            try:
                while not self.stop:
                    hdr = self.recv_exact(conn, RP_WIRE_HEADER_SIZE)
                    if hdr is None:
                        break
                    magic = _u32(hdr, 0)
                    msg_type = _u16(hdr, 4)
                    flags = _u16(hdr, 6)
                    seq = _u32(hdr, 8)
                    length = _u32(hdr, 12)
                    if magic != RP_WIRE_MAGIC or flags != 0 or \
                            length > RP_WIRE_MAX_PAYLOAD:
                        self.log({"event": "error", "reason": "bad_header"})
                        break
                    payload = b""
                    if length:
                        payload = self.recv_exact(conn, length)
                        if payload is None:
                            break
                    if not self.handle_frame(conn, msg_type, seq, payload):
                        break
            finally:
                try:
                    conn.close()
                except OSError:
                    pass
            self.log({"event": "close"})
            return 0
        finally:
            if self.log_file:
                self.log_file.close()
                self.log_file = None
            try:
                if os.path.exists(self.socket_path):
                    os.unlink(self.socket_path)
            except OSError:
                pass


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Register-backed Remote-Port stub peer (SVD regs.json)")
    ap.add_argument("--socket", required=True, help="Unix socket path")
    ap.add_argument("--regs", required=True, help="regs.json from svd2vecu.py")
    ap.add_argument("--behavior", help="behavior TOML (docs/behavior_spec.md)")
    ap.add_argument("--bound", choices=("min", "mid", "max"), default="min",
                    help="bounded delay selection for ranged delay_cycles")
    ap.add_argument("--log", help="JSONL access log path")
    ap.add_argument("--hz", type=int, default=100000000,
                    help="advertised peer clock in Hz")
    ap.add_argument("--wo-read", choices=("zero", "error"), default="zero",
                    help="what reads of write-only registers return")
    args = ap.parse_args(argv)

    try:
        model = load_model(args.regs, wo_read=args.wo_read)
        engine = None
        if args.behavior:
            engine = BehaviorEngine(model, args.behavior, bound=args.bound)
    except (OSError, ValueError, json.JSONDecodeError, BehaviorError) as e:
        print(f"svd_stub_peer: error: {e}", file=sys.stderr)
        return 1
    server = StubPeerServer(model, args.socket, log_path=args.log,
                            hz=args.hz, engine=engine)

    def on_signal(sig, frame):
        server.stop = True

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    if hasattr(signal, "SIGPIPE"):
        signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    try:
        return server.serve()
    except (OSError, ValueError, BehaviorError) as e:
        print(f"svd_stub_peer: error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
