<!-- Copyright (c) 2026 jrvrc -->
<!-- SPDX-License-Identifier: Apache-2.0 -->
# Minimal Remote-Port proxy for QEMU 11.1.4

This document specifies the small, isolated QEMU device added by
`patches/qemu-11.1.4/` and the wire protocol spoken by the external
SystemC/TLM-2.0 or standalone peer.  The design deliberately keeps all RAM
and Flash inside QEMU: only peripheral MMIO windows are routed over a Unix
socket to the external model.

## Architecture and licensing boundary

```
+--------------------------------------------------+       Unix socket        +-------------------------+
| QEMU 11.1.4 (mainline + patches/qemu-11.1.4/)     |                          | External peer            |
|                                                   |   READ/WRITE/SYNC req    |  (C mock or SystemC TLM) |
|  guest (unmodified ELF)                           |  ----------------------> |  peripheral registers    |
|    | RAM/Flash local                              |                          |  b_transport() delays    |
|    +--> virt machine --> rp_proxy (hw/misc)       |  <---------------------- |  READ/WRITE/SYNC resp    |
|          ^  |  qemu_irq --> PLIC                  |   INTERRUPT / DMA        |  timer / watchdog / IRQ  |
|          |  |                                      |                          +------------+-------------+
|  plugin/cyclemodel.so (GPL-2.0-or-later)          |                                       |
|    exact cycle timestamp + advance on peer delay  |                                       | optional node boundary
+--------------------------------------------------+                                       v
                                                                                 Vector SIL Kit (optional)
```

Files and licenses:

| Part | License | Notes |
|---|---|---|
| `plugin/cyclemodel.c`, `plugin/rp_proxy_hooks.h` | GPL-2.0-or-later | loaded into the QEMU process |
| `patches/qemu-11.1.4/*` (including `hw/misc/rp_proxy.c`) | GPL-2.0-or-later | tiny `git format-patch` series on mainline QEMU 11.1.4 |
| `cosim/*`, `scripts/*`, `docs/*`, firmware under `fw_rp/` | Apache-2.0 | external peers, harnesses, tests, documentation |

The wire format below is a clean-room, minimal subset of the ideas of the
SystemC Remote-Port protocol (HELLO, READ, WRITE, INTERRUPT, SYNC, optional
DMA).  No code from SystemC Remote-Port, `libsystemctlm-soc`, SystemC or SIL Kit
is copied into this repository.  The optional SystemC and SIL Kit adapters link
against the user's own installations under their own licenses (SystemC
Apache-2.0, SIL Kit MIT).

## Wire framing

All multi-byte integers are little-endian.  Every message is a 16-byte header
followed by `length` payload bytes:

```
offset  size  field
0       4     magic   0x31585052  (bytes 'R','P','X','1')
4       2     type    message type below
6       2     flags   reserved, must be 0
8       4     seq     sequence number; client requests start at 1, responses
                      echo the request seq; asynchronous server->client
                      messages have seq 0 except DMA which has its own seq
12      4     length  payload bytes, 0 <= length <= 4096
```

Requests are serialised on one Unix stream socket (`SOCK_STREAM`); the client
(QEMU) sends one synchronous request and waits for the matching response, so
there is at most one outstanding request.  The server may send asynchronous
`INTERRUPT` and `DMA_*` frames at any time; QEMU's reader thread dispatches
them independently of the pending request.

### Message types and payloads

