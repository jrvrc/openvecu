/*
 * Copyright (c) 2026 jrvrc
 * SPDX-License-Identifier: Apache-2.0
 *
 * SystemC TLM-2.0 Remote-Port peer.  The socket server runs in an sc_thread
 * and calls the TLM target's b_transport() through a simple_initiator_socket;
 * the target annotates an sc_time delay and the server converts it to the
 * integer cycle delay returned to QEMU's rp_proxy device.
 */
#include <systemc>
#include <tlm>
#include <tlm_utils/simple_initiator_socket.h>
#include <tlm_utils/simple_target_socket.h>

#include <inttypes.h>
#include <signal.h>
#include <stdarg.h>
#include <cstdarg>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <cerrno>
#include <string>
#include <vector>

#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

#include "rp_wire.h"

#ifdef HAVE_SILKIT
#include "silkit_node.hpp"
#endif

namespace {

volatile sig_atomic_t g_stop = 0;
void on_signal(int sig) { (void)sig; g_stop = 1; }

struct PeerState {
    int fd = -1;
    FILE *log = nullptr;
    uint64_t hz = 100000000ULL;
    uint64_t delay_ns = 0;
    uint64_t sync_delay_cycles = 0;
    uint64_t watchdog_cycles = 0;
    uint8_t dma_pattern = 0x5a;

    uint64_t peer_cycle = 0;
    uint64_t last_qemu_cycle = 0;

    uint32_t scratch = 0;
    uint32_t error_count = 0;
    uint32_t dma_addr = 0;
    uint32_t dma_len = 0;
    uint32_t dma_result = 0;
    bool dma_result_valid = false;

    bool irq_line = false;
    bool timer_armed = false;
    uint64_t timer_expire = 0;
    bool timer_pending = false;
    bool wd_armed = false;
    bool wd_expired = false;
    uint64_t wd_expire = 0;

