<!-- Copyright (c) 2026 jrvrc -->
<!-- SPDX-License-Identifier: Apache-2.0 -->
# SVD-to-config chip manifest (`svd2vecu`)

`scripts/svd2vecu.py` adds a new SoC whose ISA is already in QEMU through
configuration rather than hand-written QEMU C code. It reads a CMSIS-SVD XML
file and a small board TOML, and emits deterministic chip artifacts consumed
by the `openvecu-generic` machine and the register-backed stub peer.

```bash
python3 scripts/svd2vecu.py \
    --svd tests/fixtures/openvecu_demo.svd \
    --board tests/fixtures/openvecu_demo_board.toml \
    --out-dir build/chip
```

| Output | Consumer | Purpose |
|---|---|---|
| `chip.toml` | humans/tooling | Declarative manifest: metadata, SVD SHA-256, license label, memories, interrupts, peripherals, registers and bitfields |
| `chip.cfg` | `hw/riscv/openvecu_generic.c` | Flat strict `key=value` file (no TOML/JSON parser linked into QEMU) |
| `regs.json` | `scripts/svd_stub_peer.py` | Register table with reset values, access/W1C/write-once masks, fields and window offsets |
| `soc.toml` | `scripts/tmc.py` | Timing overlay skeleton: `extends = "<core model>"` plus `[[memory]]` wait states marked `assumed = true` |

## `board.toml`

The board file supplies what an SVD does not describe. Required keys:

```toml
name = "openvecu-demo"
arch = "riscv32"                 # riscv32 or riscv64
cpu = "rv32"                     # QEMU RISC-V CPU model
core_model = "models/core/picorv32.toml"
hz = "100m"                      # or an integer in Hz
license = "Apache-2.0"           # optional label (default: unspecified)

rp_proxy = ["RP", "SYSCTRL"]     # SVD peripherals inside the rp_proxy window
stub = ["STUBREG"]               # SVD peripherals mapped with unimplemented-device

[plic]
base = 0x0c000000
num_sources = 64

[[memory]]
name = "flash"
kind = "rom"                     # ram, rom or flash
base = 0x20000000
size = 0x00040000
width_bits = 32
fetch_ws = 0
data_ws = 0

[[memory]]
name = "sram"
kind = "ram"
base = 0x80000000
size = 0x00100000
width_bits = 32
fetch_ws = 0
data_ws = 0
```

Rules enforced by `svd2vecu.py`:

- Every SVD peripheral must appear in exactly one of `rp_proxy` or `stub`;
  unknown names and duplicates are rejected.
- Memory bases and sizes must be 4 KiB aligned; at least one region must have
  `kind = "ram"`. Memory/peripheral regions and the fixed PLIC, reset-vector
  ROM, `sifive_test` and UART windows may not overlap.
- Peripherals listed in `rp_proxy` must fit in one 4 KiB window and declare
  exactly one distinct interrupt value (the single `rp_proxy` IRQ line). The
  window base is the lowest peripheral base rounded down to 4 KiB.
- Optional fixed-device overrides: `resetvec_base` (default `0x1000`),
  `test_base` (default `0x100000`), `uart_base` (default `0x10000000`),
  `uart_size` (default `0x100`) and `uart_irq` (default `10`).
- `core_model` is resolved relative to the current directory or the board
  file; `soc.toml` records a relative `extends` path from the output
  directory to that model.

## `chip.cfg`

`chip.cfg` is deliberately a flat, bounded `key=value` format so the QEMU
machine needs no third-party parser. Lines are at most 255 bytes, the file is
at most 64 KiB, and there are at most 8 memory and 16 peripheral entries.
Comments start with `#`. The generated keys are:

```text
version=1
name=<token>
arch=riscv32|riscv64
cpu=<token>
hz=<u64>
plic.base=0x...            plic.num_sources=<1..1023>
resetvec.base=0x...        resetvec.size=0x00001000
test.base=0x...            test.size=0x00001000
uart.base=0x...            uart.size=0x00000100
uart.irq=<u64>
rp_proxy.base=0x...        rp_proxy.size=0x00001000     rp_proxy.irq=<u64>
memory.<n>.name=<token>    memory.<n>.kind=ram|rom|flash
memory.<n>.base=0x...      memory.<n>.size=0x...
peripheral.<n>.name=<token> peripheral.<n>.kind=rp_proxy|stub
peripheral.<n>.base=0x...  peripheral.<n>.size=0x...   peripheral.<n>.irq=<u64>
```

