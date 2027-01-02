// Copyright (c) 2026 jrvrc
// SPDX-License-Identifier: Apache-2.0
//
// Deterministic Verilator trace harness for the upstream Ibex example timer
// (Apache-2.0, Copyright lowRISC contributors). It reads a scripted trace of
//   <cycle> <R|W> <offset-hex> <wdata-hex>
// lines, drives the timer's synchronous request port and logs read values and
// IRQ transitions as JSON lines on stdout.
//
// Cycle convention: cycle 0 is the state immediately after reset. A WRITE at
// cycle C is sampled at clock edge C (state after the edge is cycle C). A READ
// at cycle C is issued at clock edge C+1; its registered rdata_o reflects the
// pre-edge state, i.e. state C, and is logged with cycle C. Trace generators
// keep operations at least two cycles apart so a read request edge never
// collides with a write edge.
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>

#include "Vibex_timer_wrap.h"
#include "verilated.h"

namespace {

struct Op {
    uint64_t cycle;
    char kind;
    uint32_t offset;
    uint32_t data;
};

}  // namespace

int main(int argc, char **argv)
{
    const char *trace_path = nullptr;
    uint64_t cycles = 0;

    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--trace") && i + 1 < argc) {
            trace_path = argv[++i];
        } else if (!strcmp(argv[i], "--cycles") && i + 1 < argc) {
            cycles = strtoull(argv[++i], nullptr, 0);
        } else {
            fprintf(stderr, "usage: %s --trace FILE --cycles N\n", argv[0]);
            return 2;
        }
    }
    if (!trace_path || cycles == 0) {
        fprintf(stderr, "usage: %s --trace FILE --cycles N\n", argv[0]);
        return 2;
    }

    FILE *f = fopen(trace_path, "r");
    if (!f) {
        fprintf(stderr, "cannot open trace %s\n", trace_path);
        return 2;
    }
    std::vector<Op> ops;
    char line[256];
    while (fgets(line, sizeof(line), f)) {
        char *p = line;
        while (*p == ' ' || *p == '\t') p++;
        if (*p == '#' || *p == '\n' || *p == '\0')
            continue;
        unsigned long long cyc = 0;
        char kind = 0;
        unsigned off = 0, data = 0;
        int n = sscanf(p, "%llu %c %x %x", &cyc, &kind, &off, &data);
        if (n < 3 || (kind != 'R' && kind != 'W')) {
            fprintf(stderr, "bad trace line: %s", line);
            fclose(f);
            return 2;
        }
        ops.push_back(Op{(uint64_t)cyc, kind, (uint32_t)off,
                         n >= 4 ? (uint32_t)data : 0});
    }
    fclose(f);

    Verilated::commandArgs(argc, argv);
    Vibex_timer_wrap *top = new Vibex_timer_wrap;

    top->clk_i = 0;
    top->rst_ni = 0;
    top->req_i = 0;
    top->we_i = 0;
    top->be_i = 0;
    top->addr_i = 0;
    top->wdata_i = 0;
    top->eval();
    for (int i = 0; i < 4; i++) {
        top->clk_i = 0;
        top->eval();
        top->clk_i = 1;
        top->eval();
    }
    top->clk_i = 0;
    top->rst_ni = 1;
    top->eval();

    int prev_irq = top->intr_o ? 1 : 0;
    if (prev_irq) {
        printf("{\"event\":\"irq\",\"cycle\":0,\"level\":1}\n");
    }

    size_t next_op = 0;
    for (uint64_t edge = 1; edge <= cycles; edge++) {
        // Drive default idle inputs before the edge.
        top->req_i = 0;
        top->we_i = 0;
        top->be_i = 0;
        top->addr_i = 0;
        top->wdata_i = 0;

        bool read_request = false;
        uint64_t read_cycle = 0;
        uint32_t read_offset = 0;

        for (const Op &op : ops) {
            if (op.kind == 'W' && op.cycle == edge) {
                top->req_i = 1;
                top->we_i = 1;
                top->be_i = 0xf;
                top->addr_i = op.offset;
                top->wdata_i = op.data;
            }
            if (op.kind == 'R' && op.cycle + 1 == edge) {
                if (top->req_i) {
                    fprintf(stderr, "trace collision at edge %llu\n",
                            (unsigned long long)edge);
                    return 2;
                }
                top->req_i = 1;
                top->we_i = 0;
                top->be_i = 0xf;
                top->addr_i = op.offset;
                top->wdata_i = 0;
                read_request = true;
                read_cycle = op.cycle;
                read_offset = op.offset;
            }
        }
        (void)next_op;

        top->clk_i = 0;
        top->eval();
        top->clk_i = 1;
        top->eval();

        if (read_request) {
            if (!top->rvalid_o) {
                fprintf(stderr, "read at cycle %llu did not return rvalid\n",
                        (unsigned long long)read_cycle);
                delete top;
                return 2;
            }
            printf("{\"event\":\"read\",\"cycle\":%llu,\"offset\":%u,"
                   "\"data\":%u,\"err\":%u}\n",
                   (unsigned long long)read_cycle, read_offset,
                   (unsigned)top->rdata_o, (unsigned)(top->err_o & 1));
        }

        int irq = top->intr_o ? 1 : 0;
        if (irq != prev_irq) {
            printf("{\"event\":\"irq\",\"cycle\":%llu,\"level\":%d}\n",
                   (unsigned long long)edge, irq);
            prev_irq = irq;
        }
    }
    printf("{\"event\":\"done\",\"cycle\":%llu,\"irq\":%d}\n",
           (unsigned long long)cycles, prev_irq);

    delete top;
    return 0;
}