| type | name | direction | payload |
|---:|---|---|---|
| 1 | `HELLO` | QEMU -> peer | `version:u32, features:u32, hz:u64, client_name:u8[48]` (64 bytes) |
| 2 | `HELLO_ACK` | peer -> QEMU | `version:u32, status:u32, features:u32, reserved:u32, peer_name:u8[48]` (64 bytes) |
| 3 | `READ` | QEMU -> peer | `cycle:u64, ns:u64, addr:u64, size:u32, reserved:u32` (32 bytes) |
| 4 | `READ_RESP` | peer -> QEMU | `data:u64, delay_cycles:u64, delay_ns:u64, status:u32, reserved:u32` (32 bytes) |
| 5 | `WRITE` | QEMU -> peer | `cycle:u64, ns:u64, addr:u64, data:u64, size:u32, reserved:u32` (40 bytes) |
| 6 | `WRITE_RESP` | peer -> QEMU | `delay_cycles:u64, delay_ns:u64, status:u32, reserved:u32` (24 bytes) |
| 7 | `INTERRUPT` | peer -> QEMU (async) | `irq:u32, level:u32, cycle:u64, ns:u64` (24 bytes) |
| 8 | `SYNC` | QEMU -> peer | `cycle:u64, ns:u64` (16 bytes) |
| 9 | `SYNC_RESP` | peer -> QEMU | `delay_cycles:u64, delay_ns:u64, status:u32, reserved:u32` (24 bytes) |
| 10 | `DMA_WRITE` | peer -> QEMU (async) | `guest_phys_addr:u64, len:u32, reserved:u32, data[len]` |
| 11 | `DMA_WRITE_RESP` | QEMU -> peer | `status:u32, len:u32, reserved:u64` (16 bytes) |
| 12 | `DMA_READ` | peer -> QEMU (async) | `guest_phys_addr:u64, len:u32, reserved:u32` (16 bytes) |
| 13 | `DMA_READ_RESP` | QEMU -> peer | `status:u32, len:u32, reserved:u64, data[len]` |

`addr` in `READ`/`WRITE` is the **byte offset inside the rp_proxy MMIO
window** (the firmware sees `window_base + addr`).  `size` is 1, 2 or 4 bytes.
`cycle` and `ns` are the plugin's exact current cycle and nanosecond timestamp
at the access; the peer returns `delay_cycles` (integer guest cycles) and/or
`delay_ns` (informational; QEMU converts nonzero `delay_cycles` directly, or
`ceil(delay_ns * hz / 1e9)` when `delay_cycles` is zero).

Status values: `0 = OK`, `1 = ERROR` (bus error; QEMU returns `MEMTX_ERROR`),
`2 = UNSUPPORTED`.  Feature bits in `HELLO`: bit 0 = async `INTERRUPT`,
bit 1 = DMA, bit 2 = SYNC (always set by this implementation).

Version is `1`.  A peer must accept and acknowledge `HELLO` before any other
message.  QEMU checks the header magic, type, length and version and treats a
malformed frame, timeout or closed socket as a clean transport failure.

### Minimal peer register model (for tests and demo)

The standalone C and SystemC peers implement the same 4 KiB peripheral window;
unimplemented offsets below `0x1000` outside the valid register range return
`status = ERROR` (used by the bus-error conformance test).

| offset | name | access | meaning |
|---:|---|---|---|
| 0x00 | ID | R | constant `0x52500001` |
| 0x04 | SCRATCH | RW | 32-bit scratch register |
| 0x08 | STATUS | R | bit 0: irq line level, bit 1: timer pending, bit 2: watchdog expired |
| 0x0c/0x10 | CYCLE_LO/HI | R | peer simulated cycle count (64-bit, low two words) |
| 0x14 | ERROR_COUNT | R | number of requests that returned an error status |
| 0x18 | IRQ_RAISE | W | nonzero raises IRQ line 0 immediately |
| 0x1c | IRQ_ACK | W | nonzero lowers IRQ line 0 and clears timer/watchdog pending |
| 0x20 | TIMER_START | W | start timer to raise IRQ line 0 after N peer cycles |
| 0x24 | WATCHDOG_KICK | W | reload the peer watchdog countdown |
| 0x28 | DMA_ADDR | W | guest physical address for the next DMA command |
| 0x2c | DMA_LEN | W | byte length (1..256) |
| 0x30 | DMA_CMD | W | 1: send DMA_WRITE of a test pattern; 2: send DMA_READ |
| 0x34 | DMA_RESULT | R | last DMA response status / observed byte |
| 0x38/0x3c | LAST_CYCLE_LO/HI | R | exact QEMU cycle timestamp stamped on the last event (64-bit) |
| other | - | - | unmapped/read-only/write-only misuse (peer returns `ERROR`) |

