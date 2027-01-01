/*
 * Copyright (c) 2026 jrvrc
 * SPDX-License-Identifier: Apache-2.0
 *
 * Small firmware image with no exit-marker store (used by exit_check.sh).
 */
#include <stdint.h>

static volatile uint32_t sink;

int main(void)
{
    uint32_t a = 1;
    for (int i = 0; i < 200; i++) {
        a = a * 3u + 1u;
        a ^= a >> 3;
    }
    sink = a;
    return 0;
}
