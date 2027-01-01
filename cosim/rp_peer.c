/*
 * Copyright (c) 2026 jrvrc
 * SPDX-License-Identifier: Apache-2.0
 *
 * Standalone Remote-Port peer for tests and the Level 4 demo.
 * Implements HELLO, READ, WRITE, INTERRUPT, SYNC and optional DMA.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <inttypes.h>
#include <signal.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

#include "rp_wire.h"

typedef struct {
    int fd;
    FILE *log;
    uint64_t hz;
    uint64_t delay_cycles;
    uint64_t delay_ns;
    uint64_t sync_delay_cycles;
    uint64_t watchdog_cycles;
    uint8_t dma_pattern;

    uint64_t peer_cycle;
    uint64_t last_qemu_cycle;
    uint64_t last_ns;

    uint32_t scratch;
    uint32_t error_count;
    uint32_t dma_addr;
    uint32_t dma_len;
    uint32_t dma_result;
    bool dma_result_valid;

    bool irq_line;
    bool timer_armed;
    uint64_t timer_expire;
    bool timer_pending;
    bool wd_armed;
    bool wd_expired;
    uint64_t wd_expire;

    uint32_t next_peer_seq;
    bool hello_done;
} Peer;

static volatile sig_atomic_t g_stop;

static void on_signal(int sig)
{
    (void)sig;
    g_stop = 1;
}

static int read_full(int fd, void *buf, size_t len)
{
    uint8_t *p = buf;
    while (len > 0 && !g_stop) {
        ssize_t n = read(fd, p, len);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            return -errno;
        }
        if (n == 0) {
            return -ENOTCONN;
        }
        p += n;
        len -= (size_t)n;
    }
    return g_stop ? -EINTR : 0;
}

static int write_full(int fd, const void *buf, size_t len)
{
    const uint8_t *p = buf;
    while (len > 0) {
        ssize_t n = send(fd, p, len, MSG_NOSIGNAL);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            return -errno;
        }
        if (n == 0) {
            return -ENOTCONN;
        }
        p += n;
        len -= (size_t)n;
    }
    return 0;
}

static bool send_frame(Peer *p, uint16_t type, uint32_t seq,
                       const uint8_t *payload, uint32_t len)
{
    uint8_t hdr[RP_WIRE_HEADER_SIZE];
    rp_put_u32(hdr, RP_WIRE_MAGIC);
    rp_put_u16(hdr + 4, type);
    rp_put_u16(hdr + 6, 0);
    rp_put_u32(hdr + 8, seq);
    rp_put_u32(hdr + 12, len);
    if (write_full(p->fd, hdr, sizeof(hdr)) != 0) {
        return false;
    }
    if (len && write_full(p->fd, payload, len) != 0) {
        return false;
    }
    return true;
}

static uint64_t cycles_to_ns(const Peer *p, uint64_t cycles)
{
    if (!p->hz) {
        return 0;
    }
    return (uint64_t)(((__uint128_t)cycles * 1000000000ULL) / p->hz);
}

static void log_event(Peer *p, const char *fmt, ...)
{
    va_list ap;
    if (!p->log) {
        return;
    }
    va_start(ap, fmt);
    vfprintf(p->log, fmt, ap);
    va_end(ap);
    fputc('\n', p->log);
    fflush(p->log);
}

static void send_interrupt(Peer *p, bool level, const char *reason)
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
}

static void set_irq(Peer *p, bool level, const char *reason)
{
    if (p->irq_line == level) {
        return;
    }
    p->irq_line = level;
    send_interrupt(p, level, reason);
}

static void advance_peer_to(Peer *p, uint64_t cycle)
{
    if (cycle > p->peer_cycle) {
        p->peer_cycle = cycle;
    }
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
    }
}

static void send_dma_write(Peer *p)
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
        payload[16 + i] = (uint8_t)(p->dma_pattern + i);
    }
    uint32_t seq = p->next_peer_seq++;
    send_frame(p, RP_MSG_DMA_WRITE, seq, payload, 16 + len);
    log_event(p, "{\"event\":\"dma_write\",\"seq\":%u,\"addr\":%u,"
              "\"len\":%u,\"cycle\":%" PRIu64 "}",
              seq, p->dma_addr, len, p->peer_cycle);
}

static void send_dma_read(Peer *p)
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

static uint32_t status_word(const Peer *p)
{
    return (p->irq_line ? 1u : 0u) | (p->timer_pending ? 2u : 0u) |
           (p->wd_expired ? 4u : 0u);
}

static uint32_t handle_read(Peer *p, uint32_t addr, uint32_t size, bool *ok)
{
    *ok = true;
    if (size == 0 || size > 4) {
        *ok = false;
        return 0;
    }
    switch (addr) {
    case 0x00: return 0x52500001u;
    case 0x04: return p->scratch;
    case 0x08: return status_word(p);
    case 0x0c: return (uint32_t)p->peer_cycle;
    case 0x10: return (uint32_t)(p->peer_cycle >> 32);
    case 0x14: return p->error_count;
    case 0x20: return p->timer_armed ?
                   (uint32_t)(p->timer_expire > p->peer_cycle ?
                              p->timer_expire - p->peer_cycle : 0) : 0;
    case 0x34: return p->dma_result;
    case 0x38: return (uint32_t)p->last_qemu_cycle;
    case 0x3c: return (uint32_t)(p->last_qemu_cycle >> 32);
    default:
        *ok = false;
        return 0;
    }
}

static void handle_write(Peer *p, uint32_t addr, uint32_t value, uint32_t size,
                         bool *ok)
{
    *ok = true;
    if (size == 0 || size > 4) {
        *ok = false;
        return;
    }
    switch (addr) {
    case 0x04:
        p->scratch = value;
        break;
    case 0x18:
        if (value) {
            set_irq(p, true, "raise");
        } else {
            set_irq(p, false, "lower");
        }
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
    case 0x28:
        p->dma_addr = value;
        break;
    case 0x2c:
        p->dma_len = value > RP_WIRE_DMA_MAX ? RP_WIRE_DMA_MAX : value;
        break;
    case 0x30:
        if (value == 1) {
            send_dma_write(p);
        } else if (value == 2) {
            send_dma_read(p);
        }
        break;
    default:
        *ok = false;
        break;
    }
}

static uint64_t effective_delay_cycles(const Peer *p, uint64_t delay_ns)
{
    if (p->delay_cycles) {
        return p->delay_cycles;
    }
    if (delay_ns && p->hz) {
        __uint128_t num = (__uint128_t)delay_ns * (__uint128_t)p->hz;
        return (uint64_t)((num + 999999999ULL) / 1000000000ULL);
    }
    return 0;
}

static bool handle_request(Peer *p, uint16_t type, uint32_t seq,
                           const uint8_t *payload, uint32_t len)
{
    uint8_t resp[RP_WIRE_MAX_PAYLOAD];
    uint32_t rlen = 0;

    if (type == RP_MSG_DMA_WRITE_RESP) {
        if (len >= 16) {
            uint32_t status = rp_get_u32(payload);
            uint32_t dlen = rp_get_u32(payload + 4);
            p->dma_result = status;
            p->dma_result_valid = true;
            log_event(p, "{\"event\":\"dma_write_resp\",\"seq\":%u,"
                      "\"status\":%u,\"len\":%u}",
                      seq, status, dlen);
        }
        return true;
    }
    if (type == RP_MSG_DMA_READ_RESP) {
        if (len >= 16) {
            uint32_t status = rp_get_u32(payload);
            uint32_t dlen = rp_get_u32(payload + 4);
            uint8_t first = len > 16 ? payload[16] : 0;
            p->dma_result = (status == RP_STATUS_OK) ? ((uint32_t)first | 0x100u)
                                                     : status;
            p->dma_result_valid = true;
            log_event(p, "{\"event\":\"dma_read_resp\",\"seq\":%u,"
                      "\"status\":%u,\"len\":%u,\"first\":%u}",
                      seq, status, dlen, first);
        }
        return true;
    }
    if (type != RP_MSG_HELLO && !p->hello_done) {
        log_event(p, "{\"event\":\"error\",\"reason\":\"no_hello\"}");
        return false;
    }

    switch (type) {
    case RP_MSG_HELLO: {
        uint32_t version = len >= 4 ? rp_get_u32(payload) : 0;
        uint64_t hz = len >= 16 ? rp_get_u64(payload + 8) : p->hz;
        if (hz && p->hz == 100000000ULL) {
            /* keep configured hz unless overridden by option: peer hz is
             * authoritative for its own timebase; hello hz only logged */
        }
        log_event(p, "{\"event\":\"hello\",\"version\":%u,"
                  "\"qemu_hz\":%" PRIu64 ",\"peer_hz\":%" PRIu64 "}",
                  version, hz, p->hz);
        memset(resp, 0, 64);
        rp_put_u32(resp, RP_WIRE_VERSION);
        rp_put_u32(resp + 4, version == RP_WIRE_VERSION ? RP_STATUS_OK
                                                        : RP_STATUS_ERROR);
        rp_put_u32(resp + 8, RP_FEATURE_IRQ | RP_FEATURE_DMA | RP_FEATURE_SYNC);
        memcpy(resp + 16, "rp_peer_standalone", 18);
        rlen = 64;
        p->hello_done = (version == RP_WIRE_VERSION);
        return send_frame(p, RP_MSG_HELLO_ACK, seq, resp, rlen);
    }
    case RP_MSG_READ: {
        uint64_t cycle = len >= 8 ? rp_get_u64(payload) : 0;
        uint64_t ns = len >= 16 ? rp_get_u64(payload + 8) : 0;
        uint64_t addr = len >= 24 ? rp_get_u64(payload + 16) : 0;
        uint32_t size = len >= 28 ? rp_get_u32(payload + 24) : 4;
        bool ok = false;
        uint32_t data;
        uint64_t dly;

        p->last_qemu_cycle = cycle;
        p->last_ns = ns;
        advance_peer_to(p, cycle);
        data = handle_read(p, (uint32_t)addr, size, &ok);
        if (!ok) {
            p->error_count++;
        }
        dly = effective_delay_cycles(p, p->delay_ns);
        uint64_t dns = p->delay_ns;
        if (!dns && dly && p->hz) {
            dns = cycles_to_ns(p, dly);
        }
        log_event(p, "{\"event\":\"read\",\"seq\":%u,\"qemu_cycle\":%" PRIu64
                  ",\"qemu_ns\":%" PRIu64 ",\"addr\":%" PRIu64
                  ",\"size\":%u,\"data\":%u,\"status\":%u,"
                  "\"delay_cycles\":%" PRIu64 ",\"peer_cycle\":%" PRIu64 "}",
                  seq, cycle, ns, addr, size, data,
                  ok ? RP_STATUS_OK : RP_STATUS_ERROR, dly, p->peer_cycle);
        memset(resp, 0, 32);
        rp_put_u64(resp, data);
        rp_put_u64(resp + 8, dly);
        rp_put_u64(resp + 16, dns);
        rp_put_u32(resp + 24, ok ? RP_STATUS_OK : RP_STATUS_ERROR);
        if (dly) {
            advance_peer_to(p, p->peer_cycle + dly);
        }
        return send_frame(p, RP_MSG_READ_RESP, seq, resp, 32);
    }
    case RP_MSG_WRITE: {
        uint64_t cycle = len >= 8 ? rp_get_u64(payload) : 0;
        uint64_t ns = len >= 16 ? rp_get_u64(payload + 8) : 0;
        uint64_t addr = len >= 24 ? rp_get_u64(payload + 16) : 0;
        uint64_t value = len >= 32 ? rp_get_u64(payload + 24) : 0;
        uint32_t size = len >= 36 ? rp_get_u32(payload + 32) : 4;
        bool ok = false;
        uint64_t dly;

        p->last_qemu_cycle = cycle;
        p->last_ns = ns;
        advance_peer_to(p, cycle);
        handle_write(p, (uint32_t)addr, (uint32_t)value, size, &ok);
        if (!ok) {
            p->error_count++;
        }
        dly = effective_delay_cycles(p, p->delay_ns);
        uint64_t dns = p->delay_ns;
        if (!dns && dly && p->hz) {
            dns = cycles_to_ns(p, dly);
        }
        log_event(p, "{\"event\":\"write\",\"seq\":%u,\"qemu_cycle\":%" PRIu64
                  ",\"qemu_ns\":%" PRIu64 ",\"addr\":%" PRIu64
                  ",\"size\":%u,\"data\":%" PRIu64 ",\"status\":%u,"
                  "\"delay_cycles\":%" PRIu64 ",\"peer_cycle\":%" PRIu64 "}",
                  seq, cycle, ns, addr, size, value,
                  ok ? RP_STATUS_OK : RP_STATUS_ERROR, dly, p->peer_cycle);
        memset(resp, 0, 24);
        rp_put_u64(resp, dly);
        rp_put_u64(resp + 8, dns);
        rp_put_u32(resp + 16, ok ? RP_STATUS_OK : RP_STATUS_ERROR);
        if (dly) {
            advance_peer_to(p, p->peer_cycle + dly);
        }
        return send_frame(p, RP_MSG_WRITE_RESP, seq, resp, 24);
    }
    case RP_MSG_SYNC: {
        uint64_t cycle = len >= 8 ? rp_get_u64(payload) : 0;
        uint64_t ns = len >= 16 ? rp_get_u64(payload + 8) : 0;
        uint64_t dly = p->sync_delay_cycles;
        uint64_t dns = dly && p->hz ? cycles_to_ns(p, dly) : 0;

        p->last_qemu_cycle = cycle;
        p->last_ns = ns;
        advance_peer_to(p, cycle);
        log_event(p, "{\"event\":\"sync\",\"seq\":%u,\"qemu_cycle\":%" PRIu64
                  ",\"qemu_ns\":%" PRIu64 ",\"peer_cycle\":%" PRIu64
                  ",\"delay_cycles\":%" PRIu64 "}",
                  seq, cycle, ns, p->peer_cycle, dly);
        memset(resp, 0, 24);
        rp_put_u64(resp, dly);
        rp_put_u64(resp + 8, dns);
        rp_put_u32(resp + 16, RP_STATUS_OK);
        if (dly) {
            advance_peer_to(p, p->peer_cycle + dly);
        }
        return send_frame(p, RP_MSG_SYNC_RESP, seq, resp, 24);
    }
    default:
        log_event(p, "{\"event\":\"error\",\"reason\":\"bad_type\",\"type\":%u}",
                  type);
        return false;
    }
}

