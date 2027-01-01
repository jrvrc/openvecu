/*
 * Copyright (c) 2026 jrvrc
 * SPDX-License-Identifier: Apache-2.0
 *
 * Realistic bare-metal periodic task demo (unmodified ELF):
 *   - periodic peer timer interrupt (external IRQ through PLIC)
 *   - Task A: peripheral register transaction over the Remote-Port proxy
 *   - Task B: deterministic control-law / PRNG workload
 *   - peer watchdog kick every period
 *   - normal sifive_test PASS/FAIL exit
 *
 * The same ELF is run against the flat 1-cycle model and a datasheet model
 * with wait states and peer b_transport delay.  There are no plugin markers
 * and no flat/timed test hooks in the firmware.
 */
#include "rp_platform.h"

#ifndef DEMO_TIMER_PERIOD
#define DEMO_TIMER_PERIOD 12000u
#endif
#ifndef DEMO_WORK_ITERS
#define DEMO_WORK_ITERS 256u
#endif
#ifndef DEMO_RUN_TICKS
#define DEMO_RUN_TICKS 4u
#endif

static volatile uint32_t ticks;
static volatile uint32_t in_task;
static volatile uint32_t task_iters;
static volatile uint32_t sink;

static void puthex64(uint64_t v)
{
    rp_puthex((uint32_t)(v >> 32));
    /* rp_puthex already emitted 0x; print low half without the prefix */
    static const char hex[] = "0123456789abcdef";
    for (int i = 28; i >= 0; i -= 4) {
        rp_putc(hex[((uint32_t)v >> i) & 0xf]);
    }
}

void rp_guest_irq(void)
{
    uint32_t st = RP_REG(RP_STATUS);

    if (st & 4u) {
        uint64_t c = rp_cycle();
        RP_REG(RP_IRQ_ACK) = 1;
        rp_puts("RT_DEMO FAIL watchdog_expired cycle=");
        puthex64(c);
        rp_puts("\n");
        rp_finish(0, 2);
    }
    if (st & 2u) {
        if (in_task) {
            uint64_t c = rp_cycle();
            RP_REG(RP_IRQ_ACK) = 1;
            rp_puts("RT_DEMO FAIL deadline_overrun cycle=");
            puthex64(c);
            rp_puts(" iter=");
            rp_puthex(task_iters);
            rp_puts("\n");
            rp_finish(0, 1);
        }
        RP_REG(RP_IRQ_ACK) = 1;
        ticks++;
        RP_REG(RP_TIMER_START) = DEMO_TIMER_PERIOD;
    }
}

static void task_peripheral(uint32_t iter)
{
    uint32_t pattern = 0x5a000000u ^ (iter * 0x01010101u);
    RP_REG(RP_SCRATCH) = pattern;
    if (RP_REG(RP_SCRATCH) != pattern) {
        rp_puts("RT_DEMO FAIL peripheral_mismatch\n");
        rp_finish(0, 3);
    }
}

static void task_compute(uint32_t iter)
{
    uint32_t x = 0x12345678u ^ iter;
    uint32_t acc = 0;

    for (uint32_t i = 0; i < DEMO_WORK_ITERS; i++) {
        x = x * 1664525u + 1013904223u;
        x ^= x >> 13;
        acc += x;
    }
    sink = acc;
}

int main(void)
{
    uint32_t iter = 0;

    rp_platform_init();
    rp_puts("RT_DEMO start\n");
    RP_REG(RP_WDG_KICK) = 1u;
    RP_REG(RP_TIMER_START) = DEMO_TIMER_PERIOD;

    while (ticks < DEMO_RUN_TICKS) {
        uint32_t t = ticks;
        while (ticks == t) {
            __asm__ volatile("" ::: "memory");
        }
        RP_REG(RP_WDG_KICK) = 1u;
        task_iters = iter;
        in_task = 1u;
        task_peripheral(iter);
        task_compute(iter);
        in_task = 0u;
        iter++;
    }

    RP_REG(RP_TIMER_START) = 0u;
    RP_REG(RP_IRQ_ACK) = 1u;
    rp_puts("RT_DEMO PASS iterations=");
    rp_puthex(iter);
    rp_puts(" ticks=");
    rp_puthex(ticks);
    rp_puts(" cycle=");
    puthex64(rp_cycle());
    rp_puts("\n");
    rp_finish(1, 0);
    return 0;
}
