#!/usr/bin/env python3
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
"""Convert a CMSIS-SVD description and a small board TOML into openvecu files.

Outputs (all deterministic for the same inputs):
  chip.toml   declarative chip manifest with source hash and register metadata
  chip.cfg    flat, strict key=value file consumed by hw/riscv/openvecu_generic.c
  regs.json   compact register table for scripts/svd_stub_peer.py
  soc.toml    timing overlay skeleton (extends the board core model)

By default every <description> element from the SVD is stripped from every
output. Pass --keep-descriptions only for an SVD whose prose you are allowed
to redistribute. The script uses only the Python standard library.
"""
import argparse
import hashlib
import json
import os
import re
import sys
import tomllib
import xml.etree.ElementTree as ET

GENERATOR = "scripts/svd2vecu.py"
SCHEMA_CHIP = "openvecu.chip.v1"
SCHEMA_REGS = "openvecu.regs.v1"

ACCESS_TYPES = {
    "read-only",
    "write-only",
    "read-write",
    "writeOnce",
    "read-writeOnce",
}
MODIFIED_TYPES = {"modify", "oneToClear"}
MEMORY_KINDS = {"ram", "rom", "flash"}
PERIPH_KINDS = {"rp_proxy", "stub"}
NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
INT_RE = re.compile(r"^(0[xX][0-9a-fA-F]+|[0-9]+)$")
HZ_RE = re.compile(r"^([0-9]+)\s*([kmg]?)(?:hz)?$", re.IGNORECASE)
PLIC_APERTURE = 0x200000 + 2 * 0x1000
RP_WINDOW_SIZE = 0x1000


class ConversionError(Exception):
    pass


def fail(msg):
    raise ConversionError(msg)


def parse_uint(value, where):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        fail(f"{where}: expected unsigned integer, got {value!r}")
    if isinstance(value, int):
        if value < 0:
            fail(f"{where}: negative value {value}")
        return value
    text = value.strip()
    if not INT_RE.fullmatch(text):
        fail(f"{where}: invalid unsigned integer {value!r}")
    return int(text, 0)


def parse_hz(value, where):
    if isinstance(value, bool):
        fail(f"{where}: invalid hz value {value!r}")
    if isinstance(value, int):
        if value <= 0:
            fail(f"{where}: hz must be positive")
        return value
    if not isinstance(value, str):
        fail(f"{where}: hz must be a string like '100m' or an integer")
    m = HZ_RE.fullmatch(value.strip())
    if not m:
        fail(f"{where}: invalid hz value {value!r} (use e.g. '100m')")
    num = int(m.group(1))
    mult = {"": 1, "k": 1000, "m": 1000 * 1000, "g": 1000 * 1000 * 1000}[
        m.group(2).lower()
    ]
    hz = num * mult
    if hz <= 0:
        fail(f"{where}: hz must be positive")
    return hz


def toml_str(text):
    return json.dumps(str(text), ensure_ascii=False)


def toml_key(text):
    if re.fullmatch(r"[A-Za-z0-9_-]+", text):
        return text
    return toml_str(text)


def xml_local(tag):
    return tag.rsplit("}", 1)[-1]


def xml_text(elem, name, where, required=False, default=None):
    node = None
    for child in elem:
        if xml_local(child.tag) == name:
            node = child
            break
    if node is None or node.text is None:
        if required:
            fail(f"{where}: missing <{name}>")
        return default
    text = node.text.strip()
    if not text:
        if required:
            fail(f"{where}: empty <{name}>")
        return default
    return text


def xml_elem(elem, name):
    for child in elem:
        if xml_local(child.tag) == name:
            return child
    return None


def xml_children(elem, name):
    return [c for c in elem if xml_local(c.tag) == name]


def check_unsupported_xml(root):
    for elem in root.iter():
        tag = xml_local(elem.tag)
        if "derivedFrom" in elem.attrib:
            name = xml_text(elem, "name", tag, default="<unnamed>")
            fail(
                f"SVD {tag} '{name}': derivedFrom is not supported; "
                "expand the derived definition in the SVD"
            )
        if tag in ("cluster", "dim"):
            fail(f"SVD: <{tag}> elements are not supported by svd2vecu")


