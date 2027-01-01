/*
 * Copyright (c) 2026 jrvrc
 * SPDX-License-Identifier: Apache-2.0
 *
 * Conformance firmware for the minimal Remote-Port proxy.  This is an
 * unmodified ELF: it uses normal MMIO registers, the PLIC and the sifive_test
 * finisher, with no cyclemodel marker or test hook.
 */
#include "rp_platform.h"

static volatile uint32_t isr_seen;
static volatile uint32_t failures;

static uint32_t dma_buf[16] __attribute__((aligned(64)));

void rp_guest_irq(void)
{
    isr_seen++;
    RP_REG(RP_IRQ_ACK) = 1;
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
    uint32_t v, v2, fc, ec;
    uint32_t start;

    rp_platform_init();
    rp_puts("RP_TEST start cycle=");
    rp_puthex((uint32_t)rp_cycle());
    rp_puts("\n");

    /* 1. Real register values from the peer. */
    v = RP_REG(RP_ID);
    check(v == 0x52500001u, "read_id");
    RP_REG(RP_SCRATCH) = 0xa5a55a5au;
    v = RP_REG(RP_SCRATCH);
    RP_REG(RP_SCRATCH) = 0x12345678u;
    v2 = RP_REG(RP_SCRATCH);
    check(v == 0xa5a55a5au && v2 == 0x12345678u, "read_write_scratch");
    RP_REG(RP_SCRATCH) = 0u;

    /* 2. Bus error status: an offset outside the register map must produce a
     * peer error status and a QEMU MEMTX_ERROR / guest access fault. */
    fc = rp_fault_count;
    v = RP_REG(0x100u);
    (void)v;
    ec = RP_REG(RP_ERROR_COUNT);
    check(rp_fault_count == fc + 1u && rp_fault_cause == 5u &&
          ec >= 1u, "bus_error_status");
    rp_puts("  fault cause=");
    rp_puthex(rp_fault_cause);
    rp_puts(" addr=");
    rp_puthex(rp_fault_addr);
    rp_puts(" peer_errors=");
    rp_puthex(ec);
    rp_puts("\n");

    /* 3. INTERRUPT frame -> qemu_irq -> PLIC -> actual guest ISR. */
    isr_seen = 0;
    start = isr_seen;
    RP_REG(RP_IRQ_RAISE) = 1u;
    for (uint32_t i = 0; i < 4000000u && isr_seen == start; i++) {
        __asm__ volatile("" ::: "memory");
    }
    check(isr_seen != 0u && rp_irq_count != 0u &&
          rp_last_irq_source == RP_IRQ_SOURCE, "interrupt_guest_isr");
    rp_puts("  isr_seen=");
    rp_puthex(isr_seen);
    rp_puts(" irq_count=");
    rp_puthex(rp_irq_count);
    rp_puts("\n");

    /* 4. A fixed burst of transactions so the harness can cross-check peer
     * delays against the plugin's synchronous cycle advance. */
    v = 0;
    for (uint32_t i = 0; i < 8u; i++) {
        RP_REG(RP_SCRATCH) = i * 0x01010101u;
        v += RP_REG(RP_SCRATCH);
    }
    check(v == 0x1c1c1c1cu, "transactions");

    /* 5. Optional DMA_WRITE from the peer into guest RAM. */
    for (uint32_t i = 0; i < 16u; i++) {
        dma_buf[i] = 0;
    }
    RP_REG(RP_DMA_ADDR) = (uint32_t)(uintptr_t)&dma_buf[0];
    RP_REG(RP_DMA_LEN) = 64u;
    RP_REG(RP_DMA_CMD) = 1u;
    start = 0;
    for (uint32_t i = 0; i < 2000000u; i++) {
        if (dma_buf[0] != 0u) {
            start = 1;
            break;
        }
        __asm__ volatile("" ::: "memory");
    }
    {
        int ok = start && dma_buf[0] == 0x5d5c5b5au &&
                 dma_buf[1] == 0x61605f5eu && dma_buf[15] == 0x99989796u;
        check(ok, "dma_write_ram");
        rp_puts("  dma0=");
        rp_puthex(dma_buf[0]);
        rp_puts(" dma1=");
        rp_puthex(dma_buf[1]);
        rp_puts("\n");
    }

    rp_puts("RP_TEST ");
    if (failures == 0u) {
        rp_puts("PASS cycle=");
        rp_puthex((uint32_t)rp_cycle());
        rp_puts("\n");
        rp_finish(1, 0);
    } else {
        rp_puts("FAIL code=");
        rp_puthex(failures);
        rp_puts("\n");
        rp_finish(0, failures);
    }
    return 0;
}