The peer may be configured with a fixed transaction delay (cycles or ns), a
SYNC-response delay, a timer/watchdog period and a SIL Kit node-boundary
publisher.

## Exact timestamp coupling contract (no async `QEMU_CLOCK_VIRTUAL`)

The plugin and `rp_proxy` run inside the same QEMU process but remain separate
compilation units.  The plugin resolves two exported symbols from QEMU's main
executable (the same `/proc/self/exe` symbol-table mechanism already used for
`qemu_shutdown_requested_get`), so no QEMU core clock or plugin API change is
needed:

* `rp_proxy_timing_register(const RpProxyTimingHooks *hooks)` — called once by
  `cyclemodel.c` at plugin install (`rp=on` enables SYNC callbacks).  The
  hooks table (`abi_version = 1`) contains three function pointers:
  * `uint64_t get_cycles(void)` — returns `cur_cycles()`, the sum of the
    plugin's exact per-vCPU cycle counters;
  * `uint64_t get_hz(void)` — returns the model clock in Hz;
  * `void advance_cycles(uint64_t delta)` — synchronously adds `delta` guest
    cycles to the plugin's counter (including min/max and the sync budget) for
    the current (single) vCPU.
* `rp_proxy_timing_sync(void)` — called by the plugin's TB-level conditional
  callback every `quantum` cycles; `rp_proxy` stamps the exact current cycle/ns
  and exchanges a `SYNC`/`SYNC_RESP` with the peer.

The transaction sequence is strictly synchronous on the guest vCPU thread:

1. A guest instruction accesses the rp_proxy MMIO window.  QEMU has already
   run the instruction-cost plugin inline callback for that instruction.
2. `rp_proxy` takes its transaction lock and calls `get_cycles()`/`get_hz()`.
   It sends `READ` or `WRITE` with that exact `(cycle, ns)` and blocks on a
   condition variable waiting for the matching response (the socket reader
   thread receives responses and async interrupts independently).
3. When the response arrives, `rp_proxy` calls `advance_cycles(delay_cycles)`
   (converting `delay_ns` with ceiling if needed), then returns the read value
   or `MEMTX_ERROR` to QEMU.  The plugin's cycle counter, marker timestamps and
   the next instruction's fetch/exec timing all include the peer delay
   immediately.
4. A `SYNC` is sent from the plugin's TB conditional callback.  The peer
   advances its peripheral timebase to the timestamp, may emit `INTERRUPT`
   frames, and returns `SYNC_RESP` (possibly with a delay that is applied by
   the same `advance_cycles` hook).  `sync` is therefore aligned to the exact
   plugin cycle at a TB boundary, not to QEMU's host wall-clock virtual timer.
5. An asynchronous `INTERRUPT` frame is parsed by the reader thread, which
   schedules a QEMU bottom half on the main loop; the BH calls `qemu_set_irq`
   on the device's `qemu_irq` line, which is wired to the virt machine PLIC.
6. `DMA_WRITE`/`DMA_READ` frames are queued for another main-loop BH that uses
   `address_space_write/read(&address_space_memory, ...)` for guest RAM and
   replies with `DMA_*_RESP`.

The closed-loop path is run with `timectl=off`.  QEMU 11.1.4's non-icount TCG
has no `get_virtual_clock` hook, so `qemu_plugin_update_ns()` busy-waits on
the host monotonic clock until the simulated timestamp is reached (measured
~1x wall-clock pacing in Phase 2).  With `timectl=off` the plugin never calls
that API; time advances through the cycle counter and the synchronous peer
delays, so QEMU runs faster than real time.  No file under `target/`, `tcg/`,
`accel/`, `softmmu/` or `vl.c` is modified.

## QEMU patch and machine attachment

The series under `patches/qemu-11.1.4/` contains only:

* a self-contained `hw/misc/rp_proxy.c` (SysBusDevice, `MemoryRegionOps` using
  `read_with_attrs`/`write_with_attrs` for `MEMTX_ERROR` propagation,
  one `qemu_irq`, Unix socket client and reader thread) plus its type header
  and Kconfig/meson registration;