def load_board(path):
    try:
        with open(path, "rb") as f:
            board = tomllib.load(f)
    except OSError as e:
        fail(f"cannot read board file {path}: {e}")
    except tomllib.TOMLDecodeError as e:
        fail(f"{path}: invalid TOML: {e}")

    allowed = {
        "name", "arch", "cpu", "core_model", "hz", "license",
        "rp_proxy", "stub", "plic", "memory",
        "resetvec_base", "test_base", "uart_base", "uart_size", "uart_irq",
    }
    extra = set(board) - allowed
    if extra:
        fail(f"{path}: unknown board key(s): {sorted(extra)}")

    for key in ("name", "arch", "cpu", "core_model", "hz",
                "rp_proxy", "stub", "plic", "memory"):
        if key not in board:
            fail(f"{path}: missing required key '{key}'")

    def tok(key):
        value = board[key]
        if not isinstance(value, str) or not TOKEN_RE.fullmatch(value):
            fail(f"{path}: '{key}' must match {TOKEN_RE.pattern}")
        return value

    name = tok("name")
    arch = tok("arch")
    if arch not in ("riscv32", "riscv64"):
        fail(f"{path}: arch must be 'riscv32' or 'riscv64'")
    cpu = tok("cpu")
    core_model = board["core_model"]
    if not isinstance(core_model, str) or not core_model.strip():
        fail(f"{path}: core_model must be a non-empty path string")
    hz_raw = board["hz"]
    hz = parse_hz(hz_raw, f"{path}: hz")
    if hz > 10**12:
        fail(f"{path}: hz is unreasonably large")
    license_label = board.get("license", "unspecified")
    if not isinstance(license_label, str) or not license_label.strip():
        fail(f"{path}: license must be a non-empty string")
    license_label = license_label.strip()

    def str_list(key):
        value = board[key]
        if not isinstance(value, list) or \
                any(not isinstance(v, str) for v in value):
            fail(f"{path}: '{key}' must be an array of strings")
        if len(set(value)) != len(value):
            fail(f"{path}: '{key}' contains duplicates")
        return list(value)

    rp_list = str_list("rp_proxy")
    stub_list = str_list("stub")

    plic = board["plic"]
    if not isinstance(plic, dict):
        fail(f"{path}: [plic] must be a table")
    if set(plic) - {"base", "num_sources"}:
        fail(f"{path}: unknown [plic] key(s): "
             f"{sorted(set(plic) - {'base', 'num_sources'})}")
    for key in ("base", "num_sources"):
        if key not in plic:
            fail(f"{path}: missing [plic].{key}")
    plic_base = parse_uint(plic["base"], f"{path}: plic.base")
    plic_sources = parse_uint(plic["num_sources"], f"{path}: plic.num_sources")
    if plic_base % 0x1000:
        fail(f"{path}: plic.base must be 4 KiB aligned")
    if not (1 <= plic_sources <= 1023):
        fail(f"{path}: plic.num_sources must be between 1 and 1023")

    addr_limit = (1 << 32) if arch == "riscv32" else (1 << 64)

    def fixed(key, default):
        value = parse_uint(board.get(key, default), f"{path}: {key}")
        if value >= addr_limit:
            fail(f"{path}: {key} is outside the {arch} address space")
        return value

    resetvec_base = fixed("resetvec_base", 0x1000)
    test_base = fixed("test_base", 0x100000)
    uart_base = fixed("uart_base", 0x10000000)
    uart_size = fixed("uart_size", 0x100)
    uart_irq = fixed("uart_irq", 10)
    if resetvec_base % 0x1000:
        fail(f"{path}: resetvec_base must be 4 KiB aligned")
    if test_base % 0x1000:
        fail(f"{path}: test_base must be 4 KiB aligned")
    if uart_base % 4:
        fail(f"{path}: uart_base must be 4-byte aligned")
    if uart_size == 0:
        fail(f"{path}: uart_size must be positive")
    if uart_irq >= plic_sources:
        fail(f"{path}: uart_irq {uart_irq} must be < plic.num_sources "
             f"{plic_sources}")

    memories = board["memory"]
    if not isinstance(memories, list) or not memories:
        fail(f"{path}: memory must be a non-empty array of tables")
    parsed_memories = []
    seen_names = set()
    for i, mem in enumerate(memories):
        where = f"{path}: memory[{i}]"
        if not isinstance(mem, dict):
            fail(f"{where}: must be a table")
        extra = set(mem) - {
            "name", "kind", "base", "size", "width_bits", "fetch_ws", "data_ws",
        }
        if extra:
            fail(f"{where}: unknown key(s): {sorted(extra)}")
        for key in ("name", "base", "size"):
            if key not in mem:
                fail(f"{where}: missing '{key}'")
        mname = mem["name"]
        if not isinstance(mname, str) or not NAME_RE.fullmatch(mname):
            fail(f"{where}: name must match {NAME_RE.pattern}")
        if mname in seen_names:
            fail(f"{where}: duplicate memory name '{mname}'")
        seen_names.add(mname)
        kind = mem.get("kind", "ram")
        if kind not in MEMORY_KINDS:
            fail(f"{where}: kind must be one of {sorted(MEMORY_KINDS)}")
        base = parse_uint(mem["base"], f"{where}.base")
        size = parse_uint(mem["size"], f"{where}.size")
        if size == 0:
            fail(f"{where}: size must be positive")
        if base % 0x1000 or size % 0x1000:
            fail(f"{where}: base and size must be 4 KiB aligned")
        if base + size > addr_limit:
            fail(f"{where}: region exceeds the {arch} address space")
        width = parse_uint(mem.get("width_bits", 32), f"{where}.width_bits")
        if width not in (8, 16, 32, 64):
            fail(f"{where}: width_bits must be 8, 16, 32 or 64")
        fetch_ws = parse_uint(mem.get("fetch_ws", 0), f"{where}.fetch_ws")
        data_ws = parse_uint(mem.get("data_ws", 0), f"{where}.data_ws")
        parsed_memories.append({
            "name": mname,
            "kind": kind,
            "base": base,
            "size": size,
            "width_bits": width,
            "fetch_ws": fetch_ws,
            "data_ws": data_ws,
        })
    if not any(m["kind"] == "ram" for m in parsed_memories):
        fail(f"{path}: at least one memory region must have kind = 'ram'")

    board_dir = os.path.dirname(os.path.abspath(path))
    candidates = []
    if os.path.isabs(core_model):
        candidates.append(core_model)
    else:
        candidates.append(os.path.join(os.getcwd(), core_model))
        candidates.append(os.path.join(board_dir, core_model))
    core_abs = None
    for cand in candidates:
        if os.path.isfile(cand):
            core_abs = os.path.abspath(cand)
            break
    if core_abs is None:
        fail(f"{path}: core_model '{core_model}' was not found")

    return {
        "name": name,
        "arch": arch,
        "cpu": cpu,
        "core_model": core_model,
        "core_abs": core_abs,
        "hz_raw": hz_raw if isinstance(hz_raw, str) else str(hz_raw),
        "hz": hz,
        "license": license_label,
        "rp_proxy": rp_list,
        "stub": stub_list,
        "plic_base": plic_base,
        "plic_sources": plic_sources,
        "resetvec_base": resetvec_base,
        "test_base": test_base,
        "uart_base": uart_base,
        "uart_size": uart_size,
        "uart_irq": uart_irq,
        "memory": parsed_memories,
        "addr_limit": addr_limit,
    }


