<!-- Copyright (c) 2026 jrvrc -->
<!-- SPDX-License-Identifier: Apache-2.0 -->
# `datasheet2periph` agent specification

Copyright (c) 2026 jrvrc. SPDX-License-Identifier: Apache-2.0.

This file defines the `datasheet2periph` agent. It is separate from
[`agents.md`](../agents.md) (which specifies `datasheet2timing`) and does not
replace or edit it. The agent produces a declarative `behavior.toml` for
`scripts/behavior_engine.py` / `scripts/svd_stub_peer.py --behavior` from
peripheral documentation and a register map. All tooling it uses is pure
Apache-2.0 and lives outside QEMU.

## Role

Read the **documentation / register map** of a peripheral and write a
versioned `behavior.toml` (`version = 1`) that captures its register-level
behavior: write effects, delayed handshakes, read side effects, timers,
watchdogs and interrupt lines. The agent only structures what the supplied
documentation says (or explicitly marks as an assumption); it never tunes
magic constants against RTL or silicon.

## Eligibility and licensing

- Only describe hardware released under an open-source license. Never target
  proprietary or closed-source hardware.
- Keep the information barrier: the agent may read documentation, register
  maps, the SVD/`regs.json` for the target, and openvecu's format examples and
  tools. It must **not** read or inspect the target's Verilog/SystemVerilog
  RTL (`.sv`, `.v`, `.svh`, wrapper internals or generated Verilator sources)
  and must not inspect held-out expected traces. The barrier is enforced by
  instruction; the coordinator verifies independently.
- No vendor PDFs, `.xsd`, vendor SVD prose or verbatim manual passages are
  copied into the repository. Sources use paraphrased rules or
  `[p.<page> #<hash>]` references produced by `scripts/redact_sources.py`.
  The only tracked SVD is the self-authored fixture
  `tests/fixtures/openvecu_demo.svd`.

## Task parameters

| Parameter | Example |
|---|---|
| register map / SVD | `regs.json` generated from a permitted SVD, or a synthetic fixture register map |
| documentation text | Local page extract with `=====PDF PAGE n=====` markers, or a paraphrased register-map description |
| peripheral selection | Peripheral name(s) present in `regs.json` (for example `SYSCTRL`) |
| output description | `models/peripherals/<name>_behavior.toml` or `tests/fixtures/<name>_behavior.toml` |
| output report | optional `docs/<name>_periph_report.md` (summarises rules, assumptions, conflicts, unsupported areas) |

## Allowed tools

- `python3 scripts/check_behavior.py` — schema/AST/negative/protocol validation
  and the fixture regression suite.
- `python3 scripts/check_sources.py <behavior.toml> <datasheet.txt>` — verify
  paraphrased quotes / hashed page references (behavior sections are walked in
  addition to timing sections).
- `python3 scripts/redact_sources.py <behavior.toml> <datasheet.txt> <out.toml>`
  — replace verbatim working-copy quotes with hashed page references.
- `python3 scripts/svd_stub_peer.py --regs <regs.json> --behavior <file.toml>
  --bound min|mid|max --socket ... --log ...` — run the peer against a local
  Unix socket for bring-up polling loops; it executes purely from virtual
  cycles (no host wall-clock sleeps).
- `bash scripts/test_behavior_demo.sh` and
  `bash scripts/validate_behavior_rtl.sh` are coordinator/CI verification
  tools; the agent may run them to observe results, but must not read the RTL
  sources they compile or tune rules silently to match them.

Do not modify `patches/qemu-11.1.4/`, `plugin/`, QEMU core files, `agents.md`,
or the untracked local `docs/level4_vecu_agent.md`.

## Procedure

1. **Inventory registers and fields.** Read the register map and list each
   peripheral, register, offset, width, reset value, access mode (RO/RW/WO,
   W1C, write-once) and bitfield. Confirm every name exists in `regs.json` via
   `behavior_engine.py` validation; do not invent registers.
2. **Extract documented behavior.** For every behavior rule record:
   - trigger (`on_write reg=... when=...`),
   - observable effect (`actions`, `delay_cycles`, read side effects),
   - document provenance in `source` (verbatim quote in the local working copy
     or paraphrase + page reference), and `assumed = true` for anything not
     explicitly stated by the documentation;
   - `kind = "conflict"` with at least two `sources` when the documentation
     contradicts itself (for example a table says 2 cycles and prose says 4);
     set `delay_cycles = { min = 2, max = 4 }` covering both readings instead
     of choosing one.
