/*
 * Copyright (c) 2026 jrvrc
 * SPDX-License-Identifier: Apache-2.0
 *
 * Minimal Remote-Port-like wire framing shared by the Apache-2.0 external
 * peers.  The GPL-2.0-or-later QEMU device carries its own copy of the same
 * constants so the licensing boundary stays clean; docs/rp_proxy.md is the
 * normative specification.
 */
#ifndef COSIM_RP_WIRE_H
#define COSIM_RP_WIRE_H

#include <stdint.h>
#include <stddef.h>

#define RP_WIRE_MAGIC 0x31585052u /* bytes 'R','P','X','1' */
#define RP_WIRE_VERSION 1u
#define RP_WIRE_HEADER_SIZE 16u
#define RP_WIRE_MAX_PAYLOAD 4096u
#define RP_WIRE_DMA_MAX 256u

enum {
    RP_MSG_HELLO = 1,
    RP_MSG_HELLO_ACK = 2,
    RP_MSG_READ = 3,
    RP_MSG_READ_RESP = 4,
    RP_MSG_WRITE = 5,
    RP_MSG_WRITE_RESP = 6,
    RP_MSG_INTERRUPT = 7,
    RP_MSG_SYNC = 8,
    RP_MSG_SYNC_RESP = 9,
    RP_MSG_DMA_WRITE = 10,
    RP_MSG_DMA_WRITE_RESP = 11,
    RP_MSG_DMA_READ = 12,
    RP_MSG_DMA_READ_RESP = 13,
};

enum {
    RP_STATUS_OK = 0,
    RP_STATUS_ERROR = 1,
    RP_STATUS_UNSUPPORTED = 2,
};

enum {
    RP_FEATURE_IRQ = 1u << 0,
    RP_FEATURE_DMA = 1u << 1,
    RP_FEATURE_SYNC = 1u << 2,
};

static inline void rp_put_u16(uint8_t *p, uint16_t v)
{
    p[0] = (uint8_t)(v & 0xff);
    p[1] = (uint8_t)((v >> 8) & 0xff);
}

static inline void rp_put_u32(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)(v & 0xff);
    p[1] = (uint8_t)((v >> 8) & 0xff);
    p[2] = (uint8_t)((v >> 16) & 0xff);
    p[3] = (uint8_t)((v >> 24) & 0xff);
}

static inline void rp_put_u64(uint8_t *p, uint64_t v)
{
    rp_put_u32(p, (uint32_t)v);
    rp_put_u32(p + 4, (uint32_t)(v >> 32));
}

static inline uint16_t rp_get_u16(const uint8_t *p)
{
    return (uint16_t)((uint16_t)p[0] | ((uint16_t)p[1] << 8));
}

static inline uint32_t rp_get_u32(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static inline uint64_t rp_get_u64(const uint8_t *p)
{
    return (uint64_t)rp_get_u32(p) | ((uint64_t)rp_get_u32(p + 4) << 32);
}

#endif /* COSIM_RP_WIRE_H */