def parse_access(value, where):
    if value not in ACCESS_TYPES:
        fail(f"{where}: unsupported access '{value}' "
             f"(expected one of {sorted(ACCESS_TYPES)})")
    return value


def parse_modified(value, where):
    if value not in MODIFIED_TYPES:
        fail(f"{where}: unsupported modifiedWriteValues '{value}' "
             f"(expected one of {sorted(MODIFIED_TYPES)})")
    return value


def parse_field(elem, reg_elem, where, reg_bits, reg_access, reg_modified,
                default_access, keep_desc):
    name = xml_text(elem, "name", where, required=True)
    if not NAME_RE.fullmatch(name):
        fail(f"{where}: invalid field name '{name}'")
    fwhere = f"{where}.{name}"
    access = parse_access(
        xml_text(elem, "access", fwhere, default=reg_access), fwhere)
    modified = parse_modified(
        xml_text(elem, "modifiedWriteValues", fwhere, default=reg_modified),
        fwhere)
    offset_text = xml_text(elem, "bitOffset", fwhere)
    width_text = xml_text(elem, "bitWidth", fwhere)
    if offset_text is not None or width_text is not None:
        if offset_text is None or width_text is None:
            fail(f"{fwhere}: specify both <bitOffset> and <bitWidth>")
        bit_offset = parse_uint(offset_text, f"{fwhere}: bitOffset")
        bit_width = parse_uint(width_text, f"{fwhere}: bitWidth")
    else:
        lsb = xml_text(elem, "lsb", fwhere)
        msb = xml_text(elem, "msb", fwhere)
        if lsb is None or msb is None:
            fail(f"{fwhere}: needs <bitOffset>/<bitWidth> or <lsb>/<msb>")
        lsb_i = parse_uint(lsb, f"{fwhere}: lsb")
        msb_i = parse_uint(msb, f"{fwhere}: msb")
        if msb_i < lsb_i:
            fail(f"{fwhere}: msb {msb_i} is below lsb {lsb_i}")
        bit_offset = lsb_i
        bit_width = msb_i - lsb_i + 1
    if bit_width == 0:
        fail(f"{fwhere}: bitWidth must be positive")
    if bit_offset + bit_width > reg_bits:
        fail(f"{fwhere}: field bits [{bit_offset + bit_width - 1}:{bit_offset}] "
             f"exceed the {reg_bits}-bit register")
    reset_text = xml_text(elem, "resetValue", fwhere)
    field_reset = None
    if reset_text is not None:
        field_reset = parse_uint(reset_text, f"{fwhere}: resetValue")
        if field_reset >= (1 << bit_width):
            fail(f"{fwhere}: resetValue 0x{field_reset:x} does not fit in "
                 f"{bit_width} bits")
    desc = xml_text(elem, "description", fwhere, default="") \
        if keep_desc else None
    return {
        "name": name,
        "bit_offset": bit_offset,
        "bit_width": bit_width,
        "access": access,
        "modified_write_values": modified,
        "field_reset_value": field_reset,
        "description": desc,
    }


def compute_register_masks(fields, reg_bits):
    write_mask = 0
    read_mask = 0
    w1c_mask = 0
    write_once_mask = 0
    wo_mask = 0
    for f in fields:
        mask = ((1 << f["bit_width"]) - 1) << f["bit_offset"]
        access = f["access"]
        readable = access != "write-only"
        writable = access != "read-only"
        if readable:
            read_mask |= mask
        else:
            wo_mask |= mask
        if writable:
            write_mask |= mask
            if f["modified_write_values"] == "oneToClear":
                w1c_mask |= mask
            if access in ("writeOnce", "read-writeOnce"):
                write_once_mask |= mask
    if write_mask == 0:
        agg_access = "read-only"
    elif read_mask == 0:
        agg_access = "write-only"
    elif write_once_mask == write_mask:
        agg_access = "write-once"
    else:
        agg_access = "read-write"
    return {
        "write_mask": write_mask,
        "read_mask": read_mask,
        "w1c_mask": w1c_mask,
        "write_once_mask": write_once_mask,
        "wo_mask": wo_mask,
        "access": agg_access,
        "modified_write_values": "oneToClear" if w1c_mask else "modify",
    }