* a minimal opt-in attachment in `hw/riscv/virt.c`: the machine property
  `rp-proxy-socket=<path>` instantiates the device at MMIO base `0x10002000`
  (size 4 KiB) and connects its IRQ output to PLIC source 12.  Without the
  property the machine is unchanged.

Example QEMU invocation:

```bash
LD_LIBRARY_PATH=$HOME/local/lib build-qemu/qemu-system-riscv32 \
  -M virt,rp-proxy-socket=/tmp/rp.sock -bios none -nographic -m 16M -cpu rv32 \
  -kernel firmware.elf -monitor none -serial file:/tmp/uart.log \
  -plugin plugin/libcyclemodel.so,model=model.tm,timectl=off,rp=on,quantum=2000
```

## Clean shutdown

On QEMU guest shutdown (standard `sifive_test` finisher, reset, or host
signal) the device's exit notifier marks the connection closing, shuts down
the socket (`shutdown(fd, SHUT_RDWR)`), wakes the reader thread and joins it,
then closes the descriptor.  The peer observes EOF (or a write error), stops
its accept/read loop, closes its descriptor, unlinks the Unix socket path and
exits with status 0.  No process is left blocked and no stale socket file is
left behind; the conformance test asserts both.

## Building, applying and testing

Apply the two-patch series to a pristine QEMU 11.1.4 source tree:

```bash
cd qemu-11.1.4
# git checkout/worktree:
git am ../patches/qemu-11.1.4/*.patch
# or a downloaded tarball tree (no .git):
for p in ../patches/qemu-11.1.4/*.patch; do patch -p1 < "$p"; done
```

On a fresh tree `bash scripts/setup.sh qemu` downloads QEMU 11.1.4, initialises
a local git baseline and applies `patches/qemu-11.1.4/*.patch` with `git am`
automatically before configuring/building.

Rebuild only the existing targets in the configured build directory:

```bash
ninja -C build-qemu qemu-system-riscv32
bash scripts/build_plugin.sh
```

Patch 0003 also adds the config-driven `openvecu-generic` machine, which maps
the same `rp_proxy` `SysBusDevice` at the 4 KiB window configured in
`chip.cfg` (`-M openvecu-generic,chip=<path>[,rp-proxy-socket=<path>]`); see
[`docs/chip_manifest.md`](chip_manifest.md).

The external peers are built by `scripts/build_cosim.sh` (CMake):

* `cosim/rp_peer` (standalone C mock peer) always builds.
* `cosim/sc_rp_peer` builds when SystemC is found (`find_package(SystemCLanguage)`
  or `SYSTEMC_HOME`).  It exposes the peripheral as a real TLM-2.0 target with
  `b_transport()`; the annotated `sc_time` delay is converted to
  `delay_cycles = ceil(delay_ns * hz / 1e9)` and returned in the wire response.
* The SIL Kit node-boundary publisher and `cosim/sc_silkit_monitor` build only
  when SIL Kit is found (`find_package(SilKit)` or `SILKIT_ROOT`).  The peer
  publishes read/write/interrupt/watchdog events on `<prefix>/tx` with media
  type `application/x-rp-event`; without SIL Kit the SystemC peer still builds
  and runs closed-loop over the Remote-Port socket.

`libsystemctlm-soc` is optional and not required: this environment had SystemC
3.0.3 TLM headers but no libsystemctlm-soc installation, so the peer uses the
standard SystemC `tlm_utils::simple_target_socket` / `simple_initiator_socket`
and `b_transport()` directly.  A libsystemctlm-soc target can be swapped in
behind the same `RpPeripheral` socket.

Run the conformance suite and the Level 4 demo:

```bash
bash scripts/test_rp_proxy.sh
bash scripts/demo_level4.sh
```

Both scripts start their own peers, wait for the socket, run QEMU with
`timectl=off,rp=on`, and verify that the peer exits and the socket path is
removed.  The demo uses the SystemC peer when built (falling back to the C peer)
with the same peer configuration and the same unmodified ELF for the flat and
timed runs.