    uint32_t next_peer_seq = 1;
    bool hello_done = false;
    bool last_ok = false;
};

int read_full(int fd, void *buf, size_t len)
{
    uint8_t *p = static_cast<uint8_t *>(buf);
    while (len > 0 && !g_stop) {
        ssize_t n = ::read(fd, p, len);
        if (n < 0) {
            if (errno == EINTR) continue;
            return -errno;
        }
        if (n == 0) return -ENOTCONN;
        p += n;
        len -= static_cast<size_t>(n);
    }
    return g_stop ? -EINTR : 0;
}

int write_full(int fd, const void *buf, size_t len)
{
    const uint8_t *p = static_cast<const uint8_t *>(buf);
    while (len > 0) {
        ssize_t n = ::send(fd, p, len, MSG_NOSIGNAL);
        if (n < 0) {
            if (errno == EINTR) continue;
            return -errno;
        }
        if (n == 0) return -ENOTCONN;
        p += n;
        len -= static_cast<size_t>(n);
    }
    return 0;
}

bool send_frame(PeerState *p, uint16_t type, uint32_t seq,
                const uint8_t *payload, uint32_t len)
{
    uint8_t hdr[RP_WIRE_HEADER_SIZE];
    rp_put_u32(hdr, RP_WIRE_MAGIC);
    rp_put_u16(hdr + 4, type);
    rp_put_u16(hdr + 6, 0);
    rp_put_u32(hdr + 8, seq);
    rp_put_u32(hdr + 12, len);
    if (write_full(p->fd, hdr, sizeof(hdr)) != 0) return false;
    if (len && write_full(p->fd, payload, len) != 0) return false;
    return true;
}

uint64_t cycles_to_ns(const PeerState *p, uint64_t cycles)
{
    if (!p->hz) return 0;
    return static_cast<uint64_t>(
        (static_cast<__uint128_t>(cycles) * 1000000000ULL) / p->hz);
}

void log_event(PeerState *p, const char *fmt, ...)
{
    if (!p->log) return;
    va_list ap;
    va_start(ap, fmt);
    vfprintf(p->log, fmt, ap);
    va_end(ap);
    fputc('\n', p->log);
    fflush(p->log);
}

void send_interrupt(PeerState *p, bool level, const char *reason)
{
    uint8_t payload[24];
    rp_put_u32(payload, 0);
    rp_put_u32(payload + 4, level ? 1 : 0);
    rp_put_u64(payload + 8, p->peer_cycle);
    rp_put_u64(payload + 16, cycles_to_ns(p, p->peer_cycle));
    send_frame(p, RP_MSG_INTERRUPT, 0, payload, sizeof(payload));
    log_event(p, "{\"event\":\"interrupt\",\"irq\":0,\"level\":%d,"
              "\"cycle\":%" PRIu64 ",\"ns\":%" PRIu64
              ",\"qemu_cycle\":%" PRIu64 ",\"reason\":\"%s\"}",
              level ? 1 : 0, p->peer_cycle, cycles_to_ns(p, p->peer_cycle),
              p->last_qemu_cycle, reason);
#ifdef HAVE_SILKIT
    silkit_node_publish("interrupt", level ? 1 : 0, p->peer_cycle,
                        cycles_to_ns(p, p->peer_cycle));
#endif
}

void set_irq(PeerState *p, bool level, const char *reason)
{
    if (p->irq_line == level) return;
    p->irq_line = level;
    send_interrupt(p, level, reason);
}

void advance_peer_to(PeerState *p, uint64_t cycle)
{
    if (cycle > p->peer_cycle) p->peer_cycle = cycle;
    if (p->timer_armed && !p->timer_pending &&
        p->peer_cycle >= p->timer_expire) {
        p->timer_armed = false;
        p->timer_pending = true;
        set_irq(p, true, "timer");
    }
    if (p->wd_armed && !p->wd_expired && p->peer_cycle >= p->wd_expire) {
        p->wd_expired = true;
        set_irq(p, true, "watchdog");
        log_event(p, "{\"event\":\"watchdog_expire\",\"cycle\":%" PRIu64
                  ",\"ns\":%" PRIu64 ",\"qemu_cycle\":%" PRIu64 "}",
                  p->peer_cycle, cycles_to_ns(p, p->peer_cycle),
                  p->last_qemu_cycle);
#ifdef HAVE_SILKIT
        silkit_node_publish("watchdog", 1, p->peer_cycle,
                            cycles_to_ns(p, p->peer_cycle));
#endif
    }
}

void send_dma_write(PeerState *p)
{
    uint8_t payload[16 + RP_WIRE_DMA_MAX];
    uint32_t len = p->dma_len;
    if (len == 0 || len > RP_WIRE_DMA_MAX) {
        p->dma_result = RP_STATUS_ERROR;
        p->dma_result_valid = true;
        return;
    }
    rp_put_u64(payload, p->dma_addr);
    rp_put_u32(payload + 8, len);
    rp_put_u32(payload + 12, 0);
    for (uint32_t i = 0; i < len; i++) {
        payload[16 + i] = static_cast<uint8_t>(p->dma_pattern + i);
    }
    uint32_t seq = p->next_peer_seq++;
    send_frame(p, RP_MSG_DMA_WRITE, seq, payload, 16 + len);
    log_event(p, "{\"event\":\"dma_write\",\"seq\":%u,\"addr\":%u,"
              "\"len\":%u,\"cycle\":%" PRIu64 "}",
              seq, p->dma_addr, len, p->peer_cycle);
}

void send_dma_read(PeerState *p)
{
    uint8_t payload[16];
    uint32_t len = p->dma_len;
    if (len == 0 || len > RP_WIRE_DMA_MAX) {
        p->dma_result = RP_STATUS_ERROR;
        p->dma_result_valid = true;
        return;
    }
    rp_put_u64(payload, p->dma_addr);
    rp_put_u32(payload + 8, len);
    rp_put_u32(payload + 12, 0);
    uint32_t seq = p->next_peer_seq++;
    send_frame(p, RP_MSG_DMA_READ, seq, payload, 16);
    log_event(p, "{\"event\":\"dma_read\",\"seq\":%u,\"addr\":%u,"
              "\"len\":%u,\"cycle\":%" PRIu64 "}",
              seq, p->dma_addr, len, p->peer_cycle);
}

uint32_t status_word(const PeerState *p)
{
    return (p->irq_line ? 1u : 0u) | (p->timer_pending ? 2u : 0u) |
           (p->wd_expired ? 4u : 0u);
}

uint32_t handle_read(PeerState *p, uint32_t addr, uint32_t size, bool *ok)
{
    *ok = true;
    if (size == 0 || size > 4) { *ok = false; return 0; }
    switch (addr) {
    case 0x00: return 0x52500001u;
    case 0x04: return p->scratch;
    case 0x08: return status_word(p);
    case 0x0c: return static_cast<uint32_t>(p->peer_cycle);
    case 0x10: return static_cast<uint32_t>(p->peer_cycle >> 32);
    case 0x14: return p->error_count;
    case 0x20: return p->timer_armed ?
                   static_cast<uint32_t>(p->timer_expire > p->peer_cycle ?
                       p->timer_expire - p->peer_cycle : 0) : 0;
    case 0x34: return p->dma_result;
    case 0x38: return static_cast<uint32_t>(p->last_qemu_cycle);
    case 0x3c: return static_cast<uint32_t>(p->last_qemu_cycle >> 32);
    default: *ok = false; return 0;
    }
}

void handle_write(PeerState *p, uint32_t addr, uint32_t value, uint32_t size,
                  bool *ok)
{
    *ok = true;
    if (size == 0 || size > 4) { *ok = false; return; }
    switch (addr) {
    case 0x04: p->scratch = value; break;
    case 0x18:
        if (value) set_irq(p, true, "raise");
        else set_irq(p, false, "lower");
        break;
    case 0x1c:
        if (value) {
            p->timer_pending = false;
            p->wd_expired = false;
            p->timer_armed = false;
            set_irq(p, false, "ack");
        }
        break;
    case 0x20:
        p->timer_expire = p->peer_cycle + value;
        p->timer_armed = value != 0;
        p->timer_pending = false;
        log_event(p, "{\"event\":\"timer_arm\",\"cycles\":%u,"
                  "\"expire\":%" PRIu64 ",\"cycle\":%" PRIu64 "}",
                  value, p->timer_expire, p->peer_cycle);
        break;
    case 0x24:
        if (p->watchdog_cycles && value) {
            p->wd_expire = p->peer_cycle + p->watchdog_cycles;
            p->wd_armed = true;
            p->wd_expired = false;
            log_event(p, "{\"event\":\"watchdog_kick\",\"expire\":%" PRIu64
                      ",\"cycle\":%" PRIu64 "}",
                      p->wd_expire, p->peer_cycle);
        }
        break;
    case 0x28: p->dma_addr = value; break;
    case 0x2c:
        p->dma_len = value > RP_WIRE_DMA_MAX ? RP_WIRE_DMA_MAX : value;
        break;
    case 0x30:
        if (value == 1) send_dma_write(p);
        else if (value == 2) send_dma_read(p);
        break;
    default: *ok = false; break;
    }
}

/* TLM-2.0 target peripheral. */
class RpPeripheral : public sc_core::sc_module {
public:
    tlm_utils::simple_target_socket<RpPeripheral> socket;
    PeerState *state;

