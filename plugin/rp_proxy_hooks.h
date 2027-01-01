/*
 * ABI between plugin/cyclemodel.c and the optional hw/misc/rp_proxy.c device.
 *
 * Copyright (c) 2026 jrvrc
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#ifndef RP_PROXY_HOOKS_H
#define RP_PROXY_HOOKS_H

#include <stdint.h>

#define RP_PROXY_HOOKS_ABI 1u

typedef struct RpProxyTimingHooks {
    uint32_t abi_version;   /* must be RP_PROXY_HOOKS_ABI */
    uint32_t reserved;
    uint64_t (*get_cycles)(void);
    uint64_t (*get_hz)(void);
    void (*advance_cycles)(uint64_t delta);
} RpProxyTimingHooks;

#endif /* RP_PROXY_HOOKS_H */