def parse_svd(path, board, keep_desc):
    try:
        tree = ET.parse(path)
    except OSError as e:
        fail(f"cannot read SVD {path}: {e}")
    except ET.ParseError as e:
        fail(f"{path}: invalid XML: {e}")
    root = tree.getroot()
    if xml_local(root.tag) != "device":
        fail(f"{path}: root element must be <device>")
    check_unsupported_xml(root)

    aub_text = xml_text(root, "addressUnitBits", path, default="8")
    if parse_uint(aub_text, f"{path}: addressUnitBits") != 8:
        fail(f"{path}: only addressUnitBits = 8 is supported")
    width_text = xml_text(root, "width", path, default="32")
    device_bits = parse_uint(width_text, f"{path}: width")
    if device_bits not in (8, 16, 32):
        fail(f"{path}: unsupported device width {device_bits} "
             "(only 8/16/32-bit registers are supported)")
    default_access = parse_access(
        xml_text(root, "access", path, default="read-write"), path)

    periphs_elem = xml_elem(root, "peripherals")
    if periphs_elem is None:
        fail(f"{path}: missing <peripherals>")

    peripherals = []
    seen_periph = set()
    for pe in xml_children(periphs_elem, "peripheral"):
        pname = xml_text(pe, "name", path, required=True)
        if not NAME_RE.fullmatch(pname):
            fail(f"{path}: invalid peripheral name '{pname}'")
        if pname in seen_periph:
            fail(f"{path}: duplicate peripheral '{pname}'")
        seen_periph.add(pname)
        pwhere = f"{path}: peripheral '{pname}'"
        base_text = xml_text(pe, "baseAddress", pwhere)
        if base_text is None:
            fail(f"{pwhere}: missing <baseAddress>")
        base = parse_uint(base_text, f"{pwhere}: baseAddress")
        if base >= board["addr_limit"]:
            fail(f"{pwhere}: baseAddress outside {board['arch']} address space")
        p_access = parse_access(
            xml_text(pe, "access", pwhere, default=default_access), pwhere)
        p_modified = parse_modified(
            xml_text(pe, "modifiedWriteValues", pwhere, default="modify"),
            pwhere)

        interrupts = []
        for ie in xml_children(pe, "interrupt"):
            iname = xml_text(ie, "name", pwhere, default=f"{pname}_IRQ")
            ival_text = xml_text(ie, "value", f"{pwhere}.interrupt")
            if ival_text is None:
                fail(f"{pwhere}: <interrupt> missing <value>")
            ival = parse_uint(ival_text, f"{pwhere}.interrupt.value")
            if ival >= board["plic_sources"]:
                fail(f"{pwhere}: interrupt value {ival} must be < "
                     f"plic.num_sources {board['plic_sources']}")
            interrupts.append({"name": iname, "value": ival})

        addr_block = xml_elem(pe, "addressBlock")
        block_size = None
        if addr_block is not None:
            offset_text = xml_text(addr_block, "offset", pwhere, default="0")
            if parse_uint(offset_text, f"{pwhere}: addressBlock.offset") != 0:
                fail(f"{pwhere}: addressBlock offset other than 0 is not "
                     "supported")
            size_text = xml_text(addr_block, "size", f"{pwhere}.addressBlock")
            if size_text is None:
                fail(f"{pwhere}: addressBlock missing <size>")
            block_size = parse_uint(size_text, f"{pwhere}: addressBlock.size")
            if block_size == 0:
                fail(f"{pwhere}: addressBlock size must be positive")
            if base + block_size > board["addr_limit"]:
                fail(f"{pwhere}: addressBlock exceeds address space")

        regs_elem = xml_elem(pe, "registers")
        if regs_elem is None:
            fail(f"{pwhere}: missing <registers>")
        registers = []
        seen_regs = set()
        for re_elem in xml_children(regs_elem, "register"):
            rname = xml_text(re_elem, "name", pwhere, required=True)
            if not NAME_RE.fullmatch(rname):
                fail(f"{pwhere}: invalid register name '{rname}'")
            rwhere = f"{pwhere}.{rname}"
            if rname in seen_regs:
                fail(f"{pwhere}: duplicate register '{rname}'")
            seen_regs.add(rname)
            off_text = xml_text(re_elem, "addressOffset", rwhere)
            if off_text is None:
                fail(f"{rwhere}: missing <addressOffset>")
            offset = parse_uint(off_text, f"{rwhere}: addressOffset")
            rbits = parse_uint(
                xml_text(re_elem, "size", rwhere, default=str(device_bits)),
                f"{rwhere}: size")
            if rbits not in (8, 16, 32):
                fail(f"{rwhere}: unsupported register width {rbits} "
                     "(only 8/16/32 bits are supported)")
            rbytes = rbits // 8
            if offset % rbytes:
                fail(f"{rwhere}: addressOffset 0x{offset:x} is not aligned to "
                     f"{rbytes} bytes")
            r_access = parse_access(
                xml_text(re_elem, "access", rwhere, default=p_access), rwhere)
            r_modified = parse_modified(
                xml_text(re_elem, "modifiedWriteValues", rwhere,
                         default=p_modified), rwhere)
            reset_value = parse_uint(
                xml_text(re_elem, "resetValue", rwhere, default="0"),
                f"{rwhere}: resetValue")
            if reset_value >= (1 << rbits):
                fail(f"{rwhere}: resetValue 0x{reset_value:x} does not fit in "
                     f"{rbits} bits")
            fields_elem = xml_elem(re_elem, "fields")
            fields = []
            if fields_elem is not None:
                seen_fields = set()
                used_bits = 0
                for fe in xml_children(fields_elem, "field"):
                    f = parse_field(fe, re_elem, rwhere, rbits, r_access,
                                    r_modified, p_access, keep_desc)
                    if f["name"] in seen_fields:
                        fail(f"{rwhere}: duplicate field '{f['name']}'")
                    seen_fields.add(f["name"])
                    mask = ((1 << f["bit_width"]) - 1) << f["bit_offset"]
                    if used_bits & mask:
                        fail(f"{rwhere}: field '{f['name']}' overlaps another "
                             "field")
                    used_bits |= mask
                    fields.append(f)
            if not fields:
                fields.append({
                    "name": rname,
                    "bit_offset": 0,
                    "bit_width": rbits,
                    "access": r_access,
                    "modified_write_values": r_modified,
                    "field_reset_value": None,
                    "description": (xml_text(re_elem, "description", rwhere,
                                             default="")
                                    if keep_desc else None),
                })
            # Overlay any explicit field reset values and derive field resets.
            final_reset = reset_value
            for f in fields:
                mask = ((1 << f["bit_width"]) - 1) << f["bit_offset"]
                if f["field_reset_value"] is not None:
                    final_reset = (final_reset & ~mask) | (
                        f["field_reset_value"] << f["bit_offset"])
            if final_reset >= (1 << rbits):
                fail(f"{rwhere}: combined resetValue exceeds register width")
            for f in fields:
                f["reset_value"] = (
                    final_reset >> f["bit_offset"]) & (
                        (1 << f["bit_width"]) - 1)
            masks = compute_register_masks(fields, rbits)
            # Drop internal field_reset_value key from final metadata.
            for f in fields:
                del f["field_reset_value"]
            desc = xml_text(re_elem, "description", rwhere, default="") \
                if keep_desc else None
            registers.append({
                "name": rname,
                "offset": offset,
                "size_bits": rbits,
                "size": rbytes,
                "access": masks["access"],
                "modified_write_values": masks["modified_write_values"],
                "reset_value": final_reset,
                "write_mask": masks["write_mask"],
                "read_mask": masks["read_mask"],
                "w1c_mask": masks["w1c_mask"],
                "write_once_mask": masks["write_once_mask"],
                "wo_mask": masks["wo_mask"],
                "fields": fields,
                "description": desc,
            })

        registers.sort(key=lambda r: (r["offset"], r["name"]))
        for i, reg in enumerate(registers):
            end = reg["offset"] + reg["size"]
            if i + 1 < len(registers):
                nxt = registers[i + 1]
                if end > nxt["offset"]:
                    fail(f"{pwhere}: register '{reg['name']}' overlaps "
                         f"'{nxt['name']}'")
        max_end = max(r["offset"] + r["size"] for r in registers)
        if block_size is None:
            block_size = max_end
        elif max_end > block_size:
            fail(f"{pwhere}: register map ends at 0x{max_end:x}, beyond "
                 f"addressBlock size 0x{block_size:x}")
        if base + block_size > board["addr_limit"]:
            fail(f"{pwhere}: peripheral exceeds address space")
        desc = xml_text(pe, "description", pwhere, default="") \
            if keep_desc else None
        peripherals.append({
            "name": pname,
            "base": base,
            "size": block_size,
            "registers": registers,
            "interrupts": interrupts,
            "description": desc,
        })

    peripherals.sort(key=lambda p: (p["base"], p["name"]))
    return peripherals


