# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
CC      = riscv64-unknown-elf-gcc
OBJCOPY = riscv64-unknown-elf-objcopy
OBJDUMP = riscv64-unknown-elf-objdump
CFLAGS  ?= -O2 -march=rv32im -mabi=ilp32 -nostdlib -ffreestanding -fno-builtin -static -Wall
LDFLAGS := -T link.ld -Wl,--gc-sections -Wl,-Map=bench.map

all: bench.elf bench.bin bench.dis timetest.elf silkit_demo.elf bench_loop.elf no_marker.elf

timetest.elf: crt0.S timetest.c link.ld
	$(CC) $(CFLAGS) $(LDFLAGS) crt0.S timetest.c -o $@ -lgcc

silkit_demo.elf: crt0.S silkit_demo.c link.ld
	$(CC) $(CFLAGS) $(LDFLAGS) crt0.S silkit_demo.c -o $@ -lgcc

bench.elf: crt0.S bench.c link.ld
	$(CC) $(CFLAGS) $(LDFLAGS) crt0.S bench.c -o $@ -lgcc

no_marker.elf: crt0_nomarker.S no_marker.c link.ld
	$(CC) $(CFLAGS) $(LDFLAGS) crt0_nomarker.S no_marker.c -o $@ -lgcc

bench_loop.elf: crt0.S bench_loop.c link.ld
	$(CC) $(CFLAGS) -DLOOP_ITERS=3600000u $(LDFLAGS) crt0.S bench_loop.c -o $@ -lgcc

bench.bin: bench.elf
	$(OBJCOPY) -O binary $< $@

bench.dis: bench.elf
	$(OBJDUMP) -d $< > $@

clean:
	rm -f bench.elf bench.bin bench.dis bench.map timetest.elf silkit_demo.elf bench_loop.elf bench_loop.dis no_marker.elf no_marker.dis
