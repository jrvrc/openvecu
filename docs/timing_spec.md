# Timing description format (schema and two-cursor model)

Copyright (c) 2026 jrvrc. SPDX-License-Identifier: Apache-2.0.

This document is the strict reference for the TOML timing descriptions consumed
by `scripts/tmc.py` and compiled to the `.tm` format read by
`plugin/cyclemodel.c`.  `scripts/tmc.py` is the executable validator: it
rejects unknown keys, wrong types, malformed expressions, unknown rule/parameter
references and missing provenance.

## Top-level keys

| Key | Type | Meaning |
|---|---|---|
| `extends` | string path (optional) | Base model, resolved relative to the current TOML file. |
| `core` | string (required) | Core name (`picorv32`, `ibex-small`, ...). |
| `hz` | scaled string/number (optional) | Informational core clock, e.g. `"100m"`. |
| `default` | non-negative int (required) | Cost of instructions matched by no rule. |
| `default_source` | string | Provenance for `default` (recommended; required by `agents.md`). |
| `default_assumed` | bool | True if `default` is inferred. |
| `[fetch]` | table (optional) | Instruction-fetch engine / two-cursor model. |
| `[bus]` | table (optional) | Memory-bus width and fetch properties. |
| `[[memory]]` | array of tables (optional) | Address-region wait states and properties. |
| `[[param]]` | array of tables (optional) | Documented range / contradiction parameters. |
| `[[rule]]` | array of tables | Instruction cost rules (first match wins). |
| `[[pair]]` | array of tables (optional) | Neighbouring-instruction pipelining discounts/penalties. |

Unknown top-level keys are errors.

## Composition with `extends`

`extends = "path/to/base.toml"` is resolved recursively relative to the
including file (cycles are rejected).  Merge semantics:

* scalar keys (`core`, `hz`, `default`, `default_source`, `default_assumed`)
  in the child replace the base value;
* `[fetch]` and `[bus]` are merged key-by-key, so an SoC overlay can refine a
  single property;
* `[[rule]]`, `[[param]]` and `[[pair]]`: an entry with the same `name` replaces
  the base entry in place; a new name is appended.  Rule ordering (first match
  wins) is therefore preserved;
* `[[memory]]` entries from the child are appended after the base regions
  (and command-line `wait=` regions are searched before all model regions).

The standard split is `models/core/<core>.toml` (instruction costs and
`[fetch]`/`[bus]`) and `models/soc/<core>.toml` (`extends = "../core/..."` plus
`[[memory]]`).  The legacy paths `models/picorv32.toml`,
`models/picorv32_mn.toml`, `models/ibex_small.toml` and `models/hazard3.toml`
remain stable wrappers that extend the SoC overlays.

## `[fetch]` and `[bus]`

Both tables accept the same keys; if both appear, `[fetch]` wins where a key is
specified in both (except `bus.width_bits`, which is the bus width when set).

| Key | Type | Default | Meaning |
|---|---|---|---|
| `width_bits` | int, multiple of 8, 8..1024 | 32 | Fetch bundle width.  64 fetches two 32-bit words; 32 fetches one 32-bit word per transfer. |
| `buffer_bytes` | non-negative int | 0 | Prefetch buffer/FIFO capacity in bytes.  `<= width_bits/8` selects the one-word/unbuffered two-cursor mode; larger values enable the buffered prefetch queue. |
| `overlap_exec` | bool | false | Multi-cycle execution (non-memory, non-redirect instruction cycles above `base_latency`) hides concurrent fetch wait states. |
| `branch_flushes` | bool | false | Taken branches/redirects discard prefetched words and restart the fetch cursor at the target. |
| `base_latency` | non-negative int | 1 | Zero-wait cycles already contained in the rule costs before overlap slack starts; used by the unbuffered mode. |
| `branch_overlaps_data` | bool | false | A memory instruction immediately before an independent redirect has its first data wait state overlap the redirect bubble (buffer/penalty model). |
| `source` | string | — | Provenance for an inferred/architectural setting. |
| `assumed` | bool | false | Must be true when the value is an architectural inference not stated by a vendor table. |