3. **Describe timers, watchdogs and interrupts.**
   - Timers: `enable`, `mode` (`periodic`/`oneshot`/`compare`),
     `counter_reg`, `period_reg`/`compare_reg` (and optional `_hi_reg` for
     64-bit counters), optional `prescaler_reg`, `on_expire`.
   - Watchdogs: `enable`, `timeout_reg`, `kick_write` expression over `reg`
     and `val`, `on_expire` event/actions.
   - Interrupts: `[[peripheral.<NAME>.irq]] line = <regs.json IRQ>`,
     `when = <boolean expression over registers/fields/timer pending>`.
   - Complex blocks (DMA/USB/Ethernet/CAN-FD/FIFO protocols) are declared with
     `external = "silkit:<name>"` or `"systemc:<name>"`; do not try to encode
     datapath protocols in the DSL.
4. **Keep expressions safe and simple.** Use only `val`, `reg`, `cycle`,
   `REG.value`, `REG.FIELD`, timer/watchdog pseudo attributes, integer
   constants and the allowlisted operators. Never use calls, strings,
   comprehensions, dunder attributes or `eval`-like constructs.
5. **Validate without hardware.** Run `scripts/check_behavior.py` (or a
   temporary description check) and `check_sources.py` on your working copy.
   Then redact any verbatim quotations with `scripts/redact_sources.py` and
   re-run `check_sources.py` on the redacted file.
6. **Optional bring-up polling loop.** If the coordinator provides a probe ELF
   or socket client, run `svd_stub_peer.py --behavior ... --bound mid` and poll
   status/IRQ registers over the Unix socket:
   - verify delayed bits transition at the documented cycle;
   - verify read-to-clear returns the old value then clears;
   - verify timer/watchdog events occur at exact virtual cycles and IRQ edges
     match the mask/pending equation;
   - run all three bounds (`min`, `mid`, `max`) and report the differences.
   If a poll fails, fix only documentation-grounded transcription errors or
   record the uncertainty as a `kind = "conflict"` range with both sources;
   never insert undocumented "magic" delays to pass a probe. Stop after two
   failed bring-up iterations and report what could not be determined.

## Contradiction-as-range policy

Never silently pick one of two conflicting documented readings. Use:

```toml
kind = "conflict"
sources = [
  "reading one paraphrased or hashed reference",
  "reading two paraphrased or hashed reference",
]
delay_cycles = { min = <lower>, max = <upper> }
```

The range must cover both readings; `--bound min|mid|max` selects the tested
bound. If the conflict cannot be expressed as a delay range (for example two
different register access modes), leave the rule out and report it as a
documentation gap instead of guessing.

## Information barrier and verification

The agent may read:

- the supplied documentation text / register-map description and `regs.json`;
- `docs/behavior_spec.md`, `tests/fixtures/openvecu_demo_behavior.toml` and
  `models/peripherals/*_behavior.toml` as format examples;
- the allowed scripts listed above.

It must not read or use the target's RTL, reference implementations, expected
test outputs, or notes outside the repository. The coordinator verifies the
finished description independently by:

1. schema validation (`behavior_engine.py` / `check_behavior.py`);
2. provenance checks (`check_sources.py` on working and redacted copies);
3. static review for forbidden expressions, unproven constants, copied prose
   and magic tuning;
4. differential replay of a scripted trace against a real open-source RTL
   peripheral (`scripts/verify_behavior_rtl.py` / `validate_behavior_rtl.sh`)
   where an RTL reference exists, recording any doc-vs-RTL discrepancy
   explicitly in `docs/validation.md`.

## Done criteria

- `behavior.toml` loads and validates against the target `regs.json` with no
  errors; all timers/watchdogs/IRQ lines are valid.
- Every rule has provenance (`source`/`sources`), with `assumed = true` where
  inferred and `kind = "conflict"` + two sources for contradictory readings.
- No code execution, no unsafe AST constructs, no unknown registers/fields.
- Verbose manual text is absent (paraphrased or redacted with hashed page
  references); sources check cleanly.
- The synthetic/fast regression (`scripts/check_behavior.py`) passes, and the
  peer runs cleanly with `--behavior` (and `--bound min|mid|max` where ranges
  exist).
- A short report lists described rules, assumptions, conflicts, unsupported
  complex peripherals delegated to `external`, and any verification result or
  doc-vs-RTL discrepancy.
