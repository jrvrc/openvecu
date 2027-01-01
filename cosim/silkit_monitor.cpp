/*
 * Copyright (c) 2026 jrvrc
 * SPDX-License-Identifier: Apache-2.0
 *
 * Minimal SIL Kit subscriber used to verify the SystemC peer's node-boundary
 * event stream (topic <prefix>/tx).
 */
#include <silkit/SilKit.hpp>
#include <silkit/services/orchestration/all.hpp>
#include <silkit/services/pubsub/all.hpp>

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdio>
#include <cstring>
#include <mutex>
#include <string>

#include "silkit_node.hpp"

int main(int argc, char **argv)
{
    std::string name = "rp_monitor";
    std::string uri = "silkit://localhost:8501";
    std::string topic = "rp";
    std::string log_path;
    int expect = 1;
    int timeout_ms = 10000;

    for (int i = 1; i < argc; i++) {
        const char *a = argv[i];
        const char *v = (i + 1 < argc) ? argv[i + 1] : nullptr;
        if (!std::strcmp(a, "--name") && v) { name = v; i++; }
        else if (!std::strcmp(a, "--uri") && v) { uri = v; i++; }
        else if (!std::strcmp(a, "--topic") && v) { topic = v; i++; }
        else if (!std::strcmp(a, "--log") && v) { log_path = v; i++; }
        else if (!std::strcmp(a, "--expect") && v) { expect = std::atoi(v); i++; }
        else if (!std::strcmp(a, "--timeout-ms") && v) { timeout_ms = std::atoi(v); i++; }
    }

    FILE *log = log_path.empty() ? nullptr : std::fopen(log_path.c_str(), "w");
    std::mutex mu;
    std::condition_variable cv;
    std::atomic<int> count{0};

    try {
        auto cfg = SilKit::Config::ParticipantConfigurationFromString("");
        auto participant = SilKit::CreateParticipant(cfg, name, uri);
        auto lifecycle = participant->CreateLifecycleService(
            {SilKit::Services::Orchestration::OperationMode::Autonomous});
        auto subscriber = participant->CreateDataSubscriber(
            "rp_tx",
            SilKit::Services::PubSub::PubSubSpec(topic + "/tx",
                                                 "application/x-rp-event"),
            [&](SilKit::Services::PubSub::IDataSubscriber *,
                const SilKit::Services::PubSub::DataMessageEvent &event) {
                if (event.data.size() < sizeof(RpSilKitEvent)) {
                    return;
                }
                RpSilKitEvent ev;
                std::memcpy(&ev, event.data.data(), sizeof(ev));
                if (ev.magic != RP_SILKIT_EVENT_MAGIC) {
                    return;
                }
                if (log) {
                    std::fprintf(log,
                                 "{\"kind\":%u,\"label\":\"%.24s\","
                                 "\"value\":%llu,\"cycle\":%llu,\"ns\":%llu}\n",
                                 ev.kind, ev.label,
                                 (unsigned long long)ev.value,
                                 (unsigned long long)ev.cycle,
                                 (unsigned long long)ev.ns);
                    std::fflush(log);
                }
                int c = ++count;
                if (c >= expect) {
                    std::lock_guard<std::mutex> lk(mu);
                    cv.notify_all();
                }
            });
        auto future = lifecycle->StartLifecycle();
        {
            std::unique_lock<std::mutex> lk(mu);
            cv.wait_for(lk, std::chrono::milliseconds(timeout_ms),
                        [&] { return count.load() >= expect; });
        }
        lifecycle->Stop("monitor done");
        if (future.valid()) {
            future.get();
        }
        participant.reset();
    } catch (const std::exception &e) {
        std::fprintf(stderr, "sc_silkit_monitor: %s\n", e.what());
        if (log) std::fclose(log);
        return 1;
    }
    if (log) std::fclose(log);
    int got = count.load();
    std::printf("SILKIT_MONITOR events=%d expected=%d\n", got, expect);
    return got >= expect ? 0 : 1;
}