Omitting both tables keeps the legacy flat behaviour: the plugin adds the
region's `fetch_ws` to every instruction and does not change existing TOMLs.
When present, the plugin runs the two-cursor model (`fetch_cycle`,
`exec_cycle`) described below.  Every `[fetch]`/`[bus]` value shipped in this
repository reflects an architectural property of the core/harness and is marked
`assumed = true` where not quoted from documentation.

## `[[memory]]`

Legacy fields `base`, `size`, `fetch_ws`, `data_ws` are required; the Phase 2
fields are optional so older TOMLs still validate.

| Key | Type | Meaning |
|---|---|---|
| `name` | string | Optional overlay label. |
| `base`, `size` | non-negative int | Address window `[base, base+size)`. |
| `width_bits` | int, multiple of 8 | Memory port width (default: effective fetch width). |
| `fetch_ws`, `data_ws` | non-negative int | Wait states for instruction fetch and data transfers in this window. |
| `prefetch` | bool | Whether the memory protocol permits speculative sequential prefetch (default false). |
| `source`, `assumed` | string/bool | Provenance for inferred board values. |

Command-line `wait=<base>:<size>:<fetch_ws>:<data_ws>` regions are prepended and
therefore override model regions.  `scripts/run_checks.sh` and the sweeps use
this override to exercise the same memory wait-state matrix as the Verilator
harness.

## `[[param]]`

Range parameters give bounds for a documented range or a manual contradiction.
The plugin runs with `bound=min|mid|max`; the `min`/`max` bounds are the
documented (or conflict) bounds and are never rewritten by calibration.

| Key | Type | Meaning |
|---|---|---|
| `name` | identifier, not `n` | Parameter name used in expressions. |
| `min`, `max` | non-negative ints, `min <= max` | Bounds used by the plugin. |
| `source` | string | Provenance for an ordinary range parameter. |
| `sources` | array of strings | One or more passages; a `conflict` parameter requires at least two, citing both readings. |
| `kind` | `"range"` (default) or `"conflict"` | `conflict` marks table/prose or otherwise contradictory readings. |
| `documented_cycles` | int, `{min=..., max=...}`, or string | Documented cost/reading kept for provenance. |
| `calibrated_cycles` | int, `{min=..., max=...}`, or string | Optional measured/calibrated value kept **separate** from `documented_cycles`; it does not overwrite `min`/`max`. |
| `assumed` | bool | True if inferred. |

A `kind = "conflict"` parameter requires `sources` with at least two entries
and its `min`/`max` bounds cover both readings.  The compiler emits a
`param_meta` directive carrying the kind, documented and calibrated metadata
into the plugin's JSON report (`schema: cyclemodel.report.v1`); the executed
cost still uses `min`/`max` so provenance and calibration remain auditable.

## `[[rule]]`

Required: `name`, `cycles`, `source`.  At least one matcher: `match`
(`[[mask, value], ...]` on the instruction word), `mnemonic` regex on the first
disassembly token and/or `text` regex on the whole disassembly text.  Optional:

* `n`: `"imm:<lsb>:<width>"`, `"reg:<lsb>:<width>"`, `"last"`, `"reglist"`;
* `cycles`: integer or expression over `n` and `[[param]]` names
  (`+ - * / % << >> & | ^ == != < > <= >=`, parentheses; comparisons yield 0/1);
* `branch_taken_extra`: integer/expression added when a conditional branch is taken;
* `mem = true`: load/store, observes data wait states and the marker address;
* `redirect = true`: instruction redirects control flow (jump/branch); used by
  the unbuffered fetch model to exclude redirects from execution overlap;
* `assumed = true` when inferred.

Rules are tried in file order; the first match wins.  Unmatched instructions
receive `default`.

## `[[pair]]`

Neighbouring-instruction pipelining: required `name`, `prev = [rule names]`,
`next = [rule names or `"*"`]`, exactly one of `discount` or `penalty`
(non-negative integers), optional `independent`, `dependent` and `on_prev`, and
required `source`.  `"*"` is accepted only in `next` and matches every rule
including the default cost.  `independent = true` restricts the pair to a
following instruction whose address does not use the first instruction's
result; `dependent = true` restricts it to a following instruction that reads
the first instruction's result (RISC-V branch pseudo-instructions and the
implicit `ra` of `ret` are recognized; store data is not a dependency for
load-use stalls, but a store address is).  `on_prev = true` attributes the
penalty/discount to the first instruction (for example a load that becomes
two cycles when the next instruction is dependent); same-TB pairs apply it at
translation time, while a cross-TB pair falls back to applying the same total
adjustment to the following instruction at runtime.  Pairs work both inside a
TB and across TB boundaries.

