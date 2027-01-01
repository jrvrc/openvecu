/*
 * Copyright (c) 2026 jrvrc
 * SPDX-License-Identifier: Apache-2.0
 *
 * Optional SystemC peer <-> Vector SIL Kit node-boundary adapter.
 */
#ifndef CYCLEMODEL_SILKIT_NODE_HPP
#define CYCLEMODEL_SILKIT_NODE_HPP

#include <cstdint>
#include <string>

#define RP_SILKIT_EVENT_MAGIC 0x52504e45u

enum {
    RP_SILKIT_EV_HELLO = 0,
    RP_SILKIT_EV_READ = 1,
    RP_SILKIT_EV_WRITE = 2,
    RP_SILKIT_EV_INTERRUPT = 3,
    RP_SILKIT_EV_WATCHDOG = 4,
};

typedef struct RpSilKitEvent {
    uint32_t magic;
    uint32_t kind;
    uint64_t value;
    uint64_t cycle;
    uint64_t ns;
    char label[24];
} RpSilKitEvent;

bool silkit_node_init(const std::string &name, const std::string &uri,
                      const std::string &topic_prefix);
void silkit_node_publish(const char *kind, uint64_t value, uint64_t cycle,
                         uint64_t ns);
void silkit_node_shutdown(void);

#endif /* CYCLEMODEL_SILKIT_NODE_HPP */
