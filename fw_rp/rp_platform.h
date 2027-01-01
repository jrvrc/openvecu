/*
 * Copyright (c) 2026 jrvrc
 * SPDX-License-Identifier: Apache-2.0
 */
#ifndef RP_PLATFORM_H
#define RP_PLATFORM_H

#include <stdint.h>

#define RP_BASE          0x10002000u
#define RP_REG(off)      (*(volatile uint32_t *)(RP_BASE + (off)))
#define RP_VALID_MMIO    1

#define UART0_BASE       0x10000000u
#define SIFIVE_TEST_BASE 0x100000u
#define PLIC_BASE        0x0c000000u
#define PLIC_PRIORITY    (PLIC_BASE + 0x0u)
#define PLIC_ENABLE0     (PLIC_BASE + 0x2000u)
#define PLIC_CONTEXT0    (PLIC_BASE + 0x200000u)
#define RP_IRQ_SOURCE    12u

#define RP_ID            0x00u
#define RP_SCRATCH       0x04u
#define RP_STATUS        0x08u
#define RP_CYCLE_LO      0x0cu
#define RP_CYCLE_HI      0x10u
#define RP_ERROR_COUNT   0x14u
#define RP_IRQ_RAISE     0x18u
#define RP_IRQ_ACK       0x1cu
#define RP_TIMER_START   0x20u
#define RP_WDG_KICK      0x24u
#define RP_DMA_ADDR      0x28u
#define RP_DMA_LEN       0x2cu
#define RP_DMA_CMD       0x30u
#define RP_DMA_RESULT    0x34u
#define RP_LAST_CYCLE_LO 0x38u
#define RP_LAST_CYCLE_HI 0x3cu

extern volatile uint32_t rp_fault_count;
extern volatile uint32_t rp_fault_cause;
extern volatile uint32_t rp_fault_addr;
extern volatile uint32_t rp_irq_count;
extern volatile uint32_t rp_last_irq_source;

void rp_platform_init(void);
void rp_guest_irq(void);
void rp_putc(char c);
void rp_puts(const char *s);
void rp_puthex(uint32_t v);
void rp_finish(int pass, uint32_t code);

static inline uint64_t rp_cycle(void)
{
    uint32_t lo = RP_REG(RP_CYCLE_LO);
    uint32_t hi = RP_REG(RP_CYCLE_HI);
    return ((uint64_t)hi << 32) | lo;
}

#endif