def check_overlap(intervals, what):
    ordered = sorted(intervals, key=lambda x: (x[0], x[1], x[2]))
    for i in range(1, len(ordered)):
        p_start, p_end, p_name = ordered[i - 1]
        c_start, c_end, c_name = ordered[i]
        if c_start < p_end:
            fail(f"overlapping {what}: {p_name} "
                 f"[0x{p_start:x}, 0x{p_end:x}) and {c_name} "
                 f"[0x{c_start:x}, 0x{c_end:x})")


def analyze_regions(board, peripherals):
    names = {p["name"] for p in peripherals}
    rp_names = board["rp_proxy"]
    stub_names = board["stub"]
    for n in rp_names + stub_names:
        if n not in names:
            fail(f"board peripheral list refers to unknown SVD peripheral '{n}'")
    overlap = set(rp_names) & set(stub_names)
    if overlap:
        fail(f"peripheral(s) listed in both rp_proxy and stub: {sorted(overlap)}")
    missing = names - set(rp_names) - set(stub_names)
    if missing:
        fail(f"SVD peripheral(s) not classified by board: {sorted(missing)}")
    for p in peripherals:
        p["kind"] = "rp_proxy" if p["name"] in rp_names else "stub"
        p["irq"] = p["interrupts"][0]["value"] if p["interrupts"] else 0
        p["irq_name"] = p["interrupts"][0]["name"] if p["interrupts"] else None

    rp_periphs = [p for p in peripherals if p["kind"] == "rp_proxy"]
    if rp_periphs:
        window_base = min(p["base"] for p in rp_periphs) & ~(RP_WINDOW_SIZE - 1)
        window_end = max(p["base"] + p["size"] for p in rp_periphs)
        if window_end > window_base + RP_WINDOW_SIZE:
            fail(
                "rp_proxy peripherals span more than one 4 KiB rp_proxy window "
                f"(0x{window_base:x}..0x{window_end:x}); keep RP-class "
                "peripherals inside one 4 KiB window"
            )
        irqs = {iv["value"] for p in rp_periphs for iv in p["interrupts"]}
        if not irqs:
            fail("rp_proxy peripheral(s) declare no <interrupt>; the rp_proxy "
                 "device needs one PLIC source")
        if len(irqs) != 1:
            fail(f"rp_proxy peripherals declare multiple interrupts {sorted(irqs)}; "
                 "the single rp_proxy window has one IRQ line")
        rp_irq = next(iter(irqs))
        if rp_irq >= board["plic_sources"]:
            fail(f"rp_proxy IRQ {rp_irq} must be < plic.num_sources "
                 f"{board['plic_sources']}")
    else:
        window_base = 0
        window_end = 0
        rp_irq = 0

    # Intervals that must not overlap each other.
    memories = [(m["base"], m["base"] + m["size"], f"memory '{m['name']}'")
                for m in board["memory"]]
    fixed = [
        (board["plic_base"], board["plic_base"] + PLIC_APERTURE, "PLIC"),
        (board["resetvec_base"], board["resetvec_base"] + 0x1000,
         "reset-vector ROM"),
        (board["test_base"], board["test_base"] + 0x1000, "sifive_test"),
        (board["uart_base"], board["uart_base"] + board["uart_size"], "UART"),
    ]
    stub_ranges = [(p["base"], p["base"] + p["size"],
                    f"stub peripheral '{p['name']}'")
                   for p in peripherals if p["kind"] == "stub"]
    rp_window = []
    if rp_periphs:
        rp_window = [(window_base, window_base + RP_WINDOW_SIZE,
                      "rp_proxy window")]
    check_overlap(memories + fixed, "memory/fixed regions")
    check_overlap(memories + fixed + stub_ranges + rp_window,
                  "mapped regions")
    all_periph = [(p["base"], p["base"] + p["size"],
                   f"peripheral '{p['name']}'") for p in peripherals]
    check_overlap(all_periph, "peripheral regions")
    check_overlap(memories + fixed + all_periph, "memory/peripheral regions")
    for p in rp_periphs:
        if p["base"] < window_base or p["base"] + p["size"] > window_end:
            fail(f"rp_proxy peripheral '{p['name']}' is outside its window")

    return {
        "rp_window_base": window_base,
        "rp_window_size": RP_WINDOW_SIZE if rp_periphs else 0,
        "rp_irq": rp_irq,
    }