    RpPeripheral(sc_core::sc_module_name name, PeerState *st)
        : sc_core::sc_module(name), socket("socket"), state(st)
    {
        socket.register_b_transport(this, &RpPeripheral::b_transport);
    }

    void b_transport(tlm::tlm_generic_payload &tr, sc_core::sc_time &delay)
    {
        uint64_t addr = tr.get_address();
        uint32_t size = tr.get_data_length();
        uint8_t *data = tr.get_data_ptr();
        bool ok = false;

        if (tr.is_read()) {
            uint32_t value = handle_read(state, static_cast<uint32_t>(addr),
                                         size, &ok);
            if (data && size <= 4) {
                for (uint32_t i = 0; i < size; i++) {
                    data[i] = static_cast<uint8_t>(value >> (8 * i));
                }
            }
        } else if (tr.is_write()) {
            uint32_t value = 0;
            if (data && size <= 4) {
                for (uint32_t i = 0; i < size; i++) {
                    value |= static_cast<uint32_t>(data[i]) << (8 * i);
                }
            }
            handle_write(state, static_cast<uint32_t>(addr), value, size, &ok);
        }
        state->last_ok = ok;
        tr.set_response_status(ok ? tlm::TLM_OK_RESPONSE
                                  : tlm::TLM_ADDRESS_ERROR_RESPONSE);
        delay = sc_core::sc_time(static_cast<double>(state->delay_ns),
                                 sc_core::SC_NS);
    }
};

uint64_t delay_to_cycles(const PeerState *p, const sc_core::sc_time &delay,
                         uint64_t *out_ns)
{
    double ns = delay / sc_core::sc_time(1.0, sc_core::SC_NS);
    uint64_t dns = ns > 0 ? static_cast<uint64_t>(ns + 0.5) : 0;
    *out_ns = dns;
    if (!p->hz) return 0;
    return static_cast<uint64_t>(
        ((static_cast<__uint128_t>(dns) * p->hz) + 999999999ULL) /
        1000000000ULL);
}

class RpServer : public sc_core::sc_module {
public:
    tlm_utils::simple_initiator_socket<RpServer> initiator;
    PeerState *state;
    const std::string sock_path;