static void usage(const char *argv0)
{
    fprintf(stderr,
        "usage: %s --socket PATH [options]\n"
        "  --socket PATH           Unix socket path to listen on (required)\n"
        "  --log FILE              JSONL transaction log\n"
        "  --hz N                  clock in Hz (default 100000000)\n"
        "  --delay-cycles N        per-transaction delay in cycles\n"
        "  --delay-ns N            per-transaction b_transport delay in ns\n"
        "  --sync-delay-cycles N   SYNC response delay in cycles\n"
        "  --watchdog-cycles N     peer watchdog timeout in cycles (0=off)\n"
        "  --dma-pattern N         byte pattern added for DMA_WRITE\n",
        argv0);
}

int main(int argc, char **argv)
{
    const char *sock_path = NULL;
    const char *log_path = NULL;
    Peer peer;
    struct sockaddr_un sun;
    int listen_fd;
    int rc = 0;

    memset(&peer, 0, sizeof(peer));
    peer.hz = 100000000ULL;
    peer.next_peer_seq = 1;
    peer.dma_pattern = 0x5a;

    for (int i = 1; i < argc; i++) {
        const char *a = argv[i];
        const char *v = (i + 1 < argc) ? argv[i + 1] : NULL;
        if (!strcmp(a, "--socket") && v) { sock_path = v; i++; }
        else if (!strcmp(a, "--log") && v) { log_path = v; i++; }
        else if (!strcmp(a, "--hz") && v) { peer.hz = strtoull(v, NULL, 0); i++; }
        else if (!strcmp(a, "--delay-cycles") && v) { peer.delay_cycles = strtoull(v, NULL, 0); i++; }
        else if (!strcmp(a, "--delay-ns") && v) { peer.delay_ns = strtoull(v, NULL, 0); i++; }
        else if (!strcmp(a, "--sync-delay-cycles") && v) { peer.sync_delay_cycles = strtoull(v, NULL, 0); i++; }
        else if (!strcmp(a, "--watchdog-cycles") && v) { peer.watchdog_cycles = strtoull(v, NULL, 0); i++; }
        else if (!strcmp(a, "--dma-pattern") && v) { peer.dma_pattern = (uint8_t)strtoul(v, NULL, 0); i++; }
        else { usage(argv[0]); return 2; }
    }
    if (!sock_path) {
        usage(argv[0]);
        return 2;
    }
    if (log_path) {
        peer.log = fopen(log_path, "w");
        if (!peer.log) {
            perror("rp_peer: log");
            return 1;
        }
    }

    signal(SIGINT, on_signal);
    signal(SIGTERM, on_signal);
    signal(SIGPIPE, SIG_IGN);

    memset(&sun, 0, sizeof(sun));
    sun.sun_family = AF_UNIX;
    if (strlen(sock_path) >= sizeof(sun.sun_path)) {
        fprintf(stderr, "rp_peer: socket path too long\n");
        return 1;
    }
    strcpy(sun.sun_path, sock_path);
    unlink(sock_path);

    listen_fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (listen_fd < 0) {
        perror("rp_peer: socket");
        return 1;
    }
    if (bind(listen_fd, (struct sockaddr *)&sun, sizeof(sun)) < 0) {
        perror("rp_peer: bind");
        close(listen_fd);
        return 1;
    }
    if (listen(listen_fd, 1) < 0) {
        perror("rp_peer: listen");
        close(listen_fd);
        unlink(sock_path);
        return 1;
    }
    log_event(&peer, "{\"event\":\"listen\",\"socket\":\"%s\",\"hz\":%" PRIu64
              ",\"delay_cycles\":%" PRIu64 ",\"delay_ns\":%" PRIu64
              ",\"sync_delay_cycles\":%" PRIu64
              ",\"watchdog_cycles\":%" PRIu64 "}",
              sock_path, peer.hz, peer.delay_cycles, peer.delay_ns,
              peer.sync_delay_cycles, peer.watchdog_cycles);

    peer.fd = accept(listen_fd, NULL, NULL);
    if (peer.fd < 0) {
        if (!g_stop) {
            perror("rp_peer: accept");
            rc = 1;
        }
        goto out;
    }
    log_event(&peer, "{\"event\":\"accept\"}");

    while (!g_stop) {
        uint8_t hdr[RP_WIRE_HEADER_SIZE];
        uint8_t payload[RP_WIRE_MAX_PAYLOAD];
        uint16_t type, flags;
        uint32_t seq, len;

        if (read_full(peer.fd, hdr, sizeof(hdr)) != 0) {
            break;
        }
        if (rp_get_u32(hdr) != RP_WIRE_MAGIC) {
            log_event(&peer, "{\"event\":\"error\",\"reason\":\"bad_magic\"}");
            break;
        }
        type = rp_get_u16(hdr + 4);
        flags = rp_get_u16(hdr + 6);
        seq = rp_get_u32(hdr + 8);
        len = rp_get_u32(hdr + 12);
        (void)flags;
        if (len > RP_WIRE_MAX_PAYLOAD) {
            log_event(&peer, "{\"event\":\"error\",\"reason\":\"bad_len\"}");
            break;
        }
        if (len && read_full(peer.fd, payload, len) != 0) {
            break;
        }
        if (!handle_request(&peer, type, seq, payload, len)) {
            break;
        }
    }
    log_event(&peer, "{\"event\":\"close\",\"peer_cycle\":%" PRIu64 "}",
              peer.peer_cycle);
    close(peer.fd);

out:
    if (peer.log) {
        fclose(peer.log);
    }
    close(listen_fd);
    unlink(sock_path);
    return rc;
}