def make_regs_json(board, peripherals, analysis, svd_path, sha256):
    window_base = analysis["rp_window_base"]
    window_size = analysis["rp_window_size"]
    out_periphs = []
    for p in peripherals:
        regs_out = []
        for r in p["registers"]:
            addr = p["base"] + r["offset"]
            off_win = addr - window_base \
                if window_size and window_base <= addr < window_base + window_size \
                else None
            field_objs = []
            for field in r["fields"]:
                fobj = {
                    "name": field["name"],
                    "bit_offset": field["bit_offset"],
                    "bit_width": field["bit_width"],
                    "access": field["access"],
                    "modified_write_values": field["modified_write_values"],
                    "reset_value": field["reset_value"],
                }
                if field.get("description") is not None:
                    fobj["description"] = field["description"]
                field_objs.append(fobj)
            reg_obj = {
                "name": r["name"],
                "offset": r["offset"],
                "address": addr,
                "size": r["size"],
                "size_bits": r["size_bits"],
                "access": r["access"],
                "modified_write_values": r["modified_write_values"],
                "reset_value": r["reset_value"],
                "write_mask": r["write_mask"],
                "read_mask": r["read_mask"],
                "w1c_mask": r["w1c_mask"],
                "write_once_mask": r["write_once_mask"],
                "wo_mask": r["wo_mask"],
                "offset_in_window": off_win,
                "fields": field_objs,
            }
            if r.get("description") is not None:
                reg_obj["description"] = r["description"]
            regs_out.append(reg_obj)
        pobj = {
            "name": p["name"],
            "base": p["base"],
            "size": p["size"],
            "kind": p["kind"],
            "irq": p["irq"],
            "irq_name": p["irq_name"],
            "offset_in_window": p["base"] - window_base
            if window_size and window_base <= p["base"] < window_base + window_size
            else None,
            "registers": regs_out,
        }
        if p.get("description") is not None:
            pobj["description"] = p["description"]
        out_periphs.append(pobj)
    obj = {
        "schema": SCHEMA_REGS,
        "generator": GENERATOR,
        "source": os.path.basename(svd_path),
        "source_sha256": sha256,
        "descriptions": "kept" if any(
            "description" in p for p in out_periphs) else "stripped",
        "window": {
            "base": window_base,
            "size": window_size,
        } if window_size else None,
        "peripherals": out_periphs,
    }
    return obj