    RpServer(sc_core::sc_module_name name, PeerState *st,
             const std::string &path)
        : sc_core::sc_module(name), initiator("initiator"), state(st),
          sock_path(path)
    {
        SC_THREAD(run);
    }

    void advance_sc_time_to(uint64_t qemu_ns)
    {
        sc_core::sc_time target(static_cast<double>(qemu_ns), sc_core::SC_NS);
        sc_core::sc_time now = sc_core::sc_time_stamp();
        if (target > now) {
            sc_core::wait(target - now);
        }
    }

    bool handle_frame(uint16_t type, uint32_t seq, const uint8_t *payload,
                      uint32_t len)
    {
        uint8_t resp[RP_WIRE_MAX_PAYLOAD];

        if (type == RP_MSG_DMA_WRITE_RESP) {
            if (len >= 16) {
                uint32_t status = rp_get_u32(payload);
                uint32_t dlen = rp_get_u32(payload + 4);
                state->dma_result = status;
                state->dma_result_valid = true;
                log_event(state, "{\"event\":\"dma_write_resp\",\"seq\":%u,"
                          "\"status\":%u,\"len\":%u}", seq, status, dlen);
            }
            return true;
        }
        if (type == RP_MSG_DMA_READ_RESP) {
            if (len >= 16) {
                uint32_t status = rp_get_u32(payload);
                uint32_t dlen = rp_get_u32(payload + 4);
                uint8_t first = len > 16 ? payload[16] : 0;
                state->dma_result =
                    (status == RP_STATUS_OK) ? (first | 0x100u) : status;
                state->dma_result_valid = true;
                log_event(state, "{\"event\":\"dma_read_resp\",\"seq\":%u,"
                          "\"status\":%u,\"len\":%u,\"first\":%u}",
                          seq, status, dlen, first);
            }
            return true;
        }
        if (type != RP_MSG_HELLO && !state->hello_done) {
            log_event(state, "{\"event\":\"error\",\"reason\":\"no_hello\"}");
            return false;
        }
        switch (type) {
        case RP_MSG_HELLO: {
            uint32_t version = len >= 4 ? rp_get_u32(payload) : 0;
            uint64_t qhz = len >= 16 ? rp_get_u64(payload + 8) : state->hz;
            log_event(state, "{\"event\":\"hello\",\"version\":%u,"
                      "\"qemu_hz\":%" PRIu64 ",\"peer_hz\":%" PRIu64 "}",
                      version, qhz, state->hz);
            std::memset(resp, 0, 64);
            rp_put_u32(resp, RP_WIRE_VERSION);
            rp_put_u32(resp + 4, version == RP_WIRE_VERSION ?
                        RP_STATUS_OK : RP_STATUS_ERROR);
            rp_put_u32(resp + 8, RP_FEATURE_IRQ | RP_FEATURE_DMA |
                        RP_FEATURE_SYNC);
            std::memcpy(resp + 16, "rp_peer_systemc", 16);
            state->hello_done = (version == RP_WIRE_VERSION);
            return send_frame(state, RP_MSG_HELLO_ACK, seq, resp, 64);
        }
        case RP_MSG_READ:
        case RP_MSG_WRITE: {
            uint64_t cycle = len >= 8 ? rp_get_u64(payload) : 0;
            uint64_t ns = len >= 16 ? rp_get_u64(payload + 8) : 0;
            uint64_t addr = len >= 24 ? rp_get_u64(payload + 16) : 0;
            uint64_t data = len >= 32 ? rp_get_u64(payload + 24) : 0;
            uint32_t size = type == RP_MSG_READ
                ? (len >= 28 ? rp_get_u32(payload + 24) : 4)
                : (len >= 36 ? rp_get_u32(payload + 32) : 4);
            bool is_read = type == RP_MSG_READ;
            uint8_t tdata[8] = {0};
            if (!is_read) {
                for (uint32_t i = 0; i < size && i < 8; i++) {
                    tdata[i] = static_cast<uint8_t>(data >> (8 * i));
                }
            }
            state->last_qemu_cycle = cycle;
            advance_peer_to(state, cycle);
            advance_sc_time_to(ns);

            tlm::tlm_generic_payload tr;
            tr.set_command(is_read ? tlm::TLM_READ_COMMAND
                                   : tlm::TLM_WRITE_COMMAND);
            tr.set_address(addr);
            tr.set_data_ptr(tdata);
            tr.set_data_length(size);
            tr.set_streaming_width(size);
            tr.set_response_status(tlm::TLM_INCOMPLETE_RESPONSE);
            sc_core::sc_time delay = sc_core::SC_ZERO_TIME;
            initiator->b_transport(tr, delay);

            uint64_t dly_ns = 0;
            uint64_t dly_cycles = delay_to_cycles(state, delay, &dly_ns);
            uint32_t rdval = 0;
            if (is_read) {
                for (uint32_t i = 0; i < size && i < 4; i++) {
                    rdval |= static_cast<uint32_t>(tdata[i]) << (8 * i);
                }
            }
            bool ok = state->last_ok;
            if (!ok) state->error_count++;
            log_event(state, "{\"event\":\"%s\",\"seq\":%u,"
                      "\"qemu_cycle\":%" PRIu64 ",\"qemu_ns\":%" PRIu64
                      ",\"addr\":%" PRIu64 ",\"size\":%u,\"data\":%u,"
                      "\"status\":%u,\"delay_cycles\":%" PRIu64
                      ",\"peer_cycle\":%" PRIu64 ",\"sc_ns\":%" PRIu64 "}",
                      is_read ? "read" : "write", seq, cycle, ns, addr, size,
                      is_read ? rdval : static_cast<uint32_t>(data),
                      ok ? RP_STATUS_OK : RP_STATUS_ERROR, dly_cycles,
                      state->peer_cycle,
                      static_cast<uint64_t>(sc_core::sc_time_stamp() /
                          sc_core::sc_time(1.0, sc_core::SC_NS)));
#ifdef HAVE_SILKIT
            silkit_node_publish(is_read ? "read" : "write",
                                is_read ? rdval : static_cast<uint32_t>(data),
                                cycle, ns);
#endif
            if (is_read) {
                std::memset(resp, 0, 32);
                rp_put_u64(resp, rdval);
                rp_put_u64(resp + 8, dly_cycles);
                rp_put_u64(resp + 16, dly_ns);
                rp_put_u32(resp + 24, ok ? RP_STATUS_OK : RP_STATUS_ERROR);
                if (!send_frame(state, RP_MSG_READ_RESP, seq, resp, 32)) {
                    return false;
                }
            } else {
                std::memset(resp, 0, 24);
                rp_put_u64(resp, dly_cycles);
                rp_put_u64(resp + 8, dly_ns);
                rp_put_u32(resp + 16, ok ? RP_STATUS_OK : RP_STATUS_ERROR);
                if (!send_frame(state, RP_MSG_WRITE_RESP, seq, resp, 24)) {
                    return false;
                }
            }
            if (dly_cycles) advance_peer_to(state, state->peer_cycle +
                                            dly_cycles);
            if (delay > sc_core::SC_ZERO_TIME) sc_core::wait(delay);
            return true;
        }
        case RP_MSG_SYNC: {
            uint64_t cycle = len >= 8 ? rp_get_u64(payload) : 0;
            uint64_t ns = len >= 16 ? rp_get_u64(payload + 8) : 0;
            uint64_t dly = state->sync_delay_cycles;
            uint64_t dns = dly && state->hz ? cycles_to_ns(state, dly) : 0;
            state->last_qemu_cycle = cycle;
            advance_peer_to(state, cycle);
            advance_sc_time_to(ns);
            log_event(state, "{\"event\":\"sync\",\"seq\":%u,"
                      "\"qemu_cycle\":%" PRIu64 ",\"qemu_ns\":%" PRIu64
                      ",\"peer_cycle\":%" PRIu64 ",\"delay_cycles\":%" PRIu64
                      ",\"sc_ns\":%" PRIu64 "}",
                      seq, cycle, ns, state->peer_cycle, dly,
                      static_cast<uint64_t>(sc_core::sc_time_stamp() /
                          sc_core::sc_time(1.0, sc_core::SC_NS)));
            std::memset(resp, 0, 24);
            rp_put_u64(resp, dly);
            rp_put_u64(resp + 8, dns);
            rp_put_u32(resp + 16, RP_STATUS_OK);
            if (!send_frame(state, RP_MSG_SYNC_RESP, seq, resp, 24)) {
                return false;
            }
            if (dly) {
                advance_peer_to(state, state->peer_cycle + dly);
            }
            return true;
        }
        default:
            log_event(state, "{\"event\":\"error\",\"reason\":\"bad_type\","
                      "\"type\":%u}", type);
            return false;
        }
    }

