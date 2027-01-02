<!-- Copyright (c) 2026 jrvrc -->
<!-- SPDX-License-Identifier: Apache-2.0 -->
# Peripheral behavior description format (`behavior.toml`)

Copyright (c) 2026 jrvrc. SPDX-License-Identifier: Apache-2.0.

This document is the strict reference for the declarative peripheral behavior
format (`version = 1`) executed by `scripts/behavior_engine.py` and consumed by
`scripts/svd_stub_peer.py --behavior <file.toml>`. It is the third pillar of
the 3-TOML microcontroller architecture:

1. `chip.toml` / `regs.json` — what registers exist (`svd2vecu.py`);
2. `timing.toml` — how many cycles instructions/memory take (`datasheet2timing`);
3. `behavior.toml` — how peripheral register writes, timers, watchdogs and
   interrupt lines behave (`datasheet2periph`).

`behavior_engine.py` uses only the Python standard library. Expressions are
parsed with `ast` and evaluated by a strict allowlist walker; there is no
`eval()`, `exec()` or dynamic import anywhere in the executable path.
Every rule carries the same `source` / `assumed` / `[min, max]` provenance
philosophy as `timing.toml`.

## Top-level keys

| Key | Type | Meaning |
|---|---|---|
| `version` | integer, required | Must be `1`. |
| `source` | string, optional | Default provenance inherited by rules that omit `source`. |
| `assumed` | bool, optional (default `false`) | Default assumption flag inherited by rules. |
| `license` | string, optional | License label for the behavior description itself. |
| `peripheral` | table, required | One `[peripheral.<NAME>]` table per described peripheral. |

Unknown top-level or section keys, wrong types, duplicate names and missing
provenance are errors. A peripheral name must exist in the matching
`regs.json`; every referenced register and field must exist in that peripheral.

## `[peripheral.<NAME>]`

Allowed keys: `external`, `on_write`, `on_read`, `timer`, `watchdog`, `irq`,
`source`, `assumed`.

Peripheral state is the register bank loaded from `regs.json`, which preserves
the SVD register semantics (reset values, RO/RW/WO, W1C, write-once,
sub-word accesses). Behavior rules mutate that same register state.

### External escape hatch

```toml
[peripheral.COMPLEX]
external = "silkit:complex_periph"   # or "systemc:complex_periph"
```

`external` must match `^(silkit|systemc):[A-Za-z0-9_.-]+$`. An external
peripheral may not also define `on_write`, `on_read`, `timer`, `watchdog` or
`irq` rules. The description validates and loads cleanly; if the peer has no
attached bridge, accesses return a clear `external_not_attached` error and log
event instead of failing silently. `BehaviorEngine.attach_external()`
registers an optional Python handler for offline tests/tools.

## Expressions (safe AST allowlist)

Expressions are strings up to 1024 characters and 256 AST nodes.

Allowed constructs:

- integer/boolean constants (`true`, `false`, decimal or `0x…` integers);
- special variables:
  - `val` — raw written/access value (zero-extended for the access size);
  - `reg` — numeric byte offset of the accessed register within its peripheral;
  - `cycle` — current virtual cycle;
- register state:
  - a bare register name (for example `WDOG_KICK`) is its byte offset constant;
  - `REG.value` is the current full register value;
  - `REG.FIELD` is the current field value (shifted and masked to its width);
- timer/watchdog pseudo state:
  - `TIMER.pending`, `TIMER.count`, `TIMER.compare`, `TIMER.active`;
  - `WATCHDOG.expired`, `WATCHDOG.remaining`, `WATCHDOG.armed`;
- operators: `+ - * // % << >> & | ^`, unary `- + ~ not`, boolean `and`/`or`,
  comparisons `== != < <= > >=`, parentheses, and `x if cond else y`.

Arithmetic and bitwise results are normalized to unsigned 64-bit values;
boolean/comparison results are `0` or `1`. Shift counts must be `0..63`.
Division/modulo by zero and out-of-range shift counts are runtime errors.

Rejected constructs include calls, lambdas, comprehensions, subscripts,
strings, floats, arbitrary attribute chains and dunder attributes (for example
`__import__`, `eval`, `__class__`). Unknown identifiers/fields are rejected at
load time.

## Provenance, bounds and conflicts

Every `on_write`, `on_read`, `timer`, `watchdog` and `irq` rule requires a
provenance source: either its own `source` (non-empty string), its own
`sources` array, or a top-level inherited `source`. `assumed` is a boolean and
inherits the top-level value.

- `kind = "range"` (default): ordinary rule; `source` is normally a
  paraphrased rule or a `[p.<page> #<hash>]` reference (see
  `scripts/check_sources.py` and `scripts/redact_sources.py`).
- `kind = "conflict"`: the rule cites contradictory documentation; `sources`
  must contain at least two non-empty entries covering both readings and the
  `delay_cycles` range spans them. The engine never silently picks one reading:
  `--bound min|mid|max` (or the API `bound`) selects the low bound, midpoint
  `(min+max)//2`, or high bound deterministically.