def write_chip_toml(path, board, peripherals, analysis, svd_path, sha256,
                    keep_desc):
    lines = [
        "# Copyright (c) 2026 jrvrc",
        "# SPDX-License-Identifier: Apache-2.0",
        "# Generated by scripts/svd2vecu.py; do not edit by hand.",
        f'schema = "{SCHEMA_CHIP}"',
        f'generator = "{GENERATOR}"',
        f"name = {toml_str(board['name'])}",
        f"arch = {toml_str(board['arch'])}",
        f"cpu = {toml_str(board['cpu'])}",
        f"core_model = {toml_str(board['core_model'])}",
        f"hz = {toml_str(board['hz_raw'])}",
        f"hz_hz = {board['hz']}",
        f"license = {toml_str(board['license'])}",
        f"svd_source = {toml_str(os.path.basename(svd_path))}",
        f'svd_sha256 = "{sha256}"',
        f'descriptions = "{"kept" if keep_desc else "stripped"}"',
        "",
        "[soc]",
        f"plic_base = 0x{board['plic_base']:08x}",
        f"plic_num_sources = {board['plic_sources']}",
        f"resetvec_base = 0x{board['resetvec_base']:08x}",
        f"test_base = 0x{board['test_base']:08x}",
        f"uart_base = 0x{board['uart_base']:08x}",
        f"uart_size = 0x{board['uart_size']:08x}",
        f"uart_irq = {board['uart_irq']}",
        f"rp_proxy_base = 0x{analysis['rp_window_base']:08x}",
        f"rp_proxy_size = 0x{analysis['rp_window_size']:08x}",
        f"rp_proxy_irq = {analysis['rp_irq']}",
    ]
    for m in sorted(board["memory"], key=lambda x: (x["base"], x["name"])):
        lines += [
            "",
            "[[memory]]",
            f"name = {toml_str(m['name'])}",
            f"kind = {toml_str(m['kind'])}",
            f"base = 0x{m['base']:08x}",
            f"size = 0x{m['size']:08x}",
            f"width_bits = {m['width_bits']}",
            f"fetch_ws = {m['fetch_ws']}",
            f"data_ws = {m['data_ws']}",
        ]
    for p in peripherals:
        lines += [
            "",
            "[[peripheral]]",
            f"name = {toml_str(p['name'])}",
            f"base = 0x{p['base']:08x}",
            f"size = 0x{p['size']:08x}",
            f"kind = {toml_str(p['kind'])}",
            f"irq = {p['irq']}",
        ]
        if p["irq_name"] is not None:
            lines.append(f"irq_name = {toml_str(p['irq_name'])}")
        if p.get("description") is not None:
            lines.append(f"description = {toml_str(p['description'])}")
        for iv in p["interrupts"]:
            lines += [
                "",
                "[[peripheral.interrupt]]",
                f"name = {toml_str(iv['name'])}",
                f"value = {iv['value']}",
            ]
        for r in p["registers"]:
            lines += [
                "",
                "[[peripheral.register]]",
                f"name = {toml_str(r['name'])}",
                f"offset = 0x{r['offset']:08x}",
                f"size = {r['size_bits']}",
                f"access = {toml_str(r['access'])}",
                f"modified_write_values = {toml_str(r['modified_write_values'])}",
                f"reset_value = 0x{r['reset_value']:08x}",
                f"write_mask = 0x{r['write_mask']:08x}",
                f"read_mask = 0x{r['read_mask']:08x}",
                f"w1c_mask = 0x{r['w1c_mask']:08x}",
                f"write_once_mask = 0x{r['write_once_mask']:08x}",
                f"wo_mask = 0x{r['wo_mask']:08x}",
            ]
            if r.get("description") is not None:
                lines.append(f"description = {toml_str(r['description'])}")
            for f in r["fields"]:
                lines += [
                    "",
                    "[[peripheral.register.field]]",
                    f"name = {toml_str(f['name'])}",
                    f"bit_offset = {f['bit_offset']}",
                    f"bit_width = {f['bit_width']}",
                    f"access = {toml_str(f['access'])}",
                    "modified_write_values = "
                    f"{toml_str(f['modified_write_values'])}",
                    f"reset_value = 0x{f['reset_value']:08x}",
                ]
                if f.get("description") is not None:
                    lines.append(
                        f"description = {toml_str(f['description'])}")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")