    void run()
    {
        struct sockaddr_un sun;
        int listen_fd, fd;
        std::memset(&sun, 0, sizeof(sun));
        sun.sun_family = AF_UNIX;
        if (sock_path.size() >= sizeof(sun.sun_path)) {
            std::fprintf(stderr, "sc_rp_peer: socket path too long\n");
            sc_core::sc_stop();
            return;
        }
        std::strcpy(sun.sun_path, sock_path.c_str());
        ::unlink(sock_path.c_str());
        listen_fd = ::socket(AF_UNIX, SOCK_STREAM, 0);
        if (listen_fd < 0) {
            perror("sc_rp_peer: socket");
            sc_core::sc_stop();
            return;
        }
        if (::bind(listen_fd, reinterpret_cast<struct sockaddr *>(&sun),
                   sizeof(sun)) < 0) {
            perror("sc_rp_peer: bind");
            ::close(listen_fd);
            sc_core::sc_stop();
            return;
        }
        if (::listen(listen_fd, 1) < 0) {
            perror("sc_rp_peer: listen");
            ::close(listen_fd);
            ::unlink(sock_path.c_str());
            sc_core::sc_stop();
            return;
        }
        log_event(state, "{\"event\":\"listen\",\"socket\":\"%s\","
                  "\"hz\":%" PRIu64 ",\"delay_ns\":%" PRIu64
                  ",\"sync_delay_cycles\":%" PRIu64
                  ",\"watchdog_cycles\":%" PRIu64 "}",
                  sock_path.c_str(), state->hz, state->delay_ns,
                  state->sync_delay_cycles, state->watchdog_cycles);
        fd = ::accept(listen_fd, nullptr, nullptr);
        if (fd < 0) {
            ::close(listen_fd);
            ::unlink(sock_path.c_str());
            sc_core::sc_stop();
            return;
        }
        state->fd = fd;
        log_event(state, "{\"event\":\"accept\"}");
#ifdef HAVE_SILKIT
        silkit_node_publish("hello", 0, 0, 0);
#endif
        while (!g_stop) {
            uint8_t hdr[RP_WIRE_HEADER_SIZE];
            uint8_t payload[RP_WIRE_MAX_PAYLOAD];
            if (read_full(fd, hdr, sizeof(hdr)) != 0) break;
            if (rp_get_u32(hdr) != RP_WIRE_MAGIC) break;
            uint16_t type = rp_get_u16(hdr + 4);
            uint32_t seq = rp_get_u32(hdr + 8);
            uint32_t len = rp_get_u32(hdr + 12);
            if (len > RP_WIRE_MAX_PAYLOAD) break;
            if (len && read_full(fd, payload, len) != 0) break;
            if (!handle_frame(type, seq, payload, len)) break;
        }
        log_event(state, "{\"event\":\"close\",\"peer_cycle\":%" PRIu64 "}",
                  state->peer_cycle);
        ::close(fd);
        state->fd = -1;
        ::close(listen_fd);
        ::unlink(sock_path.c_str());
        sc_core::sc_stop();
    }
};

void usage(const char *argv0)
{
    std::fprintf(stderr,
        "usage: %s --socket PATH [options]\n"
        "  --socket PATH           Unix socket path (required)\n"
        "  --log FILE              JSONL log\n"
        "  --hz N                  clock Hz (default 100000000)\n"
        "  --delay-ns N            TLM b_transport delay in ns\n"
        "  --sync-delay-cycles N   SYNC response delay\n"
        "  --watchdog-cycles N     peer watchdog timeout\n"
        "  --dma-pattern N         DMA_WRITE pattern\n",
        argv0);
}

} // namespace

