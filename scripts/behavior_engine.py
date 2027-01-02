#!/usr/bin/env python3
# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
"""Safe declarative peripheral behavior engine.

Loads a versioned behavior TOML (docs/behavior_spec.md), validates it against a
regs.json register model, evaluates strict allowlisted AST expressions (never
eval/exec) and runs a discrete-event virtual-cycle scheduler for delayed
register actions, timers, watchdogs and interrupt lines.

The engine is used by scripts/svd_stub_peer.py (Remote-Port peer) and by
scripts/verify_behavior_rtl.py (offline differential replay against RTL).
"""
import ast
import heapq
import json
import re
import tomllib

U64_MASK = (1 << 64) - 1
MAX_DELAY = 0x7FFFFFFF
MAX_EXPR_LEN = 1024
MAX_AST_NODES = 256
NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
EVENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
EXTERNAL_RE = re.compile(r"^(silkit|systemc):[A-Za-z0-9_.-]+$")
ACTION_OPS = {"set", "clear", "toggle", "copy", "write"}
TIMER_MODES = {"periodic", "oneshot", "compare"}
TOP_KEYS = {"version", "source", "assumed", "license", "peripheral"}
PERIPH_KEYS = {
    "external", "on_write", "on_read", "timer", "watchdog", "irq",
    "source", "assumed",
}
ON_WRITE_KEYS = {
    "name", "reg", "when", "actions", "delay_cycles", "source", "sources",
    "kind", "assumed",
}
ON_READ_KEYS = {
    "name", "reg", "when", "return_expr", "clear_bits", "auto_inc", "set",
    "delay_cycles", "source", "sources", "kind", "assumed",
}
TIMER_KEYS = {
    "name", "enable", "mode", "counter_reg", "counter_hi_reg", "compare_reg",
    "compare_hi_reg", "period_reg", "period", "prescaler_reg", "on_expire",
    "latch_until_compare_write", "source", "sources", "kind", "assumed",
}
WATCHDOG_KEYS = {
    "name", "enable", "timeout_reg", "kick_write", "on_expire", "source",
    "sources", "kind", "assumed",
}
IRQ_KEYS = {"line", "when", "source", "sources", "kind", "assumed"}
ACTION_KEYS = {"op", "target", "value", "delay_cycles", "source", "assumed"}
TIMER_ATTRS = {"pending", "count", "compare", "active"}
WATCHDOG_ATTRS = {"expired", "remaining", "armed"}


class BehaviorError(Exception):
    pass


def fail(msg):
    raise BehaviorError(msg)


class CompiledExpr:
    """A validated expression; only the allowlisted AST evaluator touches it."""

    __slots__ = ("text", "body", "runtime", "where")

    def __init__(self, text, body, runtime, where):
        self.text = text
        self.body = body
        self.runtime = runtime
        self.where = where

    def eval(self, env):
        return _eval_node(self.body, env, self.runtime, self.where)


def _norm(v):
    return int(v) & U64_MASK