## Two-cursor fetch/exec model (`[fetch]` / `[bus]` present)

Each vCPU keeps a `fetch_cycle` cursor, an `exec_cycle` cursor, the previous
instruction PC/size and (for buffered prefetch) a queue of up to
`ceil(buffer_bytes / width_bytes)` word transfers.  The rule costs remain the
zero-wait instruction costs; the model adds only the wait-state delay relative
to that zero-wait baseline.

* **Unbuffered / one-word mode** (`buffer_bytes <= width_bits/8`): an
  instruction's fetch wait is `fetch_ws`, reduced by overlap slack
  `max(0, E - base_latency)` for sequential non-memory, non-redirect
  instructions when `overlap_exec = true`; memory and redirect instructions do
  not hide it.  With `branch_flushes = true`, a taken conditional branch adds
  one more `fetch_ws` redirect refill penalty.
* **Buffered prefetch mode** (`buffer_bytes > width_bits/8`): a transfer takes
  `1 + fetch_ws` cycles from grant to response (a new grant is allowed in the
  response cycle).  Sequential words are prefetched into the buffer as slots
  free at instruction start; execution continues while the bus runs, so
  multi-cycle execution and data stalls can hide fetch wait states.  A redirect
  flushes prefetched entries and restarts at the target; unconditional
  `redirect = true` rules (`jal`, `jalr`) flush even when their target happens
  to be the sequential next instruction.  The refill delay scales with the
  core's documented branch/redirect pipeline penalty and `fetch_ws`.  Memory
  data wait states extend execution (and therefore can hide subsequent fetch
  wait) exactly like execution stalls.
* **Data/redirect overlap** (`branch_overlaps_data = true`): when a `mem`
  instruction is immediately followed in the same TB by a `redirect` rule that
  does not read the memory instruction's result, the first data wait state
  occupies the redirect bubble instead of extending the total by one more
  cycle.  For a conditional branch the credit is consumed only if the branch is
  taken; a not-taken branch keeps the full data wait.

Both modes preserve the legacy inline coalescing path when `[fetch]`/`[bus]`
are absent and keep the JSON report schema `cyclemodel.report.v1` (adding
`model.fetch`, parameter provenance metadata and `markers`).

## Compiled `.tm` directives

`scripts/tmc.py` emits one directive per line (`#` comment to end of line):

```
hz <scaled> | default <cycles>
fetch <width_bits> <buffer_bytes> <overlap_exec> <branch_flushes> <base_latency> <bus_width_bits> [<branch_overlaps_data>]
wait <base> <size> <fetch_ws> <data_ws> [<width_bits> <prefetch>]
param <name> <min> <max>
param_meta <name> <kind> <doc_lo> <doc_hi> <cal_lo> <cal_hi> <assumed> <has_doc> <has_cal>
rule <name>
  mv <mask> <value> | mn <regex> | tx <regex>
  cycles <expr> | n imm|reg <lsb> <width> | n last | n reglist
  branch <expr> | mem | redirect
end
pair <name>
  prev <rule>... | next <rule>... | discount <cycles> | penalty <cycles>
  independent | dependent | on_prev
end
```

Legacy `.tm` files containing only `wait` (4 fields), six-field `fetch` lines
and rules without `redirect` remain valid; the optional seventh `fetch` field
enables `branch_overlaps_data` (emitted only when true).  Malformed directives
are rejected by the loader.

## Calibration

`scripts/calibrate.py MODEL.toml REPORT.json GROUND_TRUTH` compares the model
against marker-interval ground truth (Verilator marker output or a JSON log
with `markers`/`intervals`/`windows`, ready for silicon cycle-counter captures).
It prints per-interval residuals, ranks rules that could explain the residual
by an integer cycles-per-instruction offset (preferring dynamic/expression
rules), lists parameter provenance (including conflict and separately tracked
`calibrated_cycles`), and prints `FLAGGED:` lines with suggested calibrated
values.  Suggested calibrated values are reported for review; the TOML
`documented_cycles`/`min`/`max` provenance is never overwritten automatically.
