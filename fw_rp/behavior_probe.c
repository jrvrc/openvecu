/*
 * Copyright (c) 2026 jrvrc
 * SPDX-License-Identifier: Apache-2.0
 *
 * Normal bare-metal ELF used by scripts/test_behavior_demo.sh to exercise
 * declarative behavior.toml rules end-to-end over the Remote-Port rp_proxy:
 * delayed write handshake, periodic timer + read-to-clear + PLIC IRQ, and
 * watchdog kick/expiry. It has no QEMU markers or test hooks.
 */
#include "rp_platform.h"

#define SYSCTRL_BASE        0x10002400u
#define SYSCTRL_REG(off)    (*(volatile uint32_t *)(SYSCTRL_BASE + (off)))

#define SYSCTRL_CTRL        0x00u
#define SYSCTRL_STATUS      0x04u
#define SYSCTRL_COMMAND     0x10u
#define SYSCTRL_TIMER_CTRL  0x20u
#define SYSCTRL_TIMER_PERIOD 0x24u
#define SYSCTRL_TIMER_COUNT 0x28u
#define SYSCTRL_TIMER_STATUS 0x2cu
#define SYSCTRL_WDOG_CTRL   0x30u
#define SYSCTRL_WDOG_TIMEOUT 0x34u
#define SYSCTRL_WDOG_KICK   0x38u
#define SYSCTRL_WDOG_STATUS 0x3cu

#define STATUS_LOCKED       (1u << 1)
#define CTRL_IRQ_EN         (1u << 3)

static volatile uint32_t failures;
static volatile uint32_t timer_irqs;
static volatile uint32_t timer_isr_status;

void rp_guest_irq(void)
{
    uint32_t st = SYSCTRL_REG(SYSCTRL_TIMER_STATUS);
    /* Read-to-clear already cleared PENDING; W1C write is harmless. */
    SYSCTRL_REG(SYSCTRL_TIMER_STATUS) = 1u;
    SYSCTRL_REG(SYSCTRL_TIMER_CTRL) = 0u;
    SYSCTRL_REG(SYSCTRL_CTRL) =
        SYSCTRL_REG(SYSCTRL_CTRL) & ~CTRL_IRQ_EN;
    timer_isr_status = st;
    timer_irqs++;
}

static void check(int cond, const char *name)
{
    if (cond) {
        rp_puts("PASS ");
        rp_puts(name);
        rp_puts("\n");
    } else {
        failures++;
        rp_puts("FAIL ");
        rp_puts(name);
        rp_puts("\n");
    }
}

static void spin(uint32_t n)
{
    for (volatile uint32_t i = 0; i < n; i++) {
    }
}

int main(void)
{
    uint32_t v;
    uint32_t budget;

    rp_platform_init();
    rp_puts("BEHAVIOR_PROBE start\n");

    /* 1. Delayed write handshake: COMMAND.TRIGGER -> STATUS.LOCKED. */
    SYSCTRL_REG(SYSCTRL_COMMAND) = 1u;
    budget = 200000u;
    while (!(SYSCTRL_REG(SYSCTRL_STATUS) & STATUS_LOCKED) && budget > 0u) {
        budget--;
    }
    check((SYSCTRL_REG(SYSCTRL_STATUS) & STATUS_LOCKED) != 0u &&
          budget > 0u, "delayed_lock_set");
    SYSCTRL_REG(SYSCTRL_COMMAND) = 2u;
    budget = 200000u;
    while ((SYSCTRL_REG(SYSCTRL_STATUS) & STATUS_LOCKED) && budget > 0u) {
        budget--;
    }
    check((SYSCTRL_REG(SYSCTRL_STATUS) & STATUS_LOCKED) == 0u &&
          budget > 0u, "delayed_lock_clear");

    /* 2. Periodic timer -> PENDING -> PLIC IRQ -> guest ISR. */
    SYSCTRL_REG(SYSCTRL_TIMER_CTRL) = 0u;
    SYSCTRL_REG(SYSCTRL_TIMER_STATUS) = 1u;
    SYSCTRL_REG(SYSCTRL_TIMER_PERIOD) = 256u;
    SYSCTRL_REG(SYSCTRL_CTRL) =
        SYSCTRL_REG(SYSCTRL_CTRL) | CTRL_IRQ_EN;
    timer_irqs = 0u;
    timer_isr_status = 0u;
    SYSCTRL_REG(SYSCTRL_TIMER_CTRL) = 1u;
    budget = 400000u;
    while (timer_irqs == 0u && budget > 0u) {
        budget--;
    }
    check(timer_irqs != 0u && (timer_isr_status & 1u) != 0u &&
          rp_irq_count != 0u && rp_last_irq_source == RP_IRQ_SOURCE,
          "timer_irq_guest_isr");
    v = SYSCTRL_REG(SYSCTRL_TIMER_COUNT);
    check(v != 0u, "timer_count_advanced");
    SYSCTRL_REG(SYSCTRL_TIMER_CTRL) = 0u;
    SYSCTRL_REG(SYSCTRL_CTRL) =
        SYSCTRL_REG(SYSCTRL_CTRL) & ~CTRL_IRQ_EN;

    /* 3. Watchdog: kicks keep it alive; stopping kicks expires it. */
    SYSCTRL_REG(SYSCTRL_WDOG_CTRL) = 0u;
    SYSCTRL_REG(SYSCTRL_WDOG_STATUS) = 1u;
    SYSCTRL_REG(SYSCTRL_WDOG_TIMEOUT) = 20000u;
    SYSCTRL_REG(SYSCTRL_WDOG_CTRL) = 1u;
    for (int i = 0; i < 3; i++) {
        spin(200u);
        SYSCTRL_REG(SYSCTRL_WDOG_KICK) = 1u;
    }
    check((SYSCTRL_REG(SYSCTRL_WDOG_STATUS) & 1u) == 0u,
          "watchdog_kick_keeps_alive");
    budget = 500000u;
    while (!(SYSCTRL_REG(SYSCTRL_WDOG_STATUS) & 1u) && budget > 0u) {
        budget--;
    }
    check((SYSCTRL_REG(SYSCTRL_WDOG_STATUS) & 1u) != 0u &&
          budget > 0u, "watchdog_expired");

    if (failures == 0u) {
        rp_puts("BEHAVIOR_PROBE PASS\n");
        rp_finish(1, 0);
    } else {
        rp_puts("BEHAVIOR_PROBE FAIL code=");
        rp_puthex(failures);
        rp_puts("\n");
        rp_finish(0, failures);
    }
    return 0;
}
