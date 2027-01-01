/*
 * Copyright (c) 2026 jrvrc
 * SPDX-License-Identifier: Apache-2.0
 *
 * Minimal start-up for an unmodified ELF test: no 0xFFFFFFFF marker store,
 * only the machine's normal exit mechanism (sifive_test finisher on virt).
 */
    .section .text.vec
    j    _start

    .section .text.start
    .globl _start
_start:
    la   sp, _stack_top
    call main
    li   t0, 0x100000
    li   t1, 0x5555
    sw   t1, 0(t0)
1:  j    1b
