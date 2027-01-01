/*
 * Copyright (c) 2026 jrvrc
 * SPDX-License-Identifier: Apache-2.0
 */
#include "rp_platform.h"

extern void trap_entry(void);

volatile uint32_t rp_fault_count;
volatile uint32_t rp_fault_cause;
volatile uint32_t rp_fault_addr;
volatile uint32_t rp_irq_count;
volatile uint32_t rp_last_irq_source;

void rp_putc(char c)
{
    *(volatile uint8_t *)UART0_BASE = (uint8_t)c;
}

void rp_puts(const char *s)
{
    while (*s) {
        rp_putc(*s++);
    }
}

void rp_puthex(uint32_t v)
{
    static const char hex[] = "0123456789abcdef";
    rp_puts("0x");
    for (int i = 28; i >= 0; i -= 4) {
        rp_putc(hex[(v >> i) & 0xf]);
    }
}

void rp_finish(int pass, uint32_t code)
{
    *(volatile uint32_t *)SIFIVE_TEST_BASE =
        pass ? 0x5555u : (0x3333u | (code << 16));
    for (;;) {
    }
}

void rp_platform_init(void)
{
    *(volatile uint32_t *)(PLIC_PRIORITY + 4u * RP_IRQ_SOURCE) = 7u;
    *(volatile uint32_t *)PLIC_ENABLE0 |= (1u << RP_IRQ_SOURCE);
    *(volatile uint32_t *)(PLIC_CONTEXT0 + 0u) = 0u;

    __asm__ volatile("csrw mtvec, %0" :: "r"((uint32_t)(uintptr_t)trap_entry));
    __asm__ volatile("csrs mie, %0" :: "r"(1u << 11));    /* MEIE */
    __asm__ volatile("csrs mstatus, %0" :: "r"(1u << 3)); /* MIE */
}

uint32_t trap_handler(uint32_t mcause, uint32_t mepc, uint32_t mtval)
{
    if (mcause & 0x80000000u) {
        if ((mcause & 0x7fffffffu) == 11u) {
            uint32_t src = *(volatile uint32_t *)(PLIC_CONTEXT0 + 4u);
            if (src) {
                rp_irq_count++;
                rp_last_irq_source = src;
                if (src == RP_IRQ_SOURCE) {
                    rp_guest_irq();
                }
                *(volatile uint32_t *)(PLIC_CONTEXT0 + 4u) = src;
            }
        }
        return mepc;
    }
    rp_fault_count++;
    rp_fault_cause = mcause;
    rp_fault_addr = mtval;
    return mepc + 4u;
}