int sc_main(int argc, char **argv)
{
    const char *sock_path = nullptr;
    const char *log_path = nullptr;
    PeerState state;
    std::string silkit_name, silkit_uri = "silkit://localhost:8501";
    std::string silkit_topic = "rp";

    for (int i = 1; i < argc; i++) {
        const char *a = argv[i];
        const char *v = (i + 1 < argc) ? argv[i + 1] : nullptr;
        if (!std::strcmp(a, "--socket") && v) { sock_path = v; i++; }
        else if (!std::strcmp(a, "--log") && v) { log_path = v; i++; }
        else if (!std::strcmp(a, "--hz") && v) { state.hz = std::strtoull(v, nullptr, 0); i++; }
        else if (!std::strcmp(a, "--delay-ns") && v) { state.delay_ns = std::strtoull(v, nullptr, 0); i++; }
        else if (!std::strcmp(a, "--sync-delay-cycles") && v) { state.sync_delay_cycles = std::strtoull(v, nullptr, 0); i++; }
        else if (!std::strcmp(a, "--watchdog-cycles") && v) { state.watchdog_cycles = std::strtoull(v, nullptr, 0); i++; }
        else if (!std::strcmp(a, "--dma-pattern") && v) { state.dma_pattern = static_cast<uint8_t>(std::strtoul(v, nullptr, 0)); i++; }
        else if (!std::strcmp(a, "--silkit-name") && v) { silkit_name = v; i++; }
        else if (!std::strcmp(a, "--silkit-uri") && v) { silkit_uri = v; i++; }
        else if (!std::strcmp(a, "--silkit-topic") && v) { silkit_topic = v; i++; }
        else { usage(argv[0]); return 2; }
    }
    if (!sock_path) { usage(argv[0]); return 2; }
    if (log_path) {
        state.log = std::fopen(log_path, "w");
        if (!state.log) { std::perror("sc_rp_peer: log"); return 1; }
    }
    signal(SIGINT, on_signal);
    signal(SIGTERM, on_signal);
    signal(SIGPIPE, SIG_IGN);

#ifdef HAVE_SILKIT
    if (!silkit_name.empty()) {
        if (!silkit_node_init(silkit_name, silkit_uri, silkit_topic)) {
            std::fprintf(stderr, "sc_rp_peer: SIL Kit init failed\n");
            return 1;
        }
    }
#else
    if (!silkit_name.empty()) {
        std::fprintf(stderr, "sc_rp_peer: built without SIL Kit\n");
        return 1;
    }
#endif

    RpPeripheral peripheral("peripheral", &state);
    RpServer server("server", &state, sock_path);
    server.initiator.bind(peripheral.socket);
    sc_core::sc_start();
#ifdef HAVE_SILKIT
    silkit_node_shutdown();
#endif
    if (state.log) std::fclose(state.log);
    return 0;
}