def write_chip_cfg(path, board, peripherals, analysis):
    def hx(v):
        return f"0x{v:08x}"

    def tok(v):
        if not TOKEN_RE.fullmatch(v):
            fail(f"value '{v}' is not safe for chip.cfg")
        return v

    lines = [
        "# openvecu chip.cfg v1 (generated by scripts/svd2vecu.py)",
        "version=1",
        f"name={tok(board['name'])}",
        f"arch={tok(board['arch'])}",
        f"cpu={tok(board['cpu'])}",
        f"hz={board['hz']}",
        f"plic.base={hx(board['plic_base'])}",
        f"plic.num_sources={board['plic_sources']}",
        f"resetvec.base={hx(board['resetvec_base'])}",
        "resetvec.size=0x00001000",
        f"test.base={hx(board['test_base'])}",
        "test.size=0x00001000",
        f"uart.base={hx(board['uart_base'])}",
        f"uart.size={hx(board['uart_size'])}",
        f"uart.irq={board['uart_irq']}",
        f"rp_proxy.base={hx(analysis['rp_window_base'])}",
        f"rp_proxy.size={hx(analysis['rp_window_size'])}",
        f"rp_proxy.irq={analysis['rp_irq']}",
    ]
    memories = sorted(board["memory"], key=lambda x: (x["base"], x["name"]))
    for i, m in enumerate(memories):
        lines += [
            f"memory.{i}.name={tok(m['name'])}",
            f"memory.{i}.kind={m['kind']}",
            f"memory.{i}.base={hx(m['base'])}",
            f"memory.{i}.size={hx(m['size'])}",
        ]
    for i, p in enumerate(peripherals):
        lines += [
            f"peripheral.{i}.name={tok(p['name'])}",
            f"peripheral.{i}.kind={p['kind']}",
            f"peripheral.{i}.base={hx(p['base'])}",
            f"peripheral.{i}.size={hx(p['size'])}",
            f"peripheral.{i}.irq={p['irq']}",
        ]
    for line in lines:
        if len(line) > 200:
            fail(f"chip.cfg line exceeds 200 bytes: {line!r}")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")


def write_soc_toml(path, out_dir, board, svd_path, sha256):
    rel = os.path.relpath(board["core_abs"], os.path.abspath(out_dir))
    rel = rel.replace(os.sep, "/")
    lines = [
        "# Copyright (c) 2026 jrvrc",
        "# SPDX-License-Identifier: Apache-2.0",
        f"# Generated by scripts/svd2vecu.py from {os.path.basename(svd_path)} "
        f"(sha256 {sha256}).",
        "# Wait-state values are placeholders marked assumed = true; check them",
        "# against the target memory subsystem before relying on the timing model.",
        f"extends = {toml_str(rel)}",
    ]
    for m in sorted(board["memory"], key=lambda x: (x["base"], x["name"])):
        lines += [
            "",
            "[[memory]]",
            f"name = {toml_str(m['name'])}",
            f"base = 0x{m['base']:08x}",
            f"size = 0x{m['size']:08x}",
            f"width_bits = {m['width_bits']}",
            f"fetch_ws = {m['fetch_ws']}",
            f"data_ws = {m['data_ws']}",
            f"prefetch = {'true' if m['kind'] == 'ram' else 'false'}",
            "source = \"generated by scripts/svd2vecu.py from board.toml; "
            "wait states are assumptions\"",
            "assumed = true",
        ]
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Convert a CMSIS-SVD and board TOML into openvecu chip files")
    ap.add_argument("--svd", required=True, help="input CMSIS-SVD XML file")
    ap.add_argument("--board", required=True, help="board metadata TOML file")
    ap.add_argument("--out-dir", required=True, help="output directory")
    ap.add_argument(
        "--keep-descriptions", action="store_true",
        help="copy SVD <description> text into chip.toml/regs.json "
             "(disabled by default; only for prose you may redistribute)")
    args = ap.parse_args(argv)

    try:
        board = load_board(args.board)
        with open(args.svd, "rb") as f:
            svd_bytes = f.read()
        sha256 = hashlib.sha256(svd_bytes).hexdigest()
        peripherals = parse_svd(args.svd, board, args.keep_descriptions)
        analysis = analyze_regions(board, peripherals)
        os.makedirs(args.out_dir, exist_ok=True)
        regs = make_regs_json(board, peripherals, analysis, args.svd, sha256)
        write_chip_toml(os.path.join(args.out_dir, "chip.toml"), board,
                        peripherals, analysis, args.svd, sha256,
                        args.keep_descriptions)
        write_chip_cfg(os.path.join(args.out_dir, "chip.cfg"), board,
                       peripherals, analysis)
        with open(os.path.join(args.out_dir, "regs.json"), "w",
                  encoding="utf-8", newline="\n") as f:
            json.dump(regs, f, indent=2, sort_keys=True)
            f.write("\n")
        write_soc_toml(os.path.join(args.out_dir, "soc.toml"), args.out_dir,
                       board, args.svd, sha256)
    except ConversionError as e:
        print(f"svd2vecu: error: {e}", file=sys.stderr)
        return 1
    nregs = sum(len(p["registers"]) for p in peripherals)
    desc_note = "kept" if args.keep_descriptions else "stripped"
    print(
        f"svd2vecu: wrote chip.toml, chip.cfg, regs.json, soc.toml "
        f"({len(peripherals)} peripherals, {nregs} registers, "
        f"descriptions {desc_note})",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
