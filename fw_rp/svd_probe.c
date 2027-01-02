/*
 * Copyright (c) 2026 jrvrc
 * SPDX-License-Identifier: Apache-2.0
 *
 * Normal bare-metal ELF used by scripts/test_generic_machine.sh to exercise
 * the synthetic SVD register map on the openvecu-generic machine with the
 * register-backed svd_stub_peer. It has no QEMU markers or test hooks.
 */
#include "rp_platform.h"

#define SYSCTRL_BASE      0x10002400u
#define SYSCTRL_REG(off)  (*(volatile uint32_t *)(SYSCTRL_BASE + (off)))
#define STUBREG_BASE      0x10004000u

#define SYSCTRL_CTRL       0x00u
#define SYSCTRL_STATUS     0x04u
#define SYSCTRL_IRQ_STATUS 0x08u
#define SYSCTRL_IRQ_ENABLE 0x0cu
#define SYSCTRL_COMMAND    0x10u
#define SYSCTRL_COUNTER    0x14u
#define SYSCTRL_LOCK_KEY   0x18u
#define SYSCTRL_VERSION    0x1cu

static uint32_t failures;

void rp_guest_irq(void)
{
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

int main(void)
{
    uint32_t v;

    rp_platform_init();
    rp_puts("SVD_PROBE start\n");

    /* Reset values from the synthetic SVD. */
    check(RP_REG(RP_ID) == 0x52500001u, "rp_id_reset");
    RP_REG(RP_SCRATCH) = 0x13572468u;
    check(RP_REG(RP_SCRATCH) == 0x13572468u, "rp_scratch_rw");
    RP_REG(RP_STATUS) = 0xffffffffu;
    check(RP_REG(RP_STATUS) == 0u, "rp_status_ro_ignored");

    check(SYSCTRL_REG(SYSCTRL_CTRL) == 0x00000001u, "sysctrl_ctrl_reset");
    SYSCTRL_REG(SYSCTRL_CTRL) = 0xffffffffu;
    check(SYSCTRL_REG(SYSCTRL_CTRL) == 0x0000000fu, "sysctrl_ctrl_rw_mask");
    SYSCTRL_REG(SYSCTRL_CTRL) = 0x0000000fu;
    check(SYSCTRL_REG(SYSCTRL_CTRL) == 0x0000000fu, "sysctrl_ctrl_rw");

    check(SYSCTRL_REG(SYSCTRL_STATUS) == 0x00000005u, "sysctrl_status_reset");
    SYSCTRL_REG(SYSCTRL_STATUS) = 0xffffffffu;
    check(SYSCTRL_REG(SYSCTRL_STATUS) == 0x00000005u,
          "sysctrl_status_ro_ignored");

    check(SYSCTRL_REG(SYSCTRL_IRQ_STATUS) == 0x00000003u,
          "sysctrl_irq_status_reset");
    SYSCTRL_REG(SYSCTRL_IRQ_STATUS) = 0x00000001u;
    check(SYSCTRL_REG(SYSCTRL_IRQ_STATUS) == 0x00000002u,
          "sysctrl_irq_status_w1c_overflow");
    SYSCTRL_REG(SYSCTRL_IRQ_STATUS) = 0x00000002u;
    check(SYSCTRL_REG(SYSCTRL_IRQ_STATUS) == 0x00000000u,
          "sysctrl_irq_status_w1c_timeout");
    SYSCTRL_REG(SYSCTRL_IRQ_STATUS) = 0x00000000u;
    check(SYSCTRL_REG(SYSCTRL_IRQ_STATUS) == 0x00000000u,
          "sysctrl_irq_status_w0_preserves");

    SYSCTRL_REG(SYSCTRL_IRQ_ENABLE) = 0x00000003u;
    check(SYSCTRL_REG(SYSCTRL_IRQ_ENABLE) == 0x00000003u,
          "sysctrl_irq_enable_rw");

    SYSCTRL_REG(SYSCTRL_COMMAND) = 0x00000001u;
    check(SYSCTRL_REG(SYSCTRL_COMMAND) == 0x00000000u,
          "sysctrl_command_wo_reads_zero");

    SYSCTRL_REG(SYSCTRL_COUNTER) = 0x00451234u;
    check(SYSCTRL_REG(SYSCTRL_COUNTER) == 0x00451234u,
          "sysctrl_counter_rw");

    check(SYSCTRL_REG(SYSCTRL_LOCK_KEY) == 0x00000000u,
          "sysctrl_lock_key_reset");
    SYSCTRL_REG(SYSCTRL_LOCK_KEY) = 0x12345678u;
    check(SYSCTRL_REG(SYSCTRL_LOCK_KEY) == 0x12345678u,
          "sysctrl_lock_key_write_once");
    SYSCTRL_REG(SYSCTRL_LOCK_KEY) = 0x87654321u;
    check(SYSCTRL_REG(SYSCTRL_LOCK_KEY) == 0x12345678u,
          "sysctrl_lock_key_second_write_ignored");

    check(SYSCTRL_REG(SYSCTRL_VERSION) == 0x00010203u,
          "sysctrl_version_reset");
    SYSCTRL_REG(SYSCTRL_VERSION) = 0xffffffffu;
    check(SYSCTRL_REG(SYSCTRL_VERSION) == 0x00010203u,
          "sysctrl_version_ro_ignored");

    /* The STUBREG window is mapped with create_unimplemented_device(). */
    v = *(volatile uint32_t *)(STUBREG_BASE + 0x00u);
    (void)v;

    if (failures == 0u) {
        rp_puts("SVD_PROBE PASS\n");
        rp_finish(1, 0);
    } else {
        rp_puts("SVD_PROBE FAIL code=");
        rp_puthex(failures);
        rp_puts("\n");
        rp_finish(0, failures);
    }
    return 0;
}