## `delay_cycles`

Accepted forms are a non-negative integer or `{ min = <int>, max = <int> }`
with `0 <= min <= max <= 2147483647`. Rules and actions may carry their own
`delay_cycles`; an action-level value overrides the rule-level value.
Delayed actions are evaluated (including expression values) when the rule
fires and their state mutation is scheduled for `current_cycle + delay`.
`--bound min|mid|max` selects the concrete delay for every range.

## `[[peripheral.<NAME>.on_write]]`

```toml
[[peripheral.SYSCTRL.on_write]]
name = "command_trigger_delayed_lock"   # optional unique rule name
reg = "COMMAND"
when = "(val & 1) != 0"                 # optional, default "1"
delay_cycles = { min = 4, max = 6 }
source = "paraphrased handshake rule"
assumed = true

[[peripheral.SYSCTRL.on_write.actions]]
op = "set"
target = "STATUS.LOCKED"
```

Required keys: `reg`, `actions`, provenance. Optional: `name`, `when`,
`delay_cycles`, `source`, `sources`, `kind`, `assumed`.

Order of a bus write at virtual cycle `C`:

1. advance timers/watchdogs/delayed effects to `C`;
2. apply the normal `regs.json` write semantics;
3. synchronize timer counter/compare state and watchdog enable/timeout/kick
   state (watchdog `kick_write` is evaluated with the write's `reg`/`val`);
4. evaluate matching `on_write` rules in file order against the current state;
5. apply immediate (`delay = 0`) actions or schedule delayed ones at `C + D`;
6. recompute IRQ lines.

Actions never recursively trigger `on_write` rules.

### Actions

Each action table accepts `op`, `target`, optional `value`, optional
`delay_cycles`, optional `source`/`assumed`. `target` is a register
(`"COUNTER"`), a field (`"STATUS.LOCKED"`), or a timer pseudo target
(`"TIMER.pending"`). `value` is an integer or safe expression. The target width
masks the value.

| `op` | Semantics |
|---|---|
| `set` | OR `value` bits into the target (default: all target bits). |
| `clear` | Clear `value` bits in the target (default: all target bits). |
| `toggle` | XOR `value` bits into the target (default: all target bits). |
| `copy` | Replace the whole target width with `value` (raw internal state, ignores bus access masks). |
| `write` | Replace `value` bits within the target's writable mask (RO fields/registers unchanged). |

All ops except `write` may mutate read-only internal state (as hardware would);
`write` respects the register/field write mask. `copy` and `write` require
`value`.

## `[[peripheral.<NAME>.on_read]]`

```toml
[[peripheral.SYSCTRL.on_read]]
name = "timer_status_read_to_clear"
reg = "TIMER_STATUS"
when = "1"
clear_bits = ["PENDING"]
# or clear_bits = "0xff00" or clear_bits = "REG.FIELD | 1"
return_expr = "REG.FIELD | 0x10"        # optional data override
auto_inc = { target = "TIMER_COUNT.COUNT", step = 2 }   # optional
set = [{ target = "STATUS.LOCKED", value = "1" }]       # optional
delay_cycles = 0
source = "paraphrased read behavior"
assumed = true
```

Required: `reg`, provenance. Optional: `name`, `when`, `return_expr`,
`clear_bits`, `auto_inc`, `set`, `delay_cycles`, `source`/`sources`/`kind`/
`assumed`.

For a successful mapped read at cycle `C`, the returned value is the
before-effect register value (so read-to-clear returns the old bits), unless
`return_expr` overrides it. Side effects are applied immediately or scheduled
at `C + delay`:

- `clear_bits`: integer mask, safe expression mask, or array of field names in
  the same register;
- `auto_inc`: target string or `{ target, step }`; adds `step` (default 1)
  modulo the target width;
- `set`: array (or single table) of action tables with default `op = "set"`.

Write-only reads with `--wo-read zero` skip `on_read` rules; unmapped accesses
return the normal peer error.

## `[[peripheral.<NAME>.timer]]`

```toml
[[peripheral.SYSCTRL.timer]]
name = "TIMER"
enable = "TIMER_CTRL.ENABLE != 0"
mode = "periodic"                 # periodic | oneshot | compare
counter_reg = "TIMER_COUNT.COUNT"
period_reg = "TIMER_PERIOD.PERIOD"  # or period = <positive int>
prescaler_reg = "TIMER_PRESCALE"    # optional
on_expire = { event = "timer_expire",
              actions = [{ op = "set", target = "TIMER_STATUS.PENDING" }] }
source = "paraphrased timer behavior"
assumed = true
```

Timer names must be unique and must not collide with register names.

- `periodic` / `oneshot`: the counter increments when `enable` is true,
  optionally every `prescaler_reg + 1`-th cycle (value 0 is treated as 1).
  Reaching the period resets the counter (`periodic` keeps running,
  `oneshot` stops until re-enabled or its counter/period is written) and fires
  `on_expire`.
- `compare`: `counter_reg` (plus optional `counter_hi_reg`) forms a 64/32-bit
  up-counter; `compare_reg` (plus optional `compare_hi_reg`) is the compare
  register. Writes to counter/compare registers load/update the modeled state
  and writes to the compare register clear `pending` for that cycle, matching
  the registered hardware output. The default `pending` is the documented
  level semantics `counter >= compare`, updated once per cycle from the
  pre-edge state (so a crossing raises `pending` one cycle after the counter
  reaches the compare value). `latch_until_compare_write = true` is available
  only for compare timers and models hardware that keeps `pending` asserted
  until the compare register is written; it must be documented with provenance
  when used.
- Counter mirrors are kept in sync in the `regs.json` register bank so reads
  observe the current counter value.
- `on_expire` accepts:
  - a string event name, e.g. `"timer_compare"`;
  - an array of action tables;
  - a table `{ event = "...", actions = [...] }` (at least one required).
- `period_reg`, `period` are mutually exclusive; compare mode rejects them.
  Counter/compare widths must agree when high halves are used.

## `[[peripheral.<NAME>.watchdog]]`

```toml
[[peripheral.SYSCTRL.watchdog]]
name = "WDOG"
enable = "WDOG_CTRL.ENABLE != 0"
timeout_reg = "WDOG_TIMEOUT.TIMEOUT"
kick_write = "reg == WDOG_KICK and (val & 1) != 0"
on_expire = { event = "watchdog_reset",
              actions = [{ op = "set", target = "WDOG_STATUS.EXPIRED" }] }
source = "paraphrased watchdog behavior"
assumed = true
```

Required: `name` (unique), `timeout_reg`, `kick_write`, `on_expire`,
provenance. Optional: `enable` (default `"1"`).

- When enabled with a nonzero timeout value, the watchdog arms at
  `current_cycle + timeout`.
- A write for which `kick_write` evaluates true reloads the countdown from
  `timeout_reg` and clears the expired state. Writing `timeout_reg` while
  enabled re-arms with the new value.
- If the countdown reaches zero, the watchdog raises its `event` (for example
  `watchdog_reset`) and executes `on_expire.actions` at that exact virtual
  cycle. Disabling disarms it. A timeout value of 0 disables arming.

## `[[peripheral.<NAME>.irq]]`

```toml
[[peripheral.SYSCTRL.irq]]
line = 12
when = "CTRL.IRQ_EN != 0 and TIMER_STATUS.PENDING != 0"
source = "paraphrased interrupt rule"
assumed = true
```

`line` must be an integer 0–1023 that is declared as an interrupt value in
`regs.json`. Multiple IRQ rules on one line are OR-ed. The line level is
re-evaluated after every state change (event, write, read side effect). On a
level transition the engine records an `irq_edge` log event and `svd_stub_peer.py`
emits an asynchronous `RP_MSG_INTERRUPT` frame (`irq:u32, level:u32,
cycle:u64, ns:u64`) with the exact virtual cycle and nanoseconds. The peer
never sleeps on host wall-clock time for behavior timing.

## Virtual-cycle scheduling and logging

The engine is a discrete-event scheduler:

- `step_to(cycle)` advances timers/watchdogs and applies all delayed effects,
  expirations and IRQ transitions in chronological order up to `cycle`;
  `next_event_cycle()` reports the earliest future event.
- Timers, watchdogs and delayed effects are handled at their exact cycle;
  multiple events at the same cycle are processed in deterministic order:
  due delayed effects (scheduling order), timer transitions/expirations,
  watchdog expirations, then IRQ recomputation.
- `svd_stub_peer.py` calls the engine with the QEMU plugin's exact `cycle`
  timestamp from READ/WRITE/SYNC frames.
- JSONL log events include `rule_fired`, `action_scheduled`, `action_applied`,
  `timer_expire`, `watchdog_expire`, `behavior_event`, `irq_edge`, `external_not_attached`
  and `interrupt`, in addition to the symbolic register access events.

## Non-goals and safety boundary

This DSL intentionally covers simple MMIO-visible behavior: program-visible
delayed effects, latching/clear-on-read status, periodic/oneshot/compare
timers, watchdogs and interrupt lines. It is **not** a replacement for full
RTL/SystemC models of DMA engines, USB, Ethernet, CAN-FD, bus masters with
arbitration, FIFO protocols, power sequencing or analog behavior. Use the
`external = "silkit:..." | "systemc:..."` escape hatch for those and attach a
real external model. The DSL never executes arbitrary code and cannot read or
write host files or memory.

## Validation tools

- `python3 scripts/check_behavior.py` — no-QEMU/Verilator unit, negative,
  security, provenance and socket-protocol checks (also run by
  `scripts/ci_fast.sh`).
- `bash scripts/test_behavior_demo.sh` — end-to-end `openvecu-generic` +
  `svd_stub_peer.py --behavior` test with the bare-metal
  `fw_rp/behavior_probe.elf`.
- `bash scripts/validate_behavior_rtl.sh` — differential replay of a scripted
  trace against the real Verilator Ibex example timer RTL, comparing every
  read value and exact IRQ cycle.