def _validate_node(node, runtime, where, counter):
    counter[0] += 1
    if counter[0] > MAX_AST_NODES:
        fail(f"{where}: expression is too large")

    if isinstance(node, ast.Expression):
        return _validate_node(node.body, runtime, where, counter)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool):
            return
        if isinstance(node.value, int):
            if node.value < 0 or node.value > U64_MASK:
                fail(f"{where}: integer literal out of 64-bit range")
            return
        fail(f"{where}: only integer/boolean constants are allowed")
    if isinstance(node, ast.Name):
        if node.id in ("val", "reg", "cycle", "true", "false", "True", "False"):
            return
        if node.id in runtime.registers:
            # Bare register names denote their byte offset; use REG.value or
            # REG.FIELD to read live state.
            return
        if node.id in runtime.timers or node.id in runtime.watchdogs:
            fail(f"{where}: {node.id!r} must be qualified "
                 f"(e.g. {node.id}.pending or {node.id}.expired)")
        fail(f"{where}: unknown identifier {node.id!r}")
    if isinstance(node, ast.Attribute):
        if not isinstance(node.value, ast.Name):
            fail(f"{where}: attribute access is only allowed on a known "
                 "register, timer or watchdog name")
        base = node.value.id
        attr = node.attr
        if attr.startswith("__"):
            fail(f"{where}: forbidden attribute {attr!r}")
        if base in runtime.registers:
            if attr == "value":
                return
            reg = runtime.registers[base]
            if attr in reg.fields_by_name:
                return
            fail(f"{where}: unknown field {base}.{attr}")
        if base in runtime.timers:
            if attr in TIMER_ATTRS:
                return
            fail(f"{where}: unknown timer attribute {base}.{attr}")
        if base in runtime.watchdogs:
            if attr in WATCHDOG_ATTRS:
                return
            fail(f"{where}: unknown watchdog attribute {base}.{attr}")
        fail(f"{where}: unknown qualified name {base}.{attr}")
    if isinstance(node, ast.BinOp):
        if not isinstance(node.op, (
                ast.Add, ast.Sub, ast.Mult, ast.FloorDiv, ast.Mod,
                ast.LShift, ast.RShift, ast.BitAnd, ast.BitOr, ast.BitXor)):
            fail(f"{where}: operator {type(node.op).__name__} is not allowed")
        _validate_node(node.left, runtime, where, counter)
        _validate_node(node.right, runtime, where, counter)
        return
    if isinstance(node, ast.UnaryOp):
        if not isinstance(node.op, (ast.Invert, ast.USub, ast.UAdd, ast.Not)):
            fail(f"{where}: unary operator {type(node.op).__name__} "
                 "is not allowed")
        _validate_node(node.operand, runtime, where, counter)
        return
    if isinstance(node, ast.BoolOp):
        for v in node.values:
            _validate_node(v, runtime, where, counter)
        return
    if isinstance(node, ast.Compare):
        for op in node.ops:
            if not isinstance(op, (
                    ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
                fail(f"{where}: comparison {type(op).__name__} is not allowed")
        _validate_node(node.left, runtime, where, counter)
        for c in node.comparators:
            _validate_node(c, runtime, where, counter)
        return
    if isinstance(node, ast.IfExp):
        _validate_node(node.test, runtime, where, counter)
        _validate_node(node.body, runtime, where, counter)
        _validate_node(node.orelse, runtime, where, counter)
        return
    fail(f"{where}: disallowed expression construct {type(node).__name__}")


def compile_expr(text, runtime, where):
    if not isinstance(text, str) or not text.strip():
        fail(f"{where}: expression must be a non-empty string")
    if len(text) > MAX_EXPR_LEN:
        fail(f"{where}: expression exceeds {MAX_EXPR_LEN} characters")
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as e:
        fail(f"{where}: invalid expression {text!r}: {e.msg}")
    _validate_node(tree, runtime, where, [0])
    return CompiledExpr(text, tree.body, runtime, where)


def _eval_node(node, env, runtime, where):
    if isinstance(node, ast.Constant):
        return _norm(1 if node.value is True else
                     0 if node.value is False else node.value)
    if isinstance(node, ast.Name):
        if node.id == "val":
            return _norm(env.get("val", 0))
        if node.id == "reg":
            return _norm(env.get("reg", 0))
        if node.id == "cycle":
            return _norm(env.get("cycle", 0))
        if node.id in ("true", "True"):
            return 1
        if node.id in ("false", "False"):
            return 0
        reg = runtime.registers.get(node.id)
        if reg is not None:
            return _norm(reg.offset)
        fail(f"{where}: unknown identifier {node.id!r}")
    if isinstance(node, ast.Attribute):
        base = node.value.id
        attr = node.attr
        reg = runtime.registers.get(base)
        if reg is not None:
            if attr == "value":
                return _norm(reg.value)
            f = reg.fields_by_name[attr]
            return _norm((reg.value >> f.bit_offset) &
                         ((1 << f.bit_width) - 1))
        timer = runtime.timers.get(base)
        if timer is not None:
            return _norm(timer.attr(attr, env.get("engine")))
        wd = runtime.watchdogs.get(base)
        if wd is not None:
            return _norm(wd.attr(attr, env.get("engine")))
        fail(f"{where}: unknown qualified name {base}.{attr}")
    if isinstance(node, ast.BinOp):
        a = _eval_node(node.left, env, runtime, where)
        b = _eval_node(node.right, env, runtime, where)
        op = node.op
        if isinstance(op, ast.Add):
            return _norm(a + b)
        if isinstance(op, ast.Sub):
            return _norm(a - b)
        if isinstance(op, ast.Mult):
            return _norm(a * b)
        if isinstance(op, ast.FloorDiv):
            if b == 0:
                fail(f"{where}: division by zero")
            return _norm(a // b)
        if isinstance(op, ast.Mod):
            if b == 0:
                fail(f"{where}: modulo by zero")
            return _norm(a % b)
        if isinstance(op, ast.LShift):
            if not 0 <= b < 64:
                fail(f"{where}: shift count {b} out of range 0..63")
            return _norm(a << b)
        if isinstance(op, ast.RShift):
            if not 0 <= b < 64:
                fail(f"{where}: shift count {b} out of range 0..63")
            return _norm(a >> b)
        if isinstance(op, ast.BitAnd):
            return _norm(a & b)
        if isinstance(op, ast.BitOr):
            return _norm(a | b)
        if isinstance(op, ast.BitXor):
            return _norm(a ^ b)
    if isinstance(node, ast.UnaryOp):
        a = _eval_node(node.operand, env, runtime, where)
        if isinstance(node.op, ast.Invert):
            return _norm(~a)
        if isinstance(node.op, ast.USub):
            return _norm(-a)
        if isinstance(node.op, ast.UAdd):
            return _norm(a)
        if isinstance(node.op, ast.Not):
            return 0 if a else 1
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            for v in node.values:
                if not _eval_node(v, env, runtime, where):
                    return 0
            return 1
        for v in node.values:
            if _eval_node(v, env, runtime, where):
                return 1
        return 0
    if isinstance(node, ast.Compare):
        left = _eval_node(node.left, env, runtime, where)
        for op, comp in zip(node.ops, node.comparators):
            right = _eval_node(comp, env, runtime, where)
            if isinstance(op, ast.Eq):
                ok = left == right
            elif isinstance(op, ast.NotEq):
                ok = left != right
            elif isinstance(op, ast.Lt):
                ok = left < right
            elif isinstance(op, ast.LtE):
                ok = left <= right
            elif isinstance(op, ast.Gt):
                ok = left > right
            else:
                ok = left >= right
            if not ok:
                return 0
            left = right
        return 1
    if isinstance(node, ast.IfExp):
        if _eval_node(node.test, env, runtime, where):
            return _eval_node(node.body, env, runtime, where)
        return _eval_node(node.orelse, env, runtime, where)
    fail(f"{where}: disallowed expression construct")


class TargetSpec:
    def __init__(self, runtime, kind, reg=None, field=None, timer=None,
                 label=""):
        self.runtime = runtime
        self.kind = kind
        self.reg = reg
        self.field = field
        self.timer = timer
        self.label = label
        if kind in ("register", "field"):
            self.reg_name = reg.name
            self.width = field.bit_width if field is not None else reg.size_bits
            self.shift = field.bit_offset if field is not None else 0
            self.local_mask = (1 << self.width) - 1
            self.reg_mask = self.local_mask << self.shift
            if kind == "field":
                self.write_allowed = (self.local_mask
                                      if field.access != "read-only" else 0)
            else:
                self.write_allowed = ((reg.write_mask >> 0) &
                                      self.local_mask)
        elif kind == "timer_pending":
            self.reg_name = None
            self.width = 1
            self.shift = 0
            self.local_mask = 1
            self.reg_mask = 1
            self.write_allowed = 1
        else:
            fail(f"internal: bad target kind {kind}")

    def local_value(self):
        if self.kind == "timer_pending":
            return 1 if self.timer.pending else 0
        if self.kind == "field":
            return (self.reg.value >> self.shift) & self.local_mask
        return self.reg.value & self.local_mask

    def set_local(self, value):
        if self.kind == "timer_pending":
            self.timer.pending = bool(value & 1)
            return
        self.reg.value = (self.reg.value & ~self.reg_mask) | (
            (value & self.local_mask) << self.shift)


def parse_target(text, runtime, where, allow_timer_pending=False):
    if not isinstance(text, str) or not text.strip():
        fail(f"{where}: target must be a non-empty string")
    parts = text.split(".")
    if len(parts) == 1:
        name = parts[0]
        reg = runtime.registers.get(name)
        if reg is None:
            fail(f"{where}: unknown register {name!r}")
        return TargetSpec(runtime, "register", reg=reg, label=name)
    if len(parts) == 2:
        base, attr = parts
        reg = runtime.registers.get(base)
        if reg is not None:
            field = reg.fields_by_name.get(attr)
            if field is None:
                fail(f"{where}: unknown field {base}.{attr}")
            return TargetSpec(runtime, "field", reg=reg, field=field,
                              label=f"{base}.{attr}")
        if allow_timer_pending and base in runtime.timers and attr == "pending":
            return TargetSpec(runtime, "timer_pending",
                              timer=runtime.timers[base], label=text)
        fail(f"{where}: unknown target {text!r}")
    fail(f"{where}: malformed target {text!r}")


def parse_uint_or_expr(value, where):
    if isinstance(value, bool):
        fail(f"{where}: boolean is not an integer or expression")
    if isinstance(value, int):
        if not 0 <= value <= U64_MASK:
            fail(f"{where}: integer out of range")
        return ("const", value)
    if isinstance(value, str):
        return ("expr", value)
    fail(f"{where}: expected integer or expression string")


def parse_delay(value, where):
    """Return (lo, hi) inclusive delay bounds."""
    if value is None:
        return 0, 0
    if isinstance(value, bool):
        fail(f"{where}: delay_cycles must be an integer or min/max table")
    if isinstance(value, int):
        if value < 0:
            fail(f"{where}: delay_cycles must be non-negative")
        if value > MAX_DELAY:
            fail(f"{where}: delay_cycles exceeds {MAX_DELAY}")
        return value, value
    if isinstance(value, dict):
        if set(value) != {"min", "max"}:
            fail(f"{where}: delay_cycles table keys must be min and max")
        lo, hi = value["min"], value["max"]
        if any(isinstance(x, bool) or not isinstance(x, int)
               for x in (lo, hi)):
            fail(f"{where}: delay_cycles min/max must be integers")
        if not 0 <= lo <= hi <= MAX_DELAY:
            fail(f"{where}: delay_cycles requires 0 <= min <= max <= "
                 f"{MAX_DELAY}")
        return lo, hi
    fail(f"{where}: delay_cycles must be an integer or {{min, max}} table")


def choose_delay(bounds, bound):
    lo, hi = bounds
    if bound == "min":
        return lo
    if bound == "max":
        return hi
    return (lo + hi) // 2


class ActionSpec:
    def __init__(self, op, target, value_spec, delay_bounds, where,
                 source=None, assumed=False):
        self.op = op
        self.target = target
        self.value_spec = value_spec
        self.delay_bounds = delay_bounds
        self.where = where
        self.source = source
        self.assumed = assumed


class Effect:
    """Concrete effect (evaluated at rule-trigger time) applied now or later."""

    def __init__(self, mode, target, value=0, allowed=None, step=0,
                 op_label="", rule_label="", source=None, assumed=False):
        self.mode = mode
        self.target = target
        self.value = value
        self.allowed = allowed
        self.step = step
        self.op_label = op_label
        self.rule_label = rule_label
        self.source = source
        self.assumed = assumed

    def describe(self):
        return {
            "target": self.target.label,
            "op": self.op_label,
        }


class OnWriteRule:
    def __init__(self, name, runtime, reg, when, actions, delay_bounds,
                 source, assumed, where):
        self.name = name
        self.runtime = runtime
        self.reg = reg
        self.when = when
        self.actions = actions
        self.delay_bounds = delay_bounds
        self.source = source
        self.assumed = assumed
        self.where = where


class OnReadRule:
    def __init__(self, name, runtime, reg, when, return_expr, clear_spec,
                 inc_actions, set_actions, delay_bounds, source, assumed,
                 where):
        self.name = name
        self.runtime = runtime
        self.reg = reg
        self.when = when
        self.return_expr = return_expr
        self.clear_spec = clear_spec
        self.inc_actions = inc_actions
        self.set_actions = set_actions
        self.delay_bounds = delay_bounds
        self.source = source
        self.assumed = assumed
        self.where = where


class ExpireSpec:
    def __init__(self, event, actions):
        self.event = event
        self.actions = actions


class TimerState:
    def __init__(self, runtime, spec, engine):
        self.runtime = runtime
        self.engine = engine
        self.name = spec["name"]
        self.mode = spec["mode"]
        self.enable = spec["enable"]
        self.counter_ref = spec["counter_ref"]
        self.counter_hi_ref = spec["counter_hi_ref"]
        self.compare_ref = spec["compare_ref"]
        self.compare_hi_ref = spec["compare_hi_ref"]
        self.period_ref = spec["period_ref"]
        self.period_const = spec["period_const"]
        self.prescaler_ref = spec["prescaler_ref"]
        self.expire = spec["expire"]
        self.latch = spec["latch"]
        self.source = spec["source"]
        self.assumed = spec["assumed"]
        self.where = spec["where"]
        low_width = self.counter_ref.width
        hi_width = self.counter_hi_ref.width if self.counter_hi_ref else 0
        self.width = low_width + hi_width
        self.mask = (1 << self.width) - 1
        self.counter = self.counter_ref.local_value()
        if self.counter_hi_ref is not None:
            self.counter |= self.counter_hi_ref.local_value() << low_width
        self.counter &= self.mask
        self.last_cycle = 0
        self.prescale_phase = 0
        self.pending = False
        self.done = False
        self.was_enabled = False

    def attr(self, name, engine):
        if name == "pending":
            return 1 if self.pending else 0
        if name == "count":
            return self.counter
        if name == "compare":
            return self.get_compare()
        if name == "active":
            return 1 if self.is_enabled(engine) and not self.done else 0
        fail(f"{self.where}: unknown timer attribute {name}")

    def get_compare(self):
        if self.compare_ref is None:
            return 0
        val = self.compare_ref.local_value()
        if self.compare_hi_ref is not None:
            val |= self.compare_hi_ref.local_value() << self.compare_ref.width
        return val & self.mask

    def get_period(self):
        if self.period_ref is not None:
            return self.period_ref.local_value() & self.mask
        if self.period_const is not None:
            return self.period_const & self.mask
        return 0

    def get_prescaler(self):
        if self.prescaler_ref is None:
            return 1
        val = self.prescaler_ref.local_value()
        return val if val > 0 else 1

    def is_enabled(self, engine):
        return bool(self.enable.eval({"val": 0, "reg": 0,
                                      "cycle": engine.cycle,
                                      "engine": engine}))

    def sync_counter_to_regs(self):
        low = self.counter & ((1 << self.counter_ref.width) - 1)
        self.counter_ref.set_local(low)
        if self.counter_hi_ref is not None:
            hi = (self.counter >> self.counter_ref.width) & (
                (1 << self.counter_hi_ref.width) - 1)
            self.counter_hi_ref.set_local(hi)

    def load_counter_from_regs(self):
        low = self.counter_ref.local_value()
        val = low
        if self.counter_hi_ref is not None:
            val |= self.counter_hi_ref.local_value() << self.counter_ref.width
        self.counter = val & self.mask

    def _count_increments(self, delta, enabled, prescaler):
        if delta <= 0:
            return 0, self.prescale_phase
        if not enabled:
            return 0, self.prescale_phase
        total = self.prescale_phase + delta
        inc = total // prescaler
        phase = total % prescaler
        return inc, phase

    def next_event(self, engine):
        """Return (cycle, kind) for the next state-changing timer event.

        Compare-timer pending is registered like synchronous RTL: pending at
        edge t is computed from the compare condition at state t-1.  A compare
        crossing therefore sets pending one cycle after the counter reaches the
        compare value.
        """
        if self.last_cycle != engine.cycle:
            return None
        enabled = self.is_enabled(engine)
        prescaler = self.get_prescaler()
        if self.mode == "compare":
            compare = self.get_compare()
            cond = self.counter >= compare
            if self.pending != cond:
                if self.latch and self.pending and not cond:
                    return None
                return (self.last_cycle + 1,
                        "pending_set" if cond else "pending_clear")
            if cond:
                return None
            if not enabled:
                return None
            need = compare - self.counter
            if need <= 0:
                return (self.last_cycle + 1, "pending_set")
            first = prescaler - self.prescale_phase
            cycles = first + (need - 1) * prescaler
            return (self.last_cycle + cycles + 1, "pending_set")
        # periodic/oneshot
        if not enabled or self.done:
            return None
        period = self.get_period()
        if period <= 0:
            return None
        if self.counter >= period:
            return (self.last_cycle + (prescaler - self.prescale_phase),
                    "expire")
        need = period - self.counter
        first = prescaler - self.prescale_phase
        cycles = first + (need - 1) * prescaler
        return (self.last_cycle + cycles, "expire")

    def advance_to(self, target, engine):
        """Advance counter and prescaler phase to state cycle `target`.

        Pending/expiry transitions at `target` are applied by the scheduler
        after this call; `target` must not pass the next_event cycle.
        """
        delta = target - self.last_cycle
        if delta <= 0:
            return
        enabled = self.is_enabled(engine)
        prescaler = self.get_prescaler()
        inc, phase = self._count_increments(delta, enabled, prescaler)
        self.counter = (self.counter + inc) & self.mask
        self.prescale_phase = phase
        self.last_cycle = target

    def apply_expiry(self, engine):
        if self.mode == "compare":
            engine._emit_timer_expire(self, engine.cycle)
            return
        if self.mode == "periodic":
            self.counter = 0
        else:
            self.counter = 0
            self.done = True
        self.sync_counter_to_regs()
        engine._emit_timer_expire(self, engine.cycle)


class WatchdogState:
    def __init__(self, runtime, spec, engine):
        self.runtime = runtime
        self.engine = engine
        self.name = spec["name"]
        self.enable = spec["enable"]
        self.timeout_ref = spec["timeout_ref"]
        self.kick_write = spec["kick_write"]
        self.expire = spec["expire"]
        self.source = spec["source"]
        self.assumed = spec["assumed"]
        self.where = spec["where"]
        self.armed = False
        self.expiry_cycle = None
        self.expired = False

    def attr(self, name, engine):
        if name == "expired":
            return 1 if self.expired else 0
        if name == "armed":
            return 1 if self.armed else 0
        if name == "remaining":
            if self.armed and self.expiry_cycle is not None:
                return max(0, self.expiry_cycle - engine.cycle)
            return 0
        fail(f"{self.where}: unknown watchdog attribute {name}")

    def timeout(self):
        return self.timeout_ref.local_value() & self.timeout_ref.local_mask

    def enabled(self, engine):
        return bool(self.enable.eval({"val": 0, "reg": 0,
                                      "cycle": engine.cycle,
                                      "engine": engine}))

    def next_event(self):
        if self.armed and self.expiry_cycle is not None:
            return self.expiry_cycle
        return None


class PeripheralRuntime:
    def __init__(self, name, registers):
        self.name = name
        self.registers = registers
        self.timers = {}
        self.watchdogs = {}
        self.on_write = []
        self.on_read = []
        self.irq_rules = []
        self.external = None


def _validate_provenance(obj, where, default_source, default_assumed):
    kind = obj.get("kind", "range")
    if kind not in ("range", "conflict"):
        fail(f"{where}: kind must be 'range' or 'conflict'")
    assumed = obj.get("assumed", default_assumed)
    if not isinstance(assumed, bool):
        fail(f"{where}: assumed must be true or false")
    source = obj.get("source", default_source)
    sources = obj.get("sources")
    if sources is not None:
        if not isinstance(sources, list) or not sources or \
                any(not isinstance(s, str) or not s.strip() for s in sources):
            fail(f"{where}: sources must be a non-empty array of non-empty "
                 "strings")
    if source is not None:
        if not isinstance(source, str) or not source.strip():
            fail(f"{where}: source must be a non-empty string")
    if kind == "conflict":
        if not sources or len(sources) < 2:
            fail(f"{where}: kind = 'conflict' needs sources = [passage1, "
                 "passage2, ...]")
    if source is None and sources is None:
        fail(f"{where}: missing source")
    return source, assumed


def _parse_actions(raw, runtime, where, default_source, default_assumed,
                   rule_delay, require_empty_ok=False):
    if raw is None:
        if require_empty_ok:
            return []
        fail(f"{where}: missing actions")
    if not isinstance(raw, list):
        fail(f"{where}: actions must be an array of tables")
    if not raw and not require_empty_ok:
        fail(f"{where}: actions must not be empty")
    out = []
    for i, a in enumerate(raw):
        awhere = f"{where}.actions[{i}]"
        if not isinstance(a, dict):
            fail(f"{awhere}: must be a table")
        extra = set(a) - ACTION_KEYS
        if extra:
            fail(f"{awhere}: unknown key(s) {sorted(extra)}")
        op = a.get("op")
        if op not in ACTION_OPS:
            fail(f"{awhere}: op must be one of {sorted(ACTION_OPS)}")
        if "target" not in a:
            fail(f"{awhere}: missing target")
        target = parse_target(a["target"], runtime, awhere,
                              allow_timer_pending=True)
        if "value" in a:
            val = parse_uint_or_expr(a["value"], f"{awhere}.value")
            if val[0] == "expr":
                val = ("expr", compile_expr(val[1], runtime,
                                            f"{awhere}.value"))
        else:
            if op in ("copy", "write"):
                fail(f"{awhere}: op {op!r} requires value")
            val = None
        if "delay_cycles" in a:
            delay = parse_delay(a["delay_cycles"], f"{awhere}.delay_cycles")
        else:
            delay = rule_delay
        source = a.get("source", default_source)
        if source is not None and \
                (not isinstance(source, str) or not source.strip()):
            fail(f"{awhere}: source must be a non-empty string")
        assumed = a.get("assumed", default_assumed)
        if not isinstance(assumed, bool):
            fail(f"{awhere}: assumed must be true or false")
        out.append(ActionSpec(op, target, val, delay, awhere, source,
                              assumed))
    return out


def _parse_expire(raw, runtime, where, default_source, default_assumed,
                  rule_delay):
    if raw is None:
        return ExpireSpec(None, [])
    if isinstance(raw, str):
        if not EVENT_RE.fullmatch(raw):
            fail(f"{where}: on_expire event must match {EVENT_RE.pattern}")
        return ExpireSpec(raw, [])
    if isinstance(raw, list):
        return ExpireSpec(None, _parse_actions(
            raw, runtime, where, default_source, default_assumed,
            rule_delay, require_empty_ok=True))
    if isinstance(raw, dict):
        extra = set(raw) - {"event", "actions"}
        if extra:
            fail(f"{where}: unknown on_expire key(s) {sorted(extra)}")
        event = raw.get("event")
        if event is not None and (not isinstance(event, str) or
                                  not EVENT_RE.fullmatch(event)):
            fail(f"{where}: on_expire event must be a non-empty identifier")
        actions = []
        if "actions" in raw:
            subwhere = f"{where}.on_expire"
            sub = raw["actions"]
            if not isinstance(sub, list):
                fail(f"{subwhere}: actions must be an array of tables")
            actions = _parse_actions(
                sub, runtime, subwhere, default_source, default_assumed,
                rule_delay, require_empty_ok=True)
        if event is None and not actions:
            fail(f"{where}: on_expire needs event and/or actions")
        return ExpireSpec(event, actions)
    fail(f"{where}: on_expire must be a string, table or array of actions")


def _instantiate_effect(spec, engine, env, cycle):
    target = spec.target
    local_mask = target.local_mask
    shift = target.shift
    if spec.op in ("set", "clear", "toggle"):
        if spec.value_spec is None:
            local = local_mask
        else:
            kind, val = spec.value_spec
            local = val if kind == "const" else val.eval(env)
        local &= local_mask
        if spec.op == "set":
            return Effect("or", target, value=local, op_label="set",
                          rule_label=spec.where, source=spec.source,
                          assumed=spec.assumed)
        if spec.op == "clear":
            return Effect("andnot", target, value=local, op_label="clear",
                          rule_label=spec.where, source=spec.source,
                          assumed=spec.assumed)
        return Effect("xor", target, value=local, op_label="toggle",
                      rule_label=spec.where, source=spec.source,
                      assumed=spec.assumed)
    kind, val = spec.value_spec
    local = (val if kind == "const" else val.eval(env)) & local_mask
    if spec.op == "copy":
        allowed = 1 if target.kind == "timer_pending" else target.local_mask
        local &= allowed
        return Effect("replace", target, value=local, allowed=allowed,
                      op_label="copy", rule_label=spec.where,
                      source=spec.source, assumed=spec.assumed)
    # write: respect register/field write access mask
    local_allowed = (1 if target.kind == "timer_pending"
                     else target.write_allowed & local_mask)
    local &= local_allowed
    return Effect("replace", target, value=local, allowed=local_allowed,
                  op_label="write", rule_label=spec.where,
                  source=spec.source, assumed=spec.assumed)


class BehaviorEngine:
    def __init__(self, reg_model, behavior_path, bound="min"):
        if bound not in ("min", "mid", "max"):
            fail(f"bound must be min, mid or max (got {bound!r})")
        self.model = reg_model
        self.behavior_path = behavior_path
        self.bound = bound
        self.cycle = 0
        self.log_events = []
        self.irq_edges = []
        self.irq_levels = {}
        self._pending = []
        self._seq = 0
        self._external_handlers = {}
        self._loaded = {}

        try:
            with open(behavior_path, "rb") as f:
                data = tomllib.load(f)
        except OSError as e:
            fail(f"cannot read behavior file {behavior_path}: {e}")
        except tomllib.TOMLDecodeError as e:
            fail(f"{behavior_path}: invalid TOML: {e}")
        self._data = data
        self._parse(data)

    # ---- parsing and validation -------------------------------------
    def _parse(self, data):
        if not isinstance(data, dict):
            fail("behavior file must be a TOML table")
        extra = set(data) - TOP_KEYS
        if extra:
            fail(f"unknown top-level key(s): {sorted(extra)}")
        version = data.get("version")
        if isinstance(version, bool) or version != 1:
            fail("version must be 1")
        self.default_source = data.get("source")
        if self.default_source is not None and \
                (not isinstance(self.default_source, str) or
                 not self.default_source.strip()):
            fail("top-level source must be a non-empty string")
        self.default_assumed = data.get("assumed", False)
        if not isinstance(self.default_assumed, bool):
            fail("top-level assumed must be true or false")
        license_label = data.get("license")
        if license_label is not None and (
                not isinstance(license_label, str) or not license_label.strip()):
            fail("top-level license must be a non-empty string")
        self.license = license_label
        if "peripheral" not in data or not isinstance(data["peripheral"], dict):
            fail("missing [peripheral.<NAME>] tables")
        if not data["peripheral"]:
            fail("no peripheral sections defined")

        all_periph = getattr(self.model, "all_by_periph", None)
        if all_periph is None:
            fail("register model does not expose peripheral definitions")
        valid_irq_lines = set(
            getattr(self.model, "irq_values", []) or [])
        self.valid_irq_lines = valid_irq_lines

        # First pass: create peripheral runtimes and timer/watchdog shells.
        periph_specs = data["peripheral"]
        raw_timers = {}
        raw_watchdogs = {}
        for pname, pspec in periph_specs.items():
            pwhere = f"peripheral.{pname}"
            if not isinstance(pname, str) or not NAME_RE.fullmatch(pname):
                fail(f"{pwhere}: invalid peripheral name")
            if pname not in all_periph:
                fail(f"{pwhere}: peripheral {pname!r} is not in regs.json")
            if not isinstance(pspec, dict):
                fail(f"{pwhere}: must be a table")
            extra = set(pspec) - PERIPH_KEYS
            if extra:
                fail(f"{pwhere}: unknown key(s) {sorted(extra)}")
            regs = {}
            reg_list = all_periph.get(pname, {})
            if not isinstance(reg_list, dict):
                fail(f"{pwhere}: invalid register map")
            for rname, reg in reg_list.items():
                if not hasattr(reg, "fields_by_name"):
                    reg.fields_by_name = {f.name: f for f in reg.fields}
                regs[rname] = reg
            rt = PeripheralRuntime(pname, regs)
            self._loaded[pname] = rt
            external = pspec.get("external")
            if external is not None:
                if not isinstance(external, str) or \
                        not EXTERNAL_RE.fullmatch(external):
                    fail(f"{pwhere}: external must be "
                         "'silkit:<name>' or 'systemc:<name>'")
                for hook in ("on_write", "on_read", "timer", "watchdog",
                             "irq"):
                    if hook in pspec:
                        fail(f"{pwhere}: external peripheral cannot also "
                             f"define {hook}")
                rt.external = external
                continue
            for key in ("on_write", "on_read", "timer", "watchdog", "irq"):
                if key in pspec and not isinstance(pspec[key], list):
                    fail(f"{pwhere}: {key} must be an array of tables")
            timers = pspec.get("timer", [])
            for i, tspec in enumerate(timers):
                twhere = f"{pwhere}.timer[{i}]"
                if not isinstance(tspec, dict):
                    fail(f"{twhere}: must be a table")
                tname = tspec.get("name")
                if not isinstance(tname, str) or not NAME_RE.fullmatch(tname):
                    fail(f"{twhere}: name must match {NAME_RE.pattern}")
                if tname in rt.timers or tname in rt.watchdogs or \
                        tname in rt.registers:
                    fail(f"{twhere}: duplicate timer name {tname!r}")
                rt.timers[tname] = None  # reserve name for expressions
                raw_timers[(pname, i)] = tspec
            wds = pspec.get("watchdog", [])
            for i, wspec in enumerate(wds):
                wwhere = f"{pwhere}.watchdog[{i}]"
                if not isinstance(wspec, dict):
                    fail(f"{wwhere}: must be a table")
                wname = wspec.get("name")
                if not isinstance(wname, str) or not NAME_RE.fullmatch(wname):
                    fail(f"{wwhere}: name must match {NAME_RE.pattern}")
                if wname in rt.watchdogs or wname in rt.timers or \
                        wname in rt.registers:
                    fail(f"{wwhere}: duplicate watchdog name {wname!r}")
                rt.watchdogs[wname] = None
                raw_watchdogs[(pname, i)] = wspec

        # Second pass: compile timer/watchdog expressions and rules now that
        # all names are reserved.
        for pname, rt in self._loaded.items():
            pspec = periph_specs[pname]
            pwhere = f"peripheral.{pname}"
            if rt.external is not None:
                continue
            for i, tspec in enumerate(pspec.get("timer", [])):
                twhere = f"{pwhere}.timer[{i}]"
                extra = set(tspec) - TIMER_KEYS
                if extra:
                    fail(f"{twhere}: unknown key(s) {sorted(extra)}")
                tname = tspec["name"]
                mode = tspec.get("mode")
                if mode not in TIMER_MODES:
                    fail(f"{twhere}: mode must be one of {sorted(TIMER_MODES)}")
                enabled_raw = tspec.get("enable", "1")
                enable = compile_expr(enabled_raw, rt,
                                      f"{twhere}.enable")
                if "counter_reg" not in tspec:
                    fail(f"{twhere}: missing counter_reg")
                counter_ref = parse_target(tspec["counter_reg"], rt,
                                           f"{twhere}.counter_reg")
                counter_hi_ref = None
                if "counter_hi_reg" in tspec:
                    counter_hi_ref = parse_target(
                        tspec["counter_hi_reg"], rt,
                        f"{twhere}.counter_hi_reg")
                compare_ref = compare_hi_ref = None
                period_ref = None
                period_const = None
                if mode == "compare":
                    if "compare_reg" not in tspec:
                        fail(f"{twhere}: compare mode requires compare_reg")
                    compare_ref = parse_target(tspec["compare_reg"], rt,
                                               f"{twhere}.compare_reg")
                    if "compare_hi_reg" in tspec:
                        compare_hi_ref = parse_target(
                            tspec["compare_hi_reg"], rt,
                            f"{twhere}.compare_hi_reg")
                    if "period_reg" in tspec or "period" in tspec:
                        fail(f"{twhere}: compare mode does not take "
                             "period_reg/period")
                else:
                    if "compare_reg" in tspec or "compare_hi_reg" in tspec:
                        fail(f"{twhere}: {mode} mode does not take compare_reg")
                    if "period_reg" in tspec:
                        period_ref = parse_target(tspec["period_reg"], rt,
                                                  f"{twhere}.period_reg")
                    if "period" in tspec:
                        pv = tspec["period"]
                        if isinstance(pv, bool) or not isinstance(pv, int) or \
                                pv <= 0:
                            fail(f"{twhere}: period must be a positive integer")
                        period_const = pv
                    if period_ref is None and period_const is None:
                        fail(f"{twhere}: {mode} mode requires period_reg or "
                             "period")
                    if period_ref is not None and period_const is not None:
                        fail(f"{twhere}: specify only one of period_reg/period")
                prescaler_ref = None
                if "prescaler_reg" in tspec:
                    prescaler_ref = parse_target(
                        tspec["prescaler_reg"], rt,
                        f"{twhere}.prescaler_reg")
                latch = tspec.get("latch_until_compare_write", False)
                if not isinstance(latch, bool):
                    fail(f"{twhere}: latch_until_compare_write must be true "
                         "or false")
                if latch and mode != "compare":
                    fail(f"{twhere}: latch_until_compare_write is only valid "
                         "for compare mode")
                source, assumed = _validate_provenance(
                    tspec, twhere, self.default_source,
                    self.default_assumed)
                delay_bounds = parse_delay(tspec.get("delay_cycles"),
                                           f"{twhere}.delay_cycles")
                expire = _parse_expire(tspec.get("on_expire"), rt,
                                       f"{twhere}.on_expire",
                                       source, assumed, delay_bounds)
                # width sanity checks
                low_w = counter_ref.width
                total_w = low_w + (counter_hi_ref.width
                                   if counter_hi_ref else 0)
                if compare_ref is not None:
                    cmp_w = compare_ref.width + (
                        compare_hi_ref.width if compare_hi_ref else 0)
                    if cmp_w != total_w:
                        fail(f"{twhere}: compare register width {cmp_w} does "
                             f"not match counter width {total_w}")
                if period_ref is not None and period_ref.width > total_w:
                    fail(f"{twhere}: period_reg is wider than counter_reg")
                spec = {
                    "name": tname, "mode": mode, "enable": enable,
                    "counter_ref": counter_ref,
                    "counter_hi_ref": counter_hi_ref,
                    "compare_ref": compare_ref,
                    "compare_hi_ref": compare_hi_ref,
                    "period_ref": period_ref,
                    "period_const": period_const,
                    "prescaler_ref": prescaler_ref,
                    "expire": expire, "latch": latch,
                    "source": source, "assumed": assumed,
                    "where": twhere,
                }
                rt.timers[tname] = TimerState(rt, spec, self)

            for i, wspec in enumerate(pspec.get("watchdog", [])):
                wwhere = f"{pwhere}.watchdog[{i}]"
                extra = set(wspec) - WATCHDOG_KEYS
                if extra:
                    fail(f"{wwhere}: unknown key(s) {sorted(extra)}")
                wname = wspec["name"]
                enabled_raw = wspec.get("enable", "1")
                enable = compile_expr(enabled_raw, rt,
                                      f"{wwhere}.enable")
                if "timeout_reg" not in wspec:
                    fail(f"{wwhere}: missing timeout_reg")
                timeout_ref = parse_target(wspec["timeout_reg"], rt,
                                           f"{wwhere}.timeout_reg")
                if "kick_write" not in wspec:
                    fail(f"{wwhere}: missing kick_write")
                kick = compile_expr(wspec["kick_write"], rt,
                                    f"{wwhere}.kick_write")
                source, assumed = _validate_provenance(
                    wspec, wwhere, self.default_source,
                    self.default_assumed)
                delay_bounds = parse_delay(wspec.get("delay_cycles"),
                                           f"{wwhere}.delay_cycles")
                if "on_expire" not in wspec:
                    fail(f"{wwhere}: missing on_expire")
                expire = _parse_expire(wspec["on_expire"], rt,
                                       f"{wwhere}.on_expire",
                                       source, assumed, delay_bounds)
                spec = {
                    "name": wname, "enable": enable,
                    "timeout_ref": timeout_ref, "kick_write": kick,
                    "expire": expire, "source": source, "assumed": assumed,
                    "where": wwhere,
                }
                rt.watchdogs[wname] = WatchdogState(rt, spec, self)

            # on_write rules
            names = set()
            for i, rspec in enumerate(pspec.get("on_write", [])):
                rwhere = f"{pwhere}.on_write[{i}]"
                if not isinstance(rspec, dict):
                    fail(f"{rwhere}: must be a table")
                extra = set(rspec) - ON_WRITE_KEYS
                if extra:
                    fail(f"{rwhere}: unknown key(s) {sorted(extra)}")
                reg_name = rspec.get("reg")
                if not isinstance(reg_name, str) or \
                        reg_name not in rt.registers:
                    fail(f"{rwhere}: unknown register {reg_name!r}")
                reg = rt.registers[reg_name]
                if "name" in rspec:
                    rname = rspec["name"]
                    if not isinstance(rname, str) or not rname:
                        fail(f"{rwhere}: name must be a non-empty string")
                    if rname in names:
                        fail(f"{rwhere}: duplicate rule name {rname!r}")
                    names.add(rname)
                else:
                    rname = f"on_write[{i}]"
                when = compile_expr(rspec.get("when", "1"), rt,
                                    f"{rwhere}.when")
                source, assumed = _validate_provenance(
                    rspec, rwhere, self.default_source,
                    self.default_assumed)
                delay_bounds = parse_delay(rspec.get("delay_cycles"),
                                           f"{rwhere}.delay_cycles")
                actions = _parse_actions(
                    rspec.get("actions"), rt, rwhere, source, assumed,
                    delay_bounds)
                rt.on_write.append(OnWriteRule(
                    rname, rt, reg, when, actions, delay_bounds,
                    source, assumed, rwhere))

            # on_read rules
            for i, rspec in enumerate(pspec.get("on_read", [])):
                rwhere = f"{pwhere}.on_read[{i}]"
                if not isinstance(rspec, dict):
                    fail(f"{rwhere}: must be a table")
                extra = set(rspec) - ON_READ_KEYS
                if extra:
                    fail(f"{rwhere}: unknown key(s) {sorted(extra)}")
                reg_name = rspec.get("reg")
                if not isinstance(reg_name, str) or \
                        reg_name not in rt.registers:
                    fail(f"{rwhere}: unknown register {reg_name!r}")
                reg = rt.registers[reg_name]
                if "name" in rspec:
                    rname = rspec["name"]
                    if not isinstance(rname, str) or not rname:
                        fail(f"{rwhere}: name must be a non-empty string")
                    if rname in names:
                        fail(f"{rwhere}: duplicate rule name {rname!r}")
                    names.add(rname)
                else:
                    rname = f"on_read[{i}]"
                when = compile_expr(rspec.get("when", "1"), rt,
                                    f"{rwhere}.when")
                source, assumed = _validate_provenance(
                    rspec, rwhere, self.default_source,
                    self.default_assumed)
                delay_bounds = parse_delay(rspec.get("delay_cycles"),
                                           f"{rwhere}.delay_cycles")
                return_expr = None
                if "return_expr" in rspec:
                    return_expr = compile_expr(
                        rspec["return_expr"], rt, f"{rwhere}.return_expr")
                clear_spec = None
                if "clear_bits" in rspec:
                    cb = rspec["clear_bits"]
                    if isinstance(cb, bool):
                        fail(f"{rwhere}: clear_bits must be a bitmask, "
                             "expression or field list")
                    if isinstance(cb, int):
                        if cb < 0 or cb > U64_MASK:
                            fail(f"{rwhere}: clear_bits out of range")
                        clear_spec = ("const", cb)
                    elif isinstance(cb, str):
                        clear_spec = ("expr", compile_expr(
                            cb, rt, f"{rwhere}.clear_bits"))
                    elif isinstance(cb, list):
                        if not cb or any(not isinstance(x, str) for x in cb):
                            fail(f"{rwhere}: clear_bits field list must be "
                                 "non-empty strings")
                        mask = 0
                        for fname in cb:
                            # bare field names in the same register
                            fld = reg.fields_by_name.get(fname)
                            if fld is None:
                                fail(f"{rwhere}: clear_bits refers to unknown "
                                     f"field {fname!r} of {reg.name}")
                            mask |= ((1 << fld.bit_width) - 1) << \
                                fld.bit_offset
                        clear_spec = ("const", mask)
                    else:
                        fail(f"{rwhere}: clear_bits must be an integer, "
                             "expression string or array of field names")
                inc_actions = []
                if "auto_inc" in rspec:
                    ai = rspec["auto_inc"]
                    if isinstance(ai, str):
                        ai = {"target": ai}
                    if not isinstance(ai, dict) or \
                            set(ai) - {"target", "step"} or \
                            "target" not in ai:
                        fail(f"{rwhere}: auto_inc must be a target string or "
                             "{target, step} table")
                    target = parse_target(ai["target"], rt,
                                          f"{rwhere}.auto_inc")
                    if "step" in ai:
                        step_spec = parse_uint_or_expr(
                            ai["step"], f"{rwhere}.auto_inc.step")
                        if step_spec[0] == "expr":
                            step_spec = ("expr", compile_expr(
                                step_spec[1], rt,
                                f"{rwhere}.auto_inc.step"))
                    else:
                        step_spec = ("const", 1)
                    inc_actions.append((target, step_spec))
                set_actions = []
                if "set" in rspec:
                    st = rspec["set"]
                    if isinstance(st, dict):
                        st = [st]
                    if not isinstance(st, list) or not st:
                        fail(f"{rwhere}: set must be a table or non-empty "
                             "array of tables")
                    raw_set = []
                    for j, entry in enumerate(st):
                        if not isinstance(entry, dict):
                            fail(f"{rwhere}.set[{j}]: must be a table")
                        extra_s = set(entry) - ACTION_KEYS
                        if extra_s:
                            fail(f"{rwhere}.set[{j}]: unknown key(s) "
                                 f"{sorted(extra_s)}")
                        if "target" not in entry:
                            fail(f"{rwhere}.set[{j}]: missing target")
                        e = dict(entry)
                        e.setdefault("op", "set")
                        raw_set.append(e)
                    set_actions = _parse_actions(
                        raw_set, rt, f"{rwhere}.set", source, assumed,
                        delay_bounds)
                rt.on_read.append(OnReadRule(
                    rname, rt, reg, when, return_expr, clear_spec,
                    inc_actions, set_actions, delay_bounds, source,
                    assumed, rwhere))

            # irq rules
            for i, rspec in enumerate(pspec.get("irq", [])):
                iwhere = f"{pwhere}.irq[{i}]"
                if not isinstance(rspec, dict):
                    fail(f"{iwhere}: must be a table")
                extra = set(rspec) - IRQ_KEYS
                if extra:
                    fail(f"{iwhere}: unknown key(s) {sorted(extra)}")
                line = rspec.get("line")
                if isinstance(line, bool) or not isinstance(line, int):
                    fail(f"{iwhere}: line must be an integer")
                if line < 0 or line > 1023:
                    fail(f"{iwhere}: line must be between 0 and 1023")
                if line not in valid_irq_lines:
                    fail(f"{iwhere}: invalid IRQ line {line} (regs.json "
                         f"declares {sorted(valid_irq_lines)})")
                if "when" not in rspec:
                    fail(f"{iwhere}: missing when")
                when = compile_expr(rspec["when"], rt, f"{iwhere}.when")
                source, assumed = _validate_provenance(
                    rspec, iwhere, self.default_source,
                    self.default_assumed)
                rt.irq_rules.append({
                    "line": line, "when": when, "source": source,
                    "assumed": assumed, "where": iwhere,
                })
                self.irq_levels.setdefault(line, 0)

        # Initialize watchdog arming from reset state.
        for rt in self._loaded.values():
            for wd in rt.watchdogs.values():
                self._sync_watchdog(wd, 0, kick=False, rearm_timeout=True)
        self._recompute_irq(0)

    # ---- public API -------------------------------------------------
    @property
    def current_cycle(self):
        return self.cycle

    def next_event_cycle(self):
        candidates = self._collect_event_cycles()
        candidates = [c for c in candidates if c > self.cycle]
        return min(candidates) if candidates else None

    def _collect_timer_events(self):
        out = []
        for rt in self._loaded.values():
            for timer in rt.timers.values():
                ev = timer.next_event(self)
                if ev is not None:
                    out.append((ev[0], timer, ev[1]))
        return out

    def _collect_event_cycles(self):
        candidates = []
        if self._pending:
            candidates.append(self._pending[0][0])
        for ev in self._collect_timer_events():
            candidates.append(ev[0])
        for rt in self._loaded.values():
            for wd in rt.watchdogs.values():
                ev = wd.next_event()
                if ev is not None:
                    candidates.append(ev)
        return candidates

    def attach_external(self, peripheral, handler):
        """Attach a callable handler for an external peripheral escape hatch."""
        rt = self._loaded.get(peripheral)
        if rt is None or rt.external is None:
            fail(f"peripheral {peripheral!r} is not declared external")
        if not callable(handler):
            fail("external handler must be callable")
        self._external_handlers[peripheral] = handler

    def drain_log_events(self):
        out = self.log_events
        self.log_events = []
        return out

    def drain_irq_edges(self):
        out = self.irq_edges
        self.irq_edges = []
        return out

    def step_to(self, cycle):
        self._step_to(cycle, defer_irq_at_target=False)

    def write(self, offset, data, size=4, cycle=None):
        if cycle is None:
            cycle = self.cycle
        self._step_to(cycle, defer_irq_at_target=True)
        event_kind = "write"
        reg, rel = self.model._lookup(offset, size)
        if reg is None:
            status, event = self.model.write(offset, data, size)
            self._recompute_irq(cycle)
            return status, event
        rt = self._loaded.get(reg.peripheral)
        if rt is not None and rt.external is not None:
            return self._external_access(rt, "write", reg, offset, size,
                                         data, None, cycle, event_kind)
        status, event = self.model.write(offset, data, size)
        if status != 0:
            self._recompute_irq(cycle)
            return status, event
        val = data & ((1 << (size * 8)) - 1)
        env = {"val": val, "reg": reg.offset, "cycle": cycle,
               "engine": self}
        if rt is not None:
            # Baseline write has already updated the register bank; synchronize
            # timer/watchdog state and apply bus-write kick semantics.
            self._sync_periph_after_write(rt, reg, val, env, cycle,
                                          bus_write=True)
            fired = []
            for rule in rt.on_write:
                if rule.reg.name != reg.name:
                    continue
                if rule.when.eval(env):
                    fired.append(rule.name)
                    delay = choose_delay(rule.delay_bounds, self.bound)
                    self._log({
                        "event": "rule_fired", "hook": "on_write",
                        "peripheral": rt.name, "register": reg.name,
                        "rule": rule.name, "cycle": cycle,
                        "delay_cycles": delay,
                        "source": rule.source,
                        "assumed": rule.assumed,
                    })
                    for spec in rule.actions:
                        eff = _instantiate_effect(spec, self, env, cycle)
                        self._schedule_or_apply(
                            eff, choose_delay(spec.delay_bounds, self.bound),
                            cycle, rule_label=rule.name)
            if fired:
                event["behavior_rules"] = fired
            self._recompute_irq(cycle)
        return status, event

    def read(self, offset, size=4, cycle=None):
        if cycle is None:
            cycle = self.cycle
        self._step_to(cycle, defer_irq_at_target=True)
        reg, rel = self.model._lookup(offset, size)
        if reg is None:
            data, status, event = self.model.read(offset, size)
            self._recompute_irq(cycle)
            return data, status, event
        rt = self._loaded.get(reg.peripheral)
        if rt is not None and rt.external is not None:
            return self._external_access(rt, "read", reg, offset, size,
                                         None, rel, cycle, "read")
        data, status, event = self.model.read(offset, size)
        if status == 0 and rt is not None and not event.get("write_only"):
            env = {"val": data, "reg": reg.offset, "cycle": cycle,
                   "engine": self}
            full_mask = (1 << reg.size_bits) - 1
            new_data = data
            override = False
            fired = []
            for rule in rt.on_read:
                if rule.reg.name != reg.name:
                    continue
                if not rule.when.eval(env):
                    continue
                fired.append(rule.name)
                delay = choose_delay(rule.delay_bounds, self.bound)
                self._log({
                    "event": "rule_fired", "hook": "on_read",
                    "peripheral": rt.name, "register": reg.name,
                    "rule": rule.name, "cycle": cycle,
                    "delay_cycles": delay,
                    "source": rule.source,
                    "assumed": rule.assumed,
                })
                if rule.return_expr is not None:
                    full_val = rule.return_expr.eval(env) & full_mask
                    new_data = (full_val >> (rel * 8)) & (
                        (1 << (size * 8)) - 1)
                    override = True
                effects = []
                if rule.clear_spec is not None:
                    kind, val = rule.clear_spec
                    if kind == "const":
                        mask = val
                    else:
                        mask = val.eval(env)
                    mask &= full_mask
                    target = TargetSpec(rt, "register", reg=reg,
                                        label=reg.name)
                    effects.append(Effect(
                        "andnot", target, value=mask,
                        op_label="clear_bits", rule_label=rule.name,
                        source=rule.source, assumed=rule.assumed))
                for target, step_spec in rule.inc_actions:
                    kind, val = step_spec
                    step = val if kind == "const" else val.eval(env)
                    effects.append(Effect(
                        "inc", target, step=step & target.local_mask,
                        op_label="auto_inc", rule_label=rule.name,
                        source=rule.source, assumed=rule.assumed))
                for spec in rule.set_actions:
                    effects.append(_instantiate_effect(spec, self, env,
                                                       cycle))
                for eff in effects:
                    self._schedule_or_apply(eff, delay, cycle,
                                            rule_label=rule.name)
            if fired:
                event["behavior_rules"] = fired
            if override:
                event["data"] = new_data
                data = new_data
            self._recompute_irq(cycle)
        elif status == 0:
            self._recompute_irq(cycle)
        else:
            self._recompute_irq(cycle)
        return data, status, event

    def read_register_by_name(self, peripheral, register):
        """Test/verification helper: read a named register at the current cycle."""
        rt = self._loaded.get(peripheral)
        if rt is None:
            fail(f"no behavior section for peripheral {peripheral!r}")
        reg = rt.registers.get(register)
        if reg is None:
            fail(f"unknown register {peripheral}.{register}")
        if reg.offset_in_window is None:
            return reg.value
        data, status, _ = self.read(int(reg.offset_in_window), reg.size,
                                    self.cycle)
        return data if status == 0 else None

    def irq_level(self, line):
        return self.irq_levels.get(line, 0)

    # ---- external escape hatch --------------------------------------
    def _external_access(self, rt, kind, reg, offset, size, data, rel,
                         cycle, event_kind):
        handler = self._external_handlers.get(rt.name)
        if handler is not None:
            result = handler(self, rt, kind, reg, offset, size, data, cycle)
            if isinstance(result, tuple):
                return result
            fail(f"external handler for {rt.name} returned an invalid result")
        detail = (f"external peripheral {rt.name} ({rt.external}) is not "
                  "attached to a bridge")
        self._log({
            "event": "external_not_attached", "peripheral": rt.name,
            "external": rt.external, "cycle": cycle, "access": kind,
            "register": reg.name, "status": 1,
        })
        event = {
            "event": event_kind, "peripheral": rt.name,
            "register": reg.name, "offset": offset, "size": size,
            "status": 1, "error": "external_not_attached",
            "external": rt.external, "detail": detail,
        }
        if kind == "write":
            event["data"] = data & ((1 << (size * 8)) - 1)
            return 1, event
        return 0, 1, event

    # ---- scheduler ---------------------------------------------------
    def _log(self, event):
        self.log_events.append(event)

    def _step_to(self, cycle, defer_irq_at_target=False):
        if cycle < self.cycle:
            fail(f"virtual cycle moved backwards from {self.cycle} to "
                 f"{cycle}")
        target = cycle
        while True:
            timer_events = self._collect_timer_events()
            wd_events = []
            for rt in self._loaded.values():
                for wd in rt.watchdogs.values():
                    ev = wd.next_event()
                    if ev is not None:
                        wd_events.append((ev, wd))
            pending_events = []
            if self._pending:
                pending_events.append(self._pending[0][0])
            candidates = [ev[0] for ev in timer_events] + \
                [ev for ev, _ in wd_events] + pending_events
            candidates = [c for c in candidates if c >= self.cycle]
            has_events = bool(candidates and min(candidates) <= target)
            nxt = min(candidates) if has_events else target
            self._advance_timers(nxt)
            self.cycle = nxt
            if not has_events:
                if not (defer_irq_at_target and target > 0):
                    self._recompute_irq(nxt)
                return
            # Apply hardware timer/watchdog transitions at nxt.
            for ev_cycle, timer, kind in timer_events:
                if ev_cycle != nxt:
                    continue
                if kind == "pending_set":
                    timer.pending = True
                    timer.apply_expiry(self)
                elif kind == "pending_clear":
                    timer.pending = False
                else:  # expire
                    period = timer.get_period()
                    if period > 0 and timer.counter >= period and \
                            not timer.done:
                        timer.apply_expiry(self)
            for ev_cycle, wd in wd_events:
                if ev_cycle == nxt:
                    self._fire_watchdog(wd, nxt)
            # Apply delayed effects due at nxt in scheduling order.
            while self._pending and self._pending[0][0] <= nxt:
                due, seq, eff = heapq.heappop(self._pending)
                self._apply_effect(eff, max(due, nxt))
            self._sync_all_after_mutations(nxt)
            if not defer_irq_at_target or nxt < target:
                self._recompute_irq(nxt)
            if nxt == target:
                return

    def _advance_timers(self, target):
        for rt in self._loaded.values():
            for timer in rt.timers.values():
                timer.advance_to(target, self)
                timer.sync_counter_to_regs()

    def _schedule_or_apply(self, effect, delay, cycle, rule_label):
        if delay <= 0:
            self._apply_effect(effect, cycle)
        else:
            fire = cycle + delay
            self._seq += 1
            heapq.heappush(self._pending, (fire, self._seq, effect))
            self._log({
                "event": "action_scheduled",
                "peripheral": effect.target.runtime.name,
                "op": effect.op_label,
                "target": effect.target.label,
                "rule": rule_label,
                "cycle": cycle,
                "fire_cycle": fire,
                "delay_cycles": delay,
            })

    def _apply_effect(self, effect, cycle):
        target = effect.target
        if target.kind == "timer_pending":
            old = 1 if target.timer.pending else 0
            self._apply_local_value(target, effect, old)
            new = 1 if target.timer.pending else 0
            effect_value = new
            self._log({
                "event": "action_applied",
                "peripheral": target.runtime.name,
                "op": effect.op_label,
                "target": target.label,
                "rule": effect.rule_label,
                "cycle": cycle,
                "value": effect_value,
                "changed": new != old,
            })
            self._sync_effect_target(effect, cycle, None)
            return
        reg = target.reg
        old_reg = reg.value
        old_local = (old_reg >> target.shift) & target.local_mask
        new_local, applied = self._apply_local_value(target, effect, old_local)
        reg.value = (old_reg & ~target.reg_mask) | (
            (new_local & target.local_mask) << target.shift)
        self._log({
            "event": "action_applied",
            "peripheral": target.runtime.name,
            "op": effect.op_label,
            "target": target.label,
            "rule": effect.rule_label,
            "cycle": cycle,
            "value": applied,
            "changed": reg.value != old_reg,
        })
        self._sync_effect_target(effect, cycle, reg.name)

    def _apply_local_value(self, target, effect, old):
        mode = effect.mode
        if mode == "inc":
            new = (old + effect.step) & target.local_mask
            applied = new
        elif mode == "or":
            new = (old | effect.value) & target.local_mask
            applied = effect.value
        elif mode == "andnot":
            new = old & ~effect.value & target.local_mask
            applied = effect.value
        elif mode == "xor":
            new = (old ^ effect.value) & target.local_mask
            applied = effect.value
        elif mode == "replace":
            allowed = effect.allowed & target.local_mask
            val = effect.value & target.local_mask
            new = (old & ~allowed) | (val & allowed)
            applied = val & allowed
        else:
            fail(f"internal: bad effect mode {mode}")
        if target.kind == "timer_pending":
            target.timer.pending = bool(new & 1)
        else:
            target.set_local(new)
        return new & target.local_mask, applied

    def _sync_effect_target(self, effect, cycle, mutated_reg):
        rt = effect.target.runtime
        self._sync_periph_after_mutation(rt, cycle,
                                         mutated_reg=mutated_reg)

    def _sync_all_after_mutations(self, cycle):
        for rt in self._loaded.values():
            self._sync_periph_after_mutation(rt, cycle)

    def _sync_periph_after_write(self, rt, reg, val, env, cycle, bus_write):
        # Timer counter loads and compare clears.
        for timer in rt.timers.values():
            if timer.last_cycle != cycle:
                timer.last_cycle = cycle
            counter_regs = {timer.counter_ref.reg_name}
            if timer.counter_hi_ref is not None:
                counter_regs.add(timer.counter_hi_ref.reg_name)
            if reg.name in counter_regs:
                timer.load_counter_from_regs()
                timer.sync_counter_to_regs()
                if timer.mode in ("periodic", "oneshot"):
                    timer.done = False
            if timer.mode == "compare":
                cmp_regs = {timer.compare_ref.reg_name}
                if timer.compare_hi_ref is not None:
                    cmp_regs.add(timer.compare_hi_ref.reg_name)
                if reg.name in cmp_regs:
                    timer.pending = False
            elif timer.period_ref is not None and \
                    reg.name == timer.period_ref.reg_name:
                timer.done = False
        # Watchdog enable/timeout/kick.
        for wd in rt.watchdogs.values():
            kick = bool(wd.kick_write.eval(env)) if bus_write else False
            timeout_changed = reg.name == wd.timeout_ref.reg_name
            self._sync_watchdog(wd, cycle, kick=kick,
                                rearm_timeout=timeout_changed)

    def _sync_periph_after_mutation(self, rt, cycle, mutated_reg=None):
        # Actions mutated registers directly; synchronize timer counters and
        # watchdog enable/timeout state without evaluating kick expressions.
        for timer in rt.timers.values():
            if timer.last_cycle != cycle:
                timer.last_cycle = cycle
            counter_regs = {timer.counter_ref.reg_name}
            if timer.counter_hi_ref is not None:
                counter_regs.add(timer.counter_hi_ref.reg_name)
            if mutated_reg in counter_regs:
                timer.load_counter_from_regs()
                timer.sync_counter_to_regs()
                if timer.mode in ("periodic", "oneshot"):
                    timer.done = False
            if timer.mode == "compare":
                cmp_regs = {timer.compare_ref.reg_name}
                if timer.compare_hi_ref is not None:
                    cmp_regs.add(timer.compare_hi_ref.reg_name)
                if mutated_reg in cmp_regs:
                    timer.pending = False
            elif timer.period_ref is not None and \
                    mutated_reg == timer.period_ref.reg_name:
                timer.done = False
        for wd in rt.watchdogs.values():
            rearm = (mutated_reg == wd.timeout_ref.reg_name)
            self._sync_watchdog(wd, cycle, kick=False, rearm_timeout=rearm)

    def _sync_watchdog(self, wd, cycle, kick, rearm_timeout):
        enabled = wd.enabled(self)
        timeout = wd.timeout()
        if not enabled:
            wd.armed = False
            wd.expiry_cycle = None
            return
        if kick:
            if timeout > 0:
                wd.armed = True
                wd.expiry_cycle = cycle + timeout
                wd.expired = False
            else:
                wd.armed = False
                wd.expiry_cycle = None
            return
        if timeout <= 0:
            wd.armed = False
            wd.expiry_cycle = None
            return
        if rearm_timeout:
            wd.armed = True
            wd.expiry_cycle = cycle + timeout
            wd.expired = False
            return
        if not wd.armed and not wd.expired:
            wd.armed = True
            wd.expiry_cycle = cycle + timeout

    def _fire_watchdog(self, wd, cycle):
        wd.armed = False
        wd.expiry_cycle = None
        wd.expired = True
        self._log({
            "event": "watchdog_expire",
            "peripheral": wd.runtime.name,
            "watchdog": wd.name,
            "cycle": cycle,
            "reason": wd.expire.event or "watchdog_reset",
        })
        if wd.expire.event:
            self._log({
                "event": "behavior_event",
                "name": wd.expire.event,
                "peripheral": wd.runtime.name,
                "watchdog": wd.name,
                "cycle": cycle,
            })
        env = {"val": 0, "reg": 0, "cycle": cycle, "engine": self}
        for spec in wd.expire.actions:
            eff = _instantiate_effect(spec, self, env, cycle)
            self._schedule_or_apply(eff, choose_delay(spec.delay_bounds,
                                                      self.bound),
                                    cycle, rule_label=wd.name)

    def _emit_timer_expire(self, timer, cycle):
        self._log({
            "event": "timer_expire",
            "peripheral": timer.runtime.name,
            "timer": timer.name,
            "mode": timer.mode,
            "count": timer.counter,
            "cycle": cycle,
        })
        if timer.expire.event:
            self._log({
                "event": "behavior_event",
                "name": timer.expire.event,
                "peripheral": timer.runtime.name,
                "timer": timer.name,
                "cycle": cycle,
            })
        env = {"val": 0, "reg": 0, "cycle": cycle, "engine": self}
        for spec in timer.expire.actions:
            eff = _instantiate_effect(spec, self, env, cycle)
            self._schedule_or_apply(eff, choose_delay(spec.delay_bounds,
                                                      self.bound),
                                    cycle, rule_label=timer.name)

    def _recompute_irq(self, cycle):
        levels = {line: 0 for line in self.irq_levels}
        reasons = {line: [] for line in self.irq_levels}
        env = {"val": 0, "reg": 0, "cycle": cycle, "engine": self}
        for rt in self._loaded.values():
            for rule in rt.irq_rules:
                if rule["when"].eval(env):
                    line = rule["line"]
                    levels[line] = 1
                    reasons[line].append(rule["where"])
        for line in sorted(self.irq_levels):
            old = self.irq_levels[line]
            new = levels.get(line, 0)
            if new != old:
                self.irq_levels[line] = new
                edge = {
                    "event": "irq_edge",
                    "line": line,
                    "level": new,
                    "cycle": cycle,
                    "reason": "behavior_irq",
                    "rules": reasons.get(line, []),
                }
                self._log(edge)
                self.irq_edges.append({
                    "line": line, "level": new, "cycle": cycle,
                    "reason": "behavior_irq",
                })


def load_engine(regs_path, behavior_path, bound="min"):
    """Convenience helper for standalone tools/tests."""
    import svd_stub_peer
    with open(regs_path, encoding="utf-8") as f:
        regs = json.load(f)
    model = svd_stub_peer.RegisterModel(regs)
    return BehaviorEngine(model, behavior_path, bound=bound)
