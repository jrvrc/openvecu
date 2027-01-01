/*
 * Copyright (c) 2026 jrvrc
 * SPDX-License-Identifier: Apache-2.0
 */
#include "silkit_node.hpp"

#include "silkit/SilKit.hpp"
#include "silkit/services/orchestration/all.hpp"
#include "silkit/services/pubsub/all.hpp"
#include "silkit/util/Span.hpp"

#include <atomic>
#include <cstdio>
#include <cstring>
#include <future>
#include <memory>
#include <mutex>

namespace {

struct NodeState {
    std::unique_ptr<SilKit::IParticipant> participant;
    SilKit::Services::Orchestration::ILifecycleService *lifecycle = nullptr;
    SilKit::Services::PubSub::IDataPublisher *publisher = nullptr;
    std::future<SilKit::Services::Orchestration::ParticipantState> future;
    bool started = false;
};

std::mutex g_mu;
std::unique_ptr<NodeState> g_node;
std::string g_topic;

} // namespace

bool silkit_node_init(const std::string &name, const std::string &uri,
                      const std::string &topic_prefix)
{
    std::lock_guard<std::mutex> lock(g_mu);
    try {
        auto cfg = SilKit::Config::ParticipantConfigurationFromString("");
        auto node = std::make_unique<NodeState>();
        node->participant = SilKit::CreateParticipant(cfg, name, uri);
        node->lifecycle = node->participant->CreateLifecycleService(
            {SilKit::Services::Orchestration::OperationMode::Autonomous});
        g_topic = topic_prefix + "/tx";
        node->publisher = node->participant->CreateDataPublisher(
            "rp_tx",
            SilKit::Services::PubSub::PubSubSpec(g_topic,
                                                 "application/x-rp-event"),
            4096);
        node->future = node->lifecycle->StartLifecycle();
        node->started = true;
        g_node = std::move(node);
        return true;
    } catch (const std::exception &e) {
        std::fprintf(stderr, "silkit_node: init: %s\n", e.what());
        return false;
    }
}

void silkit_node_publish(const char *kind, uint64_t value, uint64_t cycle,
                         uint64_t ns)
{
    RpSilKitEvent ev;
    std::lock_guard<std::mutex> lock(g_mu);
    if (!g_node || !g_node->publisher) {
        return;
    }
    std::memset(&ev, 0, sizeof(ev));
    ev.magic = RP_SILKIT_EVENT_MAGIC;
    ev.value = value;
    ev.cycle = cycle;
    ev.ns = ns;
    if (!std::strcmp(kind, "read")) {
        ev.kind = RP_SILKIT_EV_READ;
    } else if (!std::strcmp(kind, "write")) {
        ev.kind = RP_SILKIT_EV_WRITE;
    } else if (!std::strcmp(kind, "interrupt")) {
        ev.kind = RP_SILKIT_EV_INTERRUPT;
    } else if (!std::strcmp(kind, "watchdog")) {
        ev.kind = RP_SILKIT_EV_WATCHDOG;
    } else {
        ev.kind = RP_SILKIT_EV_HELLO;
    }
    std::strncpy(ev.label, kind, sizeof(ev.label) - 1);
    try {
        SilKit::Util::Span<const uint8_t> span(
            reinterpret_cast<const uint8_t *>(&ev), sizeof(ev));
        g_node->publisher->Publish(span);
    } catch (const std::exception &e) {
        std::fprintf(stderr, "silkit_node: publish: %s\n", e.what());
    }
}

void silkit_node_shutdown(void)
{
    std::lock_guard<std::mutex> lock(g_mu);
    if (!g_node) {
        return;
    }
    try {
        if (g_node->lifecycle && g_node->started) {
            g_node->lifecycle->Stop("rp_peer done");
            if (g_node->future.valid()) {
                g_node->future.get();
            }
        }
        g_node->participant.reset();
    } catch (const std::exception &e) {
        std::fprintf(stderr, "silkit_node: shutdown: %s\n", e.what());
    }
    g_node.reset();
}
