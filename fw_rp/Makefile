# Copyright (c) 2026 jrvrc
# SPDX-License-Identifier: Apache-2.0
CC      = riscv64-unknown-elf-gcc
OBJDUMP = riscv64-unknown-elf-objdump
CFLAGS  ?= -O2 -march=rv32im_zicsr -mabi=ilp32 -nostdlib -ffreestanding -fno-builtin -static -Wall -mcmodel=medany
LDFLAGS := -T link.ld -Wl,--gc-sections -Wl,--no-relax

all: rp_test.elf rt_demo.elf svd_probe.elf behavior_probe.elf

rp_test.elf: crt0.S rp_platform.c rp_test.c rp_platform.h link.ld
	$(CC) $(CFLAGS) $(LDFLAGS) -Wl,-Map=rp_test.map crt0.S rp_platform.c rp_test.c -o $@ -lgcc

rt_demo.elf: crt0.S rp_platform.c rt_demo.c rp_platform.h link.ld
	$(CC) $(CFLAGS) $(LDFLAGS) -Wl,-Map=rt_demo.map crt0.S rp_platform.c rt_demo.c -o $@ -lgcc

svd_probe.elf: crt0.S rp_platform.c svd_probe.c rp_platform.h link.ld
	$(CC) $(CFLAGS) $(LDFLAGS) -Wl,-Map=svd_probe.map crt0.S rp_platform.c svd_probe.c -o $@ -lgcc

behavior_probe.elf: crt0.S rp_platform.c behavior_probe.c rp_platform.h link.ld
	$(CC) $(CFLAGS) $(LDFLAGS) -Wl,-Map=behavior_probe.map crt0.S rp_platform.c behavior_probe.c -o $@ -lgcc

clean:
	rm -f rp_test.elf rt_demo.elf svd_probe.elf behavior_probe.elf rp_test.map rt_demo.map svd_probe.map behavior_probe.map
