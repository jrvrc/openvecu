// Copyright (c) 2026 jrvrc
// SPDX-License-Identifier: Apache-2.0
// Verilator harness for Hazard3 (via hazard3_wrap): 1 MiB RAM at
// 0x80000000, per-region wait states on the AHB5 instruction and load/store
// ports, marker store logging, exit on a store to the sifive_test address.
// Output format matches the QEMU cyclemodel plugin ("MARK <id> <cycle>").
//
// AHB5 transfer timing: an address phase with HTRANS=NSEQ is accepted when
// HREADY is high. The data phase completes 1 + wait-states cycles later.
// With zero wait states a port sustains one transfer per cycle (the next
// address phase overlaps the previous data phase). During wait states HREADY
// is held low and the master holds its address phase.
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <vector>

#include "Vhazard3_wrap.h"
#include "verilated.h"

namespace {

constexpr uint32_t RAM_BASE = 0x80000000u;
constexpr uint32_t RAM_SIZE = 0x100000u;
constexpr uint32_t EXIT_ADDR = 0x00100000u;

struct Region {
    uint32_t base, size, fetch_ws, data_ws;
};

std::vector<Region> regions;
std::vector<uint8_t> ram(RAM_SIZE, 0);

const Region *find_region(uint32_t a)
{
    for (const auto &r : regions)
        if (a >= r.base && a - r.base < r.size)
            return &r;
    return nullptr;
}

uint32_t read_word(uint32_t addr)
{
    uint32_t v = 0;
    if (addr >= RAM_BASE && addr - RAM_BASE + 3 < RAM_SIZE) {
        memcpy(&v, &ram[(addr - RAM_BASE) & ~3u], 4);
    }
    return v;
}

void write_word(uint32_t addr, uint32_t wdata, uint32_t hsize)
{
    if (addr < RAM_BASE || addr - RAM_BASE >= RAM_SIZE)
        return;
    uint32_t n = 1u << hsize;
    if (n > 4)
        n = 4;
    // Hazard3 replicates store data across byte lanes; write the low bytes.
    uint32_t base = (addr - RAM_BASE) & ~3u;
    for (uint32_t b = 0; b < n; b++)
        ram[base + b] = (wdata >> (8 * b)) & 0xff;
}

struct Port {
    bool data_active = false;
    uint32_t wait_left = 0;
    uint32_t addr = 0;
    uint32_t hsize = 0;
    bool write = false;
    uint32_t wdata = 0;
};

}  // namespace

int main(int argc, char **argv)
{
    const char *bin = nullptr;
    uint32_t marker = 0xffffffffu;
    uint64_t max_cycles = 200000000ull;

    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--marker") && i + 1 < argc) {
            marker = strtoul(argv[++i], nullptr, 0);
        } else if (!strcmp(argv[i], "--max-cycles") && i + 1 < argc) {
            max_cycles = strtoull(argv[++i], nullptr, 0);
        } else if (!strcmp(argv[i], "--wait") && i + 1 < argc) {
            Region r{};
            if (sscanf(argv[++i], "%i:%i:%u:%u", (int *)&r.base, (int *)&r.size,
                       &r.fetch_ws, &r.data_ws) != 4) {
                fprintf(stderr, "bad --wait\n");
                return 2;
            }
            regions.push_back(r);
        } else if (argv[i][0] != '-') {
            bin = argv[i];
        }
    }
    if (!bin) {
        fprintf(stderr, "usage: %s [--marker A] [--wait base:size:fetch:data]... fw.bin\n", argv[0]);
        return 2;
    }
    FILE *f = fopen(bin, "rb");
    if (!f || fread(ram.data(), 1, RAM_SIZE, f) == 0) {
        fprintf(stderr, "cannot read %s\n", bin);
        return 2;
    }
    fclose(f);

    Verilated::commandArgs(argc, argv);
    Vhazard3_wrap *top = new Vhazard3_wrap;

    top->rst_n = 0;
    top->i_hready = 1;
    top->i_hresp = 0;
    top->i_hrdata = 0;
    top->d_hready = 1;
    top->d_hresp = 0;
    top->d_hexokay = 1;
    top->d_hrdata = 0;
    for (int i = 0; i < 20; i++) {
        top->clk = 0; top->eval();
        top->clk = 1; top->eval();
    }
    top->rst_n = 1;

    Port ip, dp;
    uint64_t cycle = 0;
    bool done = false;

    auto port_hready = [](const Port &p) -> bool {
        return !p.data_active || p.wait_left == 0;
    };
    while (!done && cycle < max_cycles) {
        top->clk = 0;

        // Combinational response for the current data phase.
        bool ir = port_hready(ip);
        bool dr = port_hready(dp);
        top->i_hready = ir;
        top->i_hresp = 0;
        top->i_hrdata = (ir && ip.data_active && !ip.write && ip.wait_left == 0)
            ? read_word(ip.addr) : 0;
        top->d_hready = dr;
        top->d_hresp = 0;
        top->d_hexokay = 1;
        top->d_hrdata = (dr && dp.data_active && !dp.write && dp.wait_left == 0)
            ? read_word(dp.addr) : 0;
        top->eval();

        bool i_accept = ir && (top->i_htrans & 2);
        bool d_accept = dr && (top->d_htrans & 2);

        // Data phases that complete in this cycle.
        if (dr && dp.data_active && dp.wait_left == 0) {
            if (dp.write) {
                uint32_t a = dp.addr;
                uint32_t wdata = top->d_hwdata;
                if (a == marker) {
                    printf("MARK %u %llu\n", wdata,
                           (unsigned long long)cycle);
                    fflush(stdout);
                }
                if (a == EXIT_ADDR) {
                    done = true;
                } else {
                    write_word(a, wdata, dp.hsize);
                }
            }
            dp.data_active = false;
        }
        if (ir && ip.data_active && ip.wait_left == 0) {
            ip.data_active = false;
        }

        // Advance pending data-phase wait counters after the edge? Decrement
        // before accepting new transfers; an existing data phase that was
        // not ready loses one wait cycle at this edge.
        if (ip.data_active && ip.wait_left > 0)
            ip.wait_left--;
        if (dp.data_active && dp.wait_left > 0)
            dp.wait_left--;

        // New address phases accepted at this edge (they can overlap the
        // completion of the previous data phase).
        if (i_accept) {
            const Region *r = find_region(top->i_haddr);
            ip.data_active = true;
            ip.addr = top->i_haddr;
            ip.hsize = top->i_hsize;
            ip.write = top->i_hwrite;
            ip.wait_left = r ? r->fetch_ws : 0;
        }
        if (d_accept) {
            const Region *r = find_region(top->d_haddr);
            dp.data_active = true;
            dp.addr = top->d_haddr;
            dp.hsize = top->d_hsize;
            dp.write = top->d_hwrite;
            dp.wait_left = r ? r->data_ws : 0;
        }

        top->clk = 1;
        top->eval();
        cycle++;
    }

    printf("CYCLES total=%llu\n", (unsigned long long)cycle);
    delete top;
    return done ? 0 : 5;
}
