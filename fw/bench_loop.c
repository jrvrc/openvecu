/*
 * Copyright (c) 2026 jrvrc
 * SPDX-License-Identifier: Apache-2.0
 *
 * Steady-state speed workload: a long-running mixed ALU/branch/load/store
 * loop so that QEMU start-up is a small fraction of the measured wall time.
 */
#include <stdint.h>

#ifndef LOOP_ITERS
#define LOOP_ITERS 10000000u
#endif

static volatile uint32_t sink;
static uint32_t buf[256];

int main(void)
{
    uint32_t a = 1, b = 2, c = 3;

    for (uint32_t i = 0; i < LOOP_ITERS; i++) {
        a = a + b;
        b = b ^ a;
        c = c + (i & 31u);
        buf[i & 255u] = c;
        if (a & 1u) {
            a = (a << 1) + a + 1u;
        } else {
            a ^= c;
        }
    }
    sink = a + b + c + buf[0];
    return 0;
}