The C parser rejects duplicate/unknown/missing keys, malformed values,
out-of-range indices, non-contiguous entries, overlapping mappings, bad
alignment, invalid CPU/architecture combinations and unsupported sizes with a
`chip.cfg:<line>: ...` error. `-m` is rejected because memory sizes come from
the configuration.

## `chip.toml` and `regs.json`

`chip.toml` carries `schema = "openvecu.chip.v1"`, the input filename and
SHA-256, the license label, the `descriptions = "stripped"` marker, the
`[soc]` fixed-device map, `[[memory]]`, `[[peripheral]]`,
`[[peripheral.register]]` and `[[peripheral.register.field]]` entries,
including reset values, access modes, `modified_write_values`, write/read/W1C/
write-once masks and interrupt values.

`regs.json` uses `schema = "openvecu.regs.v1"` and records the `rp_proxy`
window base/size, each peripheral's kind/base/size, and registers with:

- `offset`, `address`, `offset_in_window`, `size`, `size_bits`;
- `reset_value`, `access`, `modified_write_values`;
- `write_mask`, `read_mask`, `w1c_mask`, `write_once_mask`, `wo_mask`;
- `fields` with bit offset/width, access, modified-write mode and reset value.

`scripts/svd_stub_peer.py` implements HELLO/READ/WRITE/SYNC on the minimal
Remote-Port framing, returns reset values, ignores read-only writes, returns
zero or `ERROR` on write-only reads (`--wo-read zero|error`, default `zero`),
handles `writeOnce`/`read-writeOnce` first-write behavior and `oneToClear`
(W1C) fields, and logs JSONL events with symbolic peripheral/register names
and `written_fields`/`changed_fields`.

## SVD scope and licensing hygiene

- **Tracked fixtures:** the only SVD committed to this repository is the
  100% self-authored Apache-2.0 `tests/fixtures/openvecu_demo.svd`. No vendor
  SVD, CMSIS-SVD `.xsd` schema, manual PDF or `.verbatim.*` file is tracked;
  `scripts/ci_fast.sh` fails if one appears.
- **Prose stripping:** `svd2vecu.py` strips every `<description>` element from
  every output by default. `--keep-descriptions` is opt-in and only writes
  descriptions into `chip.toml`/`regs.json`; it never writes them into
  `chip.cfg` or `soc.toml` and should only be used for prose you are allowed
  to redistribute.
- **User responsibility:** you are responsible for checking the license of
  any `.svd` you supply locally, and you should not publicly commit outputs
  derived from restricted or NDA SVDs. Keep such inputs and generated
  artifacts local.
- **Supported SVD subset:** device/peripheral/register/field/access /
  `modifiedWriteValues` (`modify` and `oneToClear`), `resetValue`, interrupts,
  and 8/16/32-bit registers. `derivedFrom`, clusters and `dim` arrays fail
  with a clean error; expand them before conversion.

## Generic machine and test

```bash
python3 scripts/svd2vecu.py --svd tests/fixtures/openvecu_demo.svd \
    --board tests/fixtures/openvecu_demo_board.toml --out-dir /tmp/chip
python3 scripts/svd_stub_peer.py --socket /tmp/chip/stub.sock \
    --regs /tmp/chip/regs.json --log /tmp/chip/stub.jsonl &
build-qemu/qemu-system-riscv32 \
    -M openvecu-generic,chip=/tmp/chip/chip.cfg,rp-proxy-socket=/tmp/chip/stub.sock \
    -bios none -nographic -kernel fw_rp/svd_probe.elf \
    -monitor none -serial file:/tmp/chip/uart
```

`-M openvecu-generic,chip=<chip.cfg>` maps the configured RAM/ROM/flash
locally, creates a one-hart RISC-V CPU, a SiFive PLIC, a SiFive test finisher
and a 16550 UART, optionally attaches the `rp_proxy` window when
`rp-proxy-socket=<path>` is given, and maps all `stub` (and socket-less
`rp_proxy`) peripherals with `create_unimplemented_device()`. The machine is
a RISC-V skeleton; other ISA families are future work.

## Behavior

`scripts/svd_stub_peer.py --behavior <behavior.toml>` adds declarative
peripheral behavior (delayed writes, read side effects, timers, watchdogs and
IRQs) to the register-backed peer; the format and safe expression boundary are
in [`behavior_spec.md`](behavior_spec.md), the agent workflow in
[`datasheet2periph_agent.md`](datasheet2periph_agent.md), and the synthetic
fixture is `tests/fixtures/openvecu_demo_behavior.toml`. End-to-end and real
Verilator Ibex timer RTL checks are `scripts/test_behavior_demo.sh` and
`scripts/validate_behavior_rtl.sh`.
