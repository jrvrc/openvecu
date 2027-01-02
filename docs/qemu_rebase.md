# QEMU rebase checklist (one page)

Copyright (c) 2026 jrvrc. SPDX-License-Identifier: Apache-2.0.

The QEMU-side change is intentionally small and isolated: three
`git format-patch` commits in `patches/qemu-11.1.4/` adding
`hw/misc/rp_proxy.c`, an opt-in `virt` machine property, and the
config-driven `hw/riscv/openvecu_generic.c` skeleton machine (with its
`hw/riscv/Kconfig` and `hw/riscv/meson.build` entries).  Nothing under
`target/`, `tcg/`, `accel/`, `softmmu/` or `vl.c` is modified.  Use this
checklist when moving to the next QEMU release (for example 11.2 or 12.0).

## 1. Prepare the new baseline

- [ ] Start from a clean repository (`git status`) with the current checks
      passing (`bash scripts/ci_fast.sh`).
- [ ] Fetch the new QEMU release into a fresh tree (worktree, tarball or
      checkout).  If using a tarball, initialise a local git repository and
      commit the pristine tree as the baseline (as `scripts/setup.sh` does).
- [ ] Record the new release in `scripts/setup.sh` (`QEMU_VERSION`).  Either
      keep the directory named `patches/qemu-<new-version>/` (rename/copy the
      rebased series) or adjust `stage_qemu`'s patch-directory lookup if you
      intentionally keep the old directory name.

## 2. Apply and rebase the patch series

- [ ] Apply the existing series:
      `git am patches/qemu-11.1.4/*.patch`
- [ ] If `git am` conflicts, resolve only in the files the series already
      touches: `hw/misc/rp_proxy.c`, `include/hw/misc/rp_proxy.h`,
      `hw/misc/Kconfig`, `hw/misc/meson.build`, `hw/riscv/virt.c`,
      `hw/riscv/Kconfig`, `include/hw/riscv/virt.h`,
      `hw/riscv/openvecu_generic.c`, `hw/riscv/meson.build`.  Do **not**
      patch core execution files.
- [ ] If APIs changed (memory-region attrs, QOM/device properties, bottom
      halves, `qemu_irq`, PLIC wiring, object finalize/exit notifier, plugin
      symbol lookup), adapt the device/machine wiring in those files only.
- [ ] Export a clean series with `git format-patch` into the patch directory;
      remove or replace older patches for the superseded QEMU release.
- [ ] Verify the series applies to a pristine copy of the new baseline with
      `git am` (fresh detached worktree is ideal).

## 3. Guardrail and diffstat checks

- [ ] Forbidden paths must be empty:
      ```bash
      git diff --name-only <base>..HEAD | grep -E '^(target|tcg|accel|softmmu)/|^vl\.c$'
      # expected: no output
      ```
- [ ] Print the diffstat (`git diff --stat <base>..HEAD`) and confirm it still
      looks like the small `hw/misc` + `virt` + generic skeleton machine
      series.
- [ ] Confirm `bash scripts/ci_fast.sh` reports the patch series forbidden
      paths as `NONE`.

## 4. Rebuild and verify

- [ ] Configure/build the `riscv32` target with plugins:
      ```bash
      ninja -C build-qemu qemu-system-riscv32
      bash scripts/build_plugin.sh
      ```
      (or run `bash scripts/setup.sh qemu plugin` on a fresh tree).
- [ ] Verify the plugin still resolves `rp_proxy_timing_register` and
      `rp_proxy_timing_sync` from the QEMU binary (run `scripts/test_rp_proxy.sh`;
      a missing symbol or timing-hook mismatch fails immediately).
- [ ] Run the full regression suite:
      - [ ] `bash scripts/run_checks.sh`
        (includes `python3 scripts/check_disasm.py`; QEMU
        disassembly-text changes must be inspected with `--show-actual` and
        timing regexes/golden snapshots updated deliberately, not silently)
      - [ ] `bash scripts/test_rp_proxy.sh`
      - [ ] `bash scripts/test_generic_machine.sh`
      - [ ] `bash scripts/demo_level4.sh`
      - [ ] `bash scripts/bench_speed.sh --mode steady`
- [ ] Confirm clean shutdown: peers exit, no stale `.sock` files, exit status
      matches the guest finisher.
- [ ] Update `README.md`, `docs/rp_proxy.md`, `docs/chip_manifest.md`,
      `docs/validation.md` and `scripts/check_disasm.py`'s pinned-version
      comment with the new QEMU version and exact measured results.

## 5. Done criteria

- [ ] `git am` applies on pristine new QEMU; zero forbidden-path edits.
- [ ] The QEMU `riscv32` target builds and `scripts/check_disasm.py` passes.
- [ ] `run_checks.sh`, `test_rp_proxy.sh`, `demo_level4.sh` and
      `bench_speed.sh` pass, or any known change is documented honestly.
- [ ] No vendor manual text or generated build artifacts are committed.
