/*
 * Generic cycle-cost model plugin for QEMU (system mode).
 *
 * The plugin contains no core-specific constants. Instruction costs come from
 * a timing file (see the models directory and scripts/tmc.py, which compiles the
 * TOML description into the flat .tm format read here).
 *
 * Arguments:
 *   model=<file.tm>          compiled timing description (required)
 *   hz=<N[k|m|g]>            core clock, overrides the model (default 100m)
 *   wait=<base>:<size>:<fetch_ws>:<data_ws>   wait states per memory transfer
 *                            in an address range (repeatable, overrides model)
 *   marker=<addr>            a 32-bit store to <addr> logs "MARK <val> <cycles>";
 *                            value 0xFFFFFFFF additionally stops virtual-time updates
 *                            (optional; clean exit no longer requires it)
 *   window=<start>:<stop>    address window (hex) with separate cycle/insn stats
 *                            (repeatable; first matching window is used)
 *   quantum=<cycles>         cycles between virtual-clock updates (default 1000)
 *   timectl=on|off           drive QEMU virtual time (default on)
 *   rp=on|off                exact timestamp/SYNC coupling to hw/misc/rp_proxy.c
 *                            (requires the QEMU rp_proxy patch and timectl=off)
 *   bound=min|mid|max        value used for range parameters (default min)
 *   report=on                at exit print executed instructions per rule and
 *                            the mnemonics that used the default cost
 *   trace=on                 print the classification of every translated
 *                            instruction to stderr (debugging)
 *   out=<file.json>          write a schema-versioned JSON report at exit
 *
 * SIL Kit (only when built with SIL Kit, see scripts/build_plugin.sh):
 *   silkit=<name>            join a SIL Kit registry as participant <name>
 *   silkit-uri=<uri>         registry URI (default silkit://localhost:8501)
 *   silkit-topic=<prefix>    topic prefix (default cyclemodel; <prefix>/tx and
 *                            <prefix>/rx are used)
 *   silkit-log=<file>        also write every published transaction as JSONL
 *   io=<base>:<size>         address range forwarded as bus transactions
 *                            (repeatable; without it, real MMIO accesses are
 *                            forwarded)
 *
 * Timing file format (one directive per line, '#' starts a comment):
 *   hz <n>
 *   default <cycles>
 *   param <name> <min> <max>   range parameter (the documentation gives a range,
 *                              not a formula), usable in expressions by name;
 *                              the bound= option selects min, mid or max
 *   wait <base> <size> <fetch_ws> <data_ws> [<width_bits> <prefetch>]
 *   fetch <width_bits> <buffer_bytes> <overlap_exec> <branch_flushes>
 *         <base_latency> <bus_width_bits> [<branch_overlaps_data>]
 *                            two-cursor fetch/exec model; when absent the legacy
 *                            flat fetch wait state path is used
 *   param_meta <name> <kind> <doc_lo> <doc_hi> <cal_lo> <cal_hi>
 *              <assumed> <has_doc> <has_cal>   provenance metadata for a param
 *   rule <name>
 *     mv <mask> <value>      instruction word match, repeatable (first rule wins)
 *     mn <regex>             mnemonic match (first token of the disassembly)
 *     tx <regex>             match on the whole disassembly text; together with
 *                            mn both must match
 *     cycles <expr>          constant or expression over the operand value n
 *                            (+ - * / % << >> & | ^ == != < > <= >=, parentheses;
 *                            comparisons give 0 or 1)
 *     n imm|reg <lsb> <width>   operand n = encoding field (immediate / register index)
 *     n last                 operand n = last disassembly operand (number or register)
 *     n reglist              operand n = number of registers in the "{...}" list
 *     branch <expr>          conditional branch, add <expr> cycles if taken
 *     mem                    load/store: add data wait states, watch the marker
 *     redirect               instruction redirects control flow (jump/branch)
 *   end
 *   pair <name>              pipelining of neighbouring instructions
 *     prev <rule>...         rules of the first instruction (or "*")
 *     next <rule>...         rules of the following instruction (or "*")
 *     discount <cycles>      cycles removed from the following instruction
 *     penalty <cycles>       cycles added to the following instruction
 *     independent            only if the following instruction does not use the
 *                            first instruction's destination as an address
 *     dependent              only if the following instruction uses the first
 *                            instruction's destination as a source operand
 *     on_prev                apply discount/penalty to the first instruction
 *                            (same TB; cross-TB falls back to the next one)
 *   end
 *
 * Copyright (c) 2026 jrvrc
 *
 * The scaled-number option parsing and the pattern of driving QEMU's virtual
 * time with qemu_plugin_update_ns() follow contrib/plugins/ips.c of QEMU,
 * Copyright (c) 2023 Linaro Ltd, GPL-2.0-or-later.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */

#define _GNU_SOURCE
#include <ctype.h>
#include <dlfcn.h>
#include <elf.h>
#include <link.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <glib.h>
#include <qemu-plugin.h>

#include "silkit_bridge.h"
#include "rp_proxy_hooks.h"

QEMU_PLUGIN_EXPORT int qemu_plugin_version = QEMU_PLUGIN_VERSION;

/* ---- cost expressions: integers, n, + - * / % << >> & | ^ ( ) ---- */

typedef struct Node {
    char op;            /* 'c' constant, 'n' operand, 'p' range parameter, else binary operator (see prec_of) */
    int64_t val;        /* constant value, or parameter index for 'p' */
    struct Node *l, *r;
} Node;

typedef struct {
    const char *p;
    bool err;
} Parser;

typedef enum { BOUND_MIN, BOUND_MID, BOUND_MAX } Bound;

/* Range parameters: the documentation gives a range, not a formula. */
typedef struct {
    char *name;
    int64_t lo, hi;
    bool is_conflict;
    bool assumed;
    bool has_doc, has_cal;
    int64_t doc_lo, doc_hi, cal_lo, cal_hi;
    struct qemu_plugin_scoreboard *spread_sb;
    qemu_plugin_u64 spread;
} Param;

static GArray *params;
static Bound bound = BOUND_MIN;

static int find_param(const char *name, size_t len)
{
    for (guint i = 0; i < params->len; i++) {
        const Param *p = &g_array_index(params, Param, i);
        if (strlen(p->name) == len && !strncmp(p->name, name, len)) {
            return (int)i;
        }
    }
    return -1;
}

static int64_t param_value_bnd(int idx, Bound b)
{
    const Param *p = &g_array_index(params, Param, idx);

    switch (b) {
    case BOUND_MAX: return p->hi;
    case BOUND_MID: return (p->lo + p->hi) / 2;
    default: return p->lo;
    }
}

static Node *parse_expr(Parser *ps, int min_prec);

static Node *mk(char op, int64_t v, Node *l, Node *r)
{
    Node *n = g_new0(Node, 1);
    n->op = op;
    n->val = v;
    n->l = l;
    n->r = r;
    return n;
}

static void skip_ws(Parser *ps)
{
    while (isspace((unsigned char)*ps->p)) {
        ps->p++;
    }
}

static Node *parse_atom(Parser *ps)
{
    skip_ws(ps);
    if (*ps->p == '(') {
        ps->p++;
        Node *e = parse_expr(ps, 0);
        skip_ws(ps);
        if (*ps->p != ')') {
            ps->err = true;
        } else {
            ps->p++;
        }
        return e;
    }
    if (isalpha((unsigned char)*ps->p) || *ps->p == '_') {
        const char *s = ps->p;
        size_t len = 0;
        int idx;

        while (isalnum((unsigned char)s[len]) || s[len] == '_') {
            len++;
        }
        ps->p += len;
        if (len == 1 && s[0] == 'n') {
            return mk('n', 0, NULL, NULL);
        }
        idx = find_param(s, len);
        if (idx < 0) {
            ps->err = true;
            return mk('c', 0, NULL, NULL);
        }
        return mk('p', idx, NULL, NULL);
    }
    if (isdigit((unsigned char)*ps->p)) {
        char *end;
        int64_t v = strtoll(ps->p, &end, 0);
        ps->p = end;
        return mk('c', v, NULL, NULL);
    }
    ps->err = true;
    return mk('c', 0, NULL, NULL);
}

static int prec_of(const char *p, char *op, int *len)
{
    /* op codes: 'L' = <<, 'R' = >>, '=' = ==, '!' = !=, 'l' = <=, 'g' = >= */
    *len = 1;
    switch (*p) {
    case '|': *op = '|'; return 1;
    case '^': *op = '^'; return 2;
    case '&': *op = '&'; return 3;
    case '=':
        if (p[1] == '=') {
            *op = '=';
            *len = 2;
            return 4;
        }
        return -1;
    case '!':
        if (p[1] == '=') {
            *op = '!';
            *len = 2;
            return 4;
        }
        return -1;
    case '<':
        if (p[1] == '<') {
            *op = 'L';
            *len = 2;
            return 6;
        }
        if (p[1] == '=') {
            *op = 'l';
            *len = 2;
            return 5;
        }
        *op = '<';
        return 5;
    case '>':
        if (p[1] == '>') {
            *op = 'R';
            *len = 2;
            return 6;
        }
        if (p[1] == '=') {
            *op = 'g';
            *len = 2;
            return 5;
        }
        *op = '>';
        return 5;
    case '+': *op = '+'; return 7;
    case '-': *op = '-'; return 7;
    case '*': *op = '*'; return 8;
    case '/': *op = '/'; return 8;
    case '%': *op = '%'; return 8;
    default: return -1;
    }
}

static Node *parse_expr(Parser *ps, int min_prec)
{
    Node *lhs = parse_atom(ps);

    for (;;) {
        char op;
        int len, prec;

        skip_ws(ps);
        prec = prec_of(ps->p, &op, &len);
        if (prec < 0 || prec < min_prec) {
            return lhs;
        }
        ps->p += len;
        lhs = mk(op, 0, lhs, parse_expr(ps, prec + 1));
    }
}

static int64_t eval_op(char op, int64_t a, int64_t b)
{
    switch (op) {
    case '+': return a + b;
    case '-': return a - b;
    case '*': return a * b;
    case '/': return b ? a / b : 0;
    case '%': return b ? a % b : 0;
    case '<': return a < b;
    case '>': return a > b;
    case 'l': return a <= b;
    case 'g': return a >= b;
    case '=': return a == b;
    case '!': return a != b;
    case 'L': return a << (b & 63);
    case 'R': return a >> (b & 63);
    case '&': return a & b;
    case '|': return a | b;
    case '^': return a ^ b;
    }
    return 0;
}

static int64_t eval_bound(const Node *n, int64_t v, Bound b)
{
    if (n->op == 'c') {
        return n->val;
    }
    if (n->op == 'n') {
        return v;
    }
    if (n->op == 'p') {
        return param_value_bnd((int)n->val, b);
    }
    return eval_op(n->op, eval_bound(n->l, v, b), eval_bound(n->r, v, b));
}

/* Evaluate with all parameters at max whose bit is set in mask, else min. */
static int64_t eval_mask(const Node *n, int64_t v, uint64_t mask)
{
    if (n->op == 'c') {
        return n->val;
    }
    if (n->op == 'n') {
        return v;
    }
    if (n->op == 'p') {
        int idx = (int)n->val;
        const Param *p = &g_array_index(params, Param, idx);
        return (idx < 64 && (mask & (1ULL << idx))) ? p->hi : p->lo;
    }
    return eval_op(n->op, eval_mask(n->l, v, mask), eval_mask(n->r, v, mask));
}

/* ---- model ---- */

typedef enum { N_NONE, N_IMM, N_REG, N_LAST, N_REGLIST } NKind;

typedef struct {
    uint32_t mask, value;
} MV;

typedef struct {
    uint64_t hits;
    uint64_t cycles_driven;
    uint64_t cycles_min;
    uint64_t cycles_max;
    uint64_t spread;
} RuleStats;

typedef struct {
    char *name;
    GArray *mv;
    GRegex *mn;
    GRegex *tx;
    Node *cycles;
    NKind nk;
    int lsb, width;
    bool branch, mem, redirect;
    Node *taken_expr;
    GArray *cycle_params;   /* int parameter indices used by cycles */
    GArray *taken_params;   /* int parameter indices used by branch extra */
    bool in_pair_next;
    bool in_pair_prev;
    struct qemu_plugin_scoreboard *stats_sb;
    qemu_plugin_u64 hits;
    qemu_plugin_u64 cycles_driven;
    qemu_plugin_u64 cycles_min;
    qemu_plugin_u64 cycles_max;
    qemu_plugin_u64 spread;
} Rule;

/*
 * Pairing: an instruction of class `next` that directly follows one of class
 * `prev` costs `discount` cycles less (or `penalty` more), optionally only if
 * it does / does not use the previous instruction's destination.  A "*" entry
 * matches every rule, including the default cost.  Pairing works both inside a
 * TB and across a TB boundary (the latter is carried in per-vCPU scoreboard
 * state at runtime).
 */
typedef struct {
    char *name;
    GPtrArray *prev_names, *next_names;   /* rule names, resolved after loading */
    GPtrArray *prev, *next;               /* Rule * */
    uint64_t discount;
    uint64_t penalty;
    bool independent;
    bool dependent;
    bool on_prev;
    bool any_prev;
    bool any_next;
} Pair;

typedef struct {
    uint64_t base, size;
    uint32_t fetch_ws, data_ws;
    uint32_t width_bits;
    bool prefetch;
} WaitRegion;

typedef struct {
    bool enabled;
    uint32_t width_bits;
    uint32_t buffer_bytes;
    bool overlap_exec;
    bool branch_flushes;
    bool branch_overlaps_data;
    uint32_t base_latency;
    uint32_t bus_width_bits;
} FetchConfig;

typedef struct {
    uint64_t addr;
    int64_t issue;
    int64_t complete;
} FetchEntry;

#define FETCH_QMAX 32

/* Per-vCPU two-cursor fetch/exec state.  The simple mode tracks the fetch
 * cursor analytically for a one-word prefetch buffer; the buffered mode keeps
 * the prefetch queue (up to buffer_bytes / width) and advances the bus and
 * execution cursors in cycle units. */
typedef struct {
    uint64_t exec_cycle;
    uint64_t fetch_cycle;
    int64_t bus_free;
    uint64_t next_addr;
    uint64_t last_pc, last_sz;
    uint64_t last_word_addr;
    int64_t last_word_ready;
    int qn;
    FetchEntry q[FETCH_QMAX];
    bool have_last;
    bool redirect_pending;
    bool have_word;
    uint8_t data_overlap_credit;   /* one hidden data wait before a redirect */
    const Rule *data_overlap_rule; /* mem instruction that granted the credit */
    int data_overlap_window;
} FetchState;

typedef struct {
    uint64_t cycles;
    uint64_t cycles_min;
    uint64_t cycles_max;
    uint64_t spread;
    uint64_t insns;
} WindowState;

typedef struct {
    uint64_t start, stop;
    struct qemu_plugin_scoreboard *sb;
    qemu_plugin_u64 cycles;
    qemu_plugin_u64 cycles_min;
    qemu_plugin_u64 cycles_max;
    qemu_plugin_u64 spread;
    qemu_plugin_u64 insns;
} Window;

typedef struct BranchData BranchData;
typedef struct CrossEnterData CrossEnterData;

typedef struct {
    uint64_t cycles;
    uint64_t cycles_min;
    uint64_t cycles_max;
    uint64_t spread;
    uint64_t insns;
    uint64_t sync_cycles;
    uint64_t pending_branch_ptr;
    uint64_t carry_rule_ptr;
    uint64_t carry_dest_ptr;
    uint64_t carry_end_pc;
    FetchState fetch;
    GByteArray *regbuf;
} vCPUState;

typedef struct {
    const Rule *rule;
    struct qemu_plugin_register *reg;
    int window;
    uint64_t pc, sz;
} DynData;

typedef struct {
    const Rule *rule;
    uint64_t pc, sz;
    int window;
    uint64_t base_driven, base_min, base_max;
} FetchData;

struct BranchData {
    const Rule *rule;
    uint64_t pc;
    uint64_t fallthrough;
    uint64_t taken_driven;
    uint64_t taken_min;
    uint64_t taken_max;
    int window;
    uint64_t *taken_contrib;   /* per-parameter spread contribution, or NULL */
};

typedef struct {
    const Rule *rule;
    int window;
    bool mem_rule;
    bool overlap_next;
} MemData;

struct CrossEnterData {
    const Rule *rule;
    uint64_t pc;
    uint64_t base_driven;
    uint64_t base_min;
    uint64_t base_max;
    uint64_t fetch_ws;
    int window;
    const char *text;
};

typedef struct {
    struct qemu_plugin_insn *insn;
    const Rule *rule;
    char *text;
    uint64_t pc;
    size_t sz;
    int64_t nval;
    bool have_n;
    struct qemu_plugin_register *dreg;
    bool dynamic;
    bool branch;
    bool mem_cb;
    bool fetch_static;
    enum qemu_plugin_mem_rw mem_rw;
    uint64_t base_driven, base_min, base_max; /* before pair/fetch */
    uint64_t fixed_driven, fixed_min, fixed_max; /* base after pair + fetch */
    uint64_t fetch_ws;
    uint64_t taken_driven, taken_min, taken_max;
    int window;
    const Pair *pair;
    bool overlap_next;
} InsnPlan;

typedef int (*shutdown_get_fn)(void);

static GPtrArray *rules;
static GPtrArray *pairs;
static GArray *regions;
static FetchConfig fetch_cfg;
static GArray *windows;
static uint64_t default_cycles = 1;
static uint64_t hz = 100000000ULL;
static bool hz_from_cli;
static uint64_t marker_addr = UINT64_MAX;
static uint64_t quantum = 1000;
static bool timectl = true;
static bool report;
static bool trace;
static bool track_rules;
static char *out_path;
static char *model_path;
static char *model_core;
static GHashTable *unmatched;     /* text of instructions that used the default cost */
static bool has_branch_rules;
static bool any_data_wait;
static bool pairs_need_text;
static bool pairs_any_next;
static bool time_frozen;
static bool end_frozen;
static shutdown_get_fn shutdown_requested_fn;
static const void *time_handle;
static GMutex time_lock;
static int64_t last_update_ns;
static GMutex regs_lock;
static bool rp_mode;
static uint64_t rp_delay_total;
static uint64_t rp_sync_count;
static void (*rp_sync_fn)(void);

static char *silkit_name;
static char *silkit_uri;
static char *silkit_prefix;
static char *silkit_log;
#ifdef HAVE_SILKIT
static SilKitBridge *silkit_bridge;
static GArray *io_regions;
static uint64_t io_seq;
#endif

static struct qemu_plugin_scoreboard *vcpus;
static qemu_plugin_u64 cycles_u64, cycles_min_u64, cycles_max_u64, insns_u64;
static qemu_plugin_u64 spread_u64, sync_u64;
static qemu_plugin_u64 carry_rule_u64, carry_dest_u64, carry_end_pc_u64;
static qemu_plugin_u64 pending_branch_u64;
static bool has_range_params;
static bool track_min, track_max, track_spread;

static struct qemu_plugin_scoreboard *default_stats_sb;
static qemu_plugin_u64 default_hits;
static qemu_plugin_u64 default_cycles_driven;
static qemu_plugin_u64 default_cycles_min;
static qemu_plugin_u64 default_cycles_max;
static qemu_plugin_u64 default_spread;

static GPtrArray *regs_by_index;
static GHashTable *regs_by_name;

typedef struct {
    uint32_t id;
    uint64_t cycle;
} MarkerRec;
static GPtrArray *markers;

static uint64_t cur_cycles(void)
{
    return qemu_plugin_u64_sum(cycles_u64);
}

static uint64_t rp_get_cycles(void)
{
    return cur_cycles();
}

static uint64_t rp_get_hz(void)
{
    return hz;
}

static void rp_advance_cycles(uint64_t delta)
{
    vCPUState *st;

    if (!delta || !vcpus || qemu_plugin_num_vcpus() == 0) {
        return;
    }
    /* Single-vCPU hook context: rp_proxy calls this synchronously on the
     * guest vCPU thread during the MMIO access or SYNC callback. */
    st = qemu_plugin_scoreboard_find(vcpus, 0);
    st->cycles += delta;
    if (track_min) {
        st->cycles_min += delta;
    }
    if (track_max) {
        st->cycles_max += delta;
    }
    if (timectl || rp_mode) {
        st->sync_cycles += delta;
    }
    if (fetch_cfg.enabled) {
        st->fetch.exec_cycle += delta;
        st->fetch.fetch_cycle += delta;
    }
    rp_delay_total += delta;
}

static vCPUState *vcpu0_state;

static inline vCPUState *vcpu_state(unsigned int vcpu_index)
{
    if (vcpu_index == 0 && vcpu0_state) {
        return vcpu0_state;
    }
    return qemu_plugin_scoreboard_find(vcpus, vcpu_index);
}

static const WaitRegion *find_region(uint64_t addr)
{
    for (guint i = 0; i < regions->len; i++) {
        const WaitRegion *r = &g_array_index(regions, WaitRegion, i);
        if (addr >= r->base && addr - r->base < r->size) {
            return r;
        }
    }
    return NULL;
}

static int find_window(uint64_t pc)
{
    for (guint i = 0; i < windows->len; i++) {
        const Window *w = &g_array_index(windows, Window, i);
        if (pc >= w->start && pc < w->stop) {
            return (int)i;
        }
    }
    return -1;
}

/*
 * QEMU 11.1.4 does not export a plugin callback for VM shutdown, and
 * qemu_shutdown_requested_get() is not in the dynamic symbol table.  Resolve
 * it from the running executable's in-memory base plus the on-disk .symtab
 * (falling back gracefully on stripped binaries).  The marker=0xffffffff
 * path and the vCPU idle/exit callbacks remain as fallbacks.
 */
static int main_base_cb(struct dl_phdr_info *info, size_t size, void *data)
{
    (void)size;
    if (!info->dlpi_name || !*info->dlpi_name) {
        *(uintptr_t *)data = (uintptr_t)info->dlpi_addr;
        return 1;
    }
    return 0;
}

static void *resolve_main_symbol(const char *want)
{
    g_autoptr(GMappedFile) mf = NULL;
    const char *buf;
    gsize len;
    uintptr_t base = 0;
    const Elf64_Ehdr *eh;
    const Elf64_Shdr *sh;
    int nsh;

    void *sym = dlsym(RTLD_DEFAULT, want);
    if (sym) {
        return sym;
    }
    mf = g_mapped_file_new("/proc/self/exe", FALSE, NULL);
    if (!mf) {
        return NULL;
    }
    buf = g_mapped_file_get_contents(mf);
    len = g_mapped_file_get_length(mf);
    if (len < sizeof(Elf64_Ehdr)) {
        return NULL;
    }
    eh = (const Elf64_Ehdr *)buf;
    if (memcmp(eh->e_ident, ELFMAG, SELFMAG) != 0 ||
        eh->e_ident[EI_CLASS] != ELFCLASS64 ||
        eh->e_shoff == 0 || eh->e_shnum == 0 ||
        eh->e_shoff + (gsize)eh->e_shnum * eh->e_shentsize > len) {
        return NULL;
    }
    dl_iterate_phdr(main_base_cb, &base);
    sh = (const Elf64_Shdr *)(buf + eh->e_shoff);
    nsh = eh->e_shnum;
    for (int i = 0; i < nsh; i++) {
        const Elf64_Shdr *symsh, *strsh;
        const Elf64_Sym *syms;
        const char *strs;
        gsize nsyms;

        if (sh[i].sh_type != SHT_SYMTAB || sh[i].sh_link >= (unsigned)nsh) {
            continue;
        }
        symsh = &sh[i];
        strsh = &sh[symsh->sh_link];
        if (symsh->sh_offset + symsh->sh_size > len ||
            strsh->sh_offset + strsh->sh_size > len) {
            continue;
        }
        syms = (const Elf64_Sym *)(buf + symsh->sh_offset);
        strs = buf + strsh->sh_offset;
        nsyms = symsh->sh_size / symsh->sh_entsize;
        for (gsize k = 0; k < nsyms; k++) {
            if (syms[k].st_name < strsh->sh_size &&
                !strcmp(strs + syms[k].st_name, want)) {
                uintptr_t addr = base + syms[k].st_value;
                void *fn = NULL;
                memcpy(&fn, &addr, sizeof(fn));
                return fn;
            }
        }
    }
    return NULL;
}

static shutdown_get_fn resolve_shutdown_fn(void)
{
    void *sym = resolve_main_symbol("qemu_shutdown_requested_get");
    shutdown_get_fn fn = NULL;

    if (sym) {
        memcpy(&fn, &sym, sizeof(fn));
    }
    return fn;
}

static bool vm_shutting_down(void)
{
    return shutdown_requested_fn && shutdown_requested_fn() != 0;
}

static void push_time(void)
{
    if (!timectl || time_frozen || end_frozen) {
        return;
    }
    uint64_t c = cur_cycles();
    int64_t ns = (int64_t)((double)c * 1e9 / (double)hz);

    g_mutex_lock(&time_lock);
    if (!time_frozen && !end_frozen) {
        if (vm_shutting_down()) {
            /* Avoid queuing/blocking virtual-time updates while QEMU tears
             * the VM down: unmodified ELFs no longer need a 0xFFFFFFFF marker. */
            time_frozen = true;
        } else if (ns > last_update_ns) {
            last_update_ns = ns;
            qemu_plugin_update_ns(time_handle, ns);
        }
    }
    g_mutex_unlock(&time_lock);
}

static void add_cost_runtime(unsigned int vcpu_index, uint64_t driven,
                             uint64_t mn, uint64_t mx, int window,
                             const Rule *rule)
{
    vCPUState *st = vcpu_state(vcpu_index);

    st->cycles += driven;
    if (track_min) {
        st->cycles_min += mn;
    }
    if (track_max) {
        st->cycles_max += mx;
    }
    if (track_spread && mx != mn) {
        st->spread += mx - mn;
    }
    if (timectl || rp_mode) {
        st->sync_cycles += driven;
    }
    if (window >= 0) {
        Window *w = &g_array_index(windows, Window, window);
        WindowState *ws = qemu_plugin_scoreboard_find(w->sb, vcpu_index);
        ws->cycles += driven;
        if (track_min) {
            ws->cycles_min += mn;
        }
        if (track_max) {
            ws->cycles_max += mx;
        }
        if (track_spread && mx != mn) {
            ws->spread += mx - mn;
        }
    }
    if (track_rules && rule) {
        RuleStats *rs = qemu_plugin_scoreboard_find(rule->stats_sb, vcpu_index);
        rs->cycles_driven += driven;
        if (track_min) {
            rs->cycles_min += mn;
        }
        if (track_max) {
            rs->cycles_max += mx;
        }
        if (track_spread && mx != mn) {
            rs->spread += mx - mn;
        }
    }
}

static void add_param_contrib_runtime(const Node *expr, int64_t v,
                                      GArray *used, unsigned int vcpu_index)
{
    int64_t prev, cur;
    uint64_t mask = 0;

    if (!track_rules || !expr || !used || !used->len || params->len > 64) {
        return;
    }
    prev = eval_mask(expr, v, 0);
    for (guint i = 0; i < used->len; i++) {
        int idx = g_array_index(used, int, i);
        mask |= 1ULL << idx;
        cur = eval_mask(expr, v, mask);
        if (cur != prev) {
            Param *p = &g_array_index(params, Param, idx);
            uint64_t *pv = qemu_plugin_scoreboard_find(p->spread_sb, vcpu_index);
            *pv += (uint64_t)(cur - prev);
        }
        prev = cur;
    }
}

static void add_branch_taken(unsigned int vcpu_index, vCPUState *st,
                             const BranchData *b)
{
    if (!track_min && !track_max && !timectl && !rp_mode && b->window < 0 &&
        !track_rules) {
        st->cycles += b->taken_driven;
        if (track_spread && b->taken_max != b->taken_min) {
            st->spread += b->taken_max - b->taken_min;
        }
        goto contrib;
    }
    add_cost_runtime(vcpu_index, b->taken_driven, b->taken_min, b->taken_max,
                     b->window, b->rule);
contrib:
    if (track_rules && b->taken_contrib) {
        for (guint i = 0; i < params->len; i++) {
            if (b->taken_contrib[i]) {
                Param *p = &g_array_index(params, Param, i);
                uint64_t *pv = qemu_plugin_scoreboard_find(p->spread_sb,
                                                           vcpu_index);
                *pv += b->taken_contrib[i];
            }
        }
    }
    (void)st;
}

/* ---- two-cursor fetch/exec model ---- */

static inline int fetch_word_bytes(void)
{
    uint32_t w = fetch_cfg.width_bits / 8;
    return w ? (int)w : 4;
}

static inline bool fetch_buffered(void)
{
    return fetch_cfg.buffer_bytes > (uint32_t)fetch_word_bytes();
}

static inline int fetch_queue_slots(void)
{
    int w = fetch_word_bytes();
    int k = (int)((fetch_cfg.buffer_bytes + (uint32_t)w - 1) / (uint32_t)w);
    if (k < 1) {
        k = 1;
    }
    if (k > FETCH_QMAX) {
        k = FETCH_QMAX;
    }
    return k;
}

static inline uint64_t fetch_fetch_ws(uint64_t addr)
{
    const WaitRegion *r = find_region(addr);
    return r ? r->fetch_ws : 0;
}

/* Schedule sequential prefetches up to the queue capacity.  A transfer takes
 * 1 + fetch_ws cycles (the harness accepts a new grant in the same cycle the
 * previous response returns). */
static void fetch_issue_until(vCPUState *st, int64_t now)
{
    FetchState *fs = &st->fetch;
    const int w = fetch_word_bytes();
    const int cap = fetch_queue_slots();

    if (!fetch_buffered()) {
        return;
    }
    while (fs->qn < cap) {
        FetchEntry e;
        int64_t issue = fs->bus_free > now ? fs->bus_free : now;
        int64_t latency = 1 + (int64_t)fetch_fetch_ws(fs->next_addr);

        e.addr = fs->next_addr;
        e.issue = issue;
        e.complete = issue + latency;
        fs->q[fs->qn++] = e;
        fs->bus_free = e.complete;
        fs->fetch_cycle = (uint64_t)fs->bus_free;
        fs->next_addr += (uint64_t)w;
    }
}

static void fetch_flush_redirect(vCPUState *st, uint64_t target, int64_t resolve)
{
    FetchState *fs = &st->fetch;
    int64_t bf = resolve;
    int w = fetch_word_bytes();

    for (int i = 0; i < fs->qn; i++) {
        if (fs->q[i].issue < resolve && fs->q[i].complete > bf) {
            bf = fs->q[i].complete;
        }
    }
    fs->qn = 0;
    fs->bus_free = bf;
    fs->have_word = false;
    fs->next_addr = target & ~((uint64_t)w - 1);
    fetch_issue_until(st, bf);
}

static void fetch_instruction(unsigned int vcpu_index, vCPUState *st,
                              const Rule *rule, uint64_t pc, uint64_t sz,
                              int window, uint64_t e_driven,
                              uint64_t e_min, uint64_t e_max)
{
    FetchState *fs = &st->fetch;
    const int w = fetch_word_bytes();
    uint64_t word = pc & ~((uint64_t)w - 1);
    bool redirect = fs->have_last &&
        (fs->redirect_pending || pc != fs->last_pc + fs->last_sz);
    uint64_t delta = 0;

    (void)e_min;
    (void)e_max;
    if (!fetch_cfg.enabled) {
        return;
    }
    if (sz == 0) {
        sz = 1;
    }
    /* The first data wait state of a memory instruction immediately before an
     * independent redirect overlaps the redirect bubble; undo that double
     * count for an unconditional jump (conditional branches are handled when
     * the taken/not-taken outcome is known at the next TB). */
    if (fetch_cfg.branch_overlaps_data && fs->data_overlap_credit &&
        rule && rule->redirect && !rule->branch) {
        fs->data_overlap_credit = 0;
        if (fs->exec_cycle > 0) {
            fs->exec_cycle--;
        }
        /* The credit belongs to the earlier memory instruction's data wait;
         * subtract there so its rule/window totals stay consistent. */
        add_cost_runtime(vcpu_index, UINT64_MAX, UINT64_MAX, UINT64_MAX,
                         fs->data_overlap_window, fs->data_overlap_rule);
        fs->data_overlap_rule = NULL;
    }

    if (fetch_buffered()) {
        int64_t ready = 0;
        int64_t old_exec = (int64_t)fs->exec_cycle;
        uint64_t last_byte = pc + sz - 1;
        uint64_t last_word = last_byte & ~((uint64_t)w - 1);

        if (!fs->have_last && fs->qn == 0) {
            fs->bus_free = 0;
            fs->next_addr = word;
            fetch_issue_until(st, 0);
        }
        if (redirect) {
            int64_t f = (int64_t)fetch_fetch_ws(pc);
            int64_t rt = old_exec + f - 1;
            if (rt < 0) {
                rt = 0;
            }
            fetch_flush_redirect(st, word, rt);
            fs->have_word = false;
            fs->redirect_pending = false;
        }
        for (uint64_t wa = word; wa <= last_word; wa += (uint64_t)w) {
            int idx = -1;
            if (fs->have_word && fs->last_word_addr == wa) {
                if (fs->last_word_ready > ready) {
                    ready = fs->last_word_ready;
                }
                continue;
            }
            for (int i = 0; i < fs->qn; i++) {
                if (fs->q[i].addr == wa) {
                    idx = i;
                    break;
                }
            }
            if (idx < 0) {
                int64_t f = (int64_t)fetch_fetch_ws(pc);
                int64_t rt = old_exec + f - 1;
                if (rt < 0) {
                    rt = 0;
                }
                fetch_flush_redirect(st, wa, rt);
                for (int i = 0; i < fs->qn; i++) {
                    if (fs->q[i].addr == wa) {
                        idx = i;
                        break;
                    }
                }
            }
            if (idx >= 0) {
                if (fs->q[idx].complete > ready) {
                    ready = fs->q[idx].complete;
                }
                int remain = fs->qn - (idx + 1);
                if (remain > 0) {
                    memmove(&fs->q[0], &fs->q[idx + 1],
                            (size_t)remain * sizeof(FetchEntry));
                }
                fs->qn = remain;
            }
        }
        fs->have_word = true;
        fs->last_word_addr = last_word;
        fs->last_word_ready = ready;
        fs->fetch_cycle = (uint64_t)ready;
        int64_t start = old_exec > ready ? old_exec : ready;
        if (start > old_exec) {
            delta = (uint64_t)(start - old_exec);
        }
        fetch_issue_until(st, start);
        fs->exec_cycle = (uint64_t)(start + (int64_t)e_driven);
        if (delta) {
            add_cost_runtime(vcpu_index, delta, delta, delta, window, rule);
        }
    } else {
        /* One-word prefetch / non-pipelined core: the fetch wait of an
         * instruction is hidden by its own multi-cycle execution beyond the
         * base latency; memory and redirect instructions do not overlap. */
        uint64_t f = 0;
        bool new_word = true;

        if (redirect) {
            fs->have_word = false;
            fs->redirect_pending = false;
        }
        if (!redirect && fs->have_word && fs->last_word_addr == word &&
            pc == fs->last_pc + fs->last_sz) {
            new_word = false;
        }
        if (new_word) {
            f = fetch_fetch_ws(pc);
            if (f) {
                uint64_t hidden = 0;
                bool can_overlap = fetch_cfg.overlap_exec && rule &&
                    !rule->mem && !rule->branch && !rule->redirect;
                if (can_overlap && e_driven > fetch_cfg.base_latency) {
                    hidden = e_driven - fetch_cfg.base_latency;
                }
                if (f > hidden) {
                    delta = f - hidden;
                }
            }
        }
        fs->have_word = true;
        fs->last_word_addr = (pc + sz - 1) & ~((uint64_t)w - 1);
        fs->last_word_ready = 0;
        fs->fetch_cycle = fs->exec_cycle + delta;
        fs->exec_cycle += delta + e_driven;
        if (delta) {
            add_cost_runtime(vcpu_index, delta, delta, delta, window, rule);
        }
    }
    fs->last_pc = pc;
    fs->last_sz = sz;
    fs->have_last = true;
    /* Unconditional jumps (jal/jalr) always flush the prefetched path, even
     * when the target happens to be the sequential next instruction. */
    if (fetch_buffered() && rule && rule->redirect && !rule->branch) {
        fs->redirect_pending = true;
    }
}

static void fetch_note_branch_taken(unsigned int vcpu_index, vCPUState *st,
                                    const BranchData *b)
{
    FetchState *fs = &st->fetch;

    if (!fetch_cfg.enabled) {
        return;
    }
    fs->exec_cycle += b->taken_driven;
    fs->redirect_pending = true;
    if (!fetch_buffered() && fetch_cfg.branch_flushes) {
        uint64_t f = fetch_fetch_ws(b->pc);
        if (f) {
            add_cost_runtime(vcpu_index, f, f, f, b->window, b->rule);
            fs->exec_cycle += f;
        }
    }
}

/* Start of every TB: resolve a taken branch of the previous TB. */
static void tb_start_cb(unsigned int vcpu_index, void *udata)
{
    uint64_t pc = (uint64_t)(uintptr_t)udata;
    vCPUState *st = vcpu_state(vcpu_index);
    const BranchData *b = (const BranchData *)(uintptr_t)st->pending_branch_ptr;

    if (st->carry_rule_ptr && st->carry_end_pc != pc) {
        st->carry_rule_ptr = 0;
        st->carry_dest_ptr = 0;
    }
    if (b) {
        if (pc != b->fallthrough) {
            BranchData adjusted;
            const BranchData *use = b;
            if (fetch_cfg.enabled && fetch_cfg.branch_overlaps_data &&
                st->fetch.data_overlap_credit) {
                st->fetch.data_overlap_credit = 0;
                adjusted = *b;
                if (adjusted.taken_driven) {
                    adjusted.taken_driven--;
                }
                if (adjusted.taken_min) {
                    adjusted.taken_min--;
                }
                if (adjusted.taken_max) {
                    adjusted.taken_max--;
                }
                use = &adjusted;
            }
            if (!track_min && !track_max && !timectl && !rp_mode &&
                use->window < 0 && !track_rules) {
                st->cycles += use->taken_driven;
                if (track_spread && use->taken_max != use->taken_min) {
                    st->spread += use->taken_max - use->taken_min;
                }
            } else {
                add_branch_taken(vcpu_index, st, use);
            }
            fetch_note_branch_taken(vcpu_index, st, use);
        } else if (fetch_cfg.enabled) {
            st->fetch.data_overlap_credit = 0;
        }
        st->pending_branch_ptr = 0;
    }
}

/* Conditional callback: called only when accumulated cycles reach quantum. */
static void sync_cb(unsigned int vcpu_index, void *udata)
{
    (void)udata;
    qemu_plugin_u64_set(sync_u64, vcpu_index, 0);
    push_time();
    if (rp_mode && rp_sync_fn) {
        rp_sync_count++;
        rp_sync_fn();
    }
}

static uint64_t read_reg(unsigned int vcpu_index,
                         struct qemu_plugin_register *h)
{
    vCPUState *st = vcpu_state(vcpu_index);
    uint64_t v = 0;

    if (!st->regbuf) {
        st->regbuf = g_byte_array_new();
    }
    g_byte_array_set_size(st->regbuf, 0);
    if (h && qemu_plugin_read_register(h, st->regbuf) > 0) {
        for (guint i = 0; i < st->regbuf->len && i < 8; i++) {
            v |= (uint64_t)st->regbuf->data[i] << (8 * i);
        }
    }
    return v;
}

static void dyn_cb(unsigned int vcpu_index, void *udata)
{
    const DynData *d = udata;
    int64_t nval = (int64_t)read_reg(vcpu_index, d->reg);
    uint64_t dr = (uint64_t)eval_bound(d->rule->cycles, nval, bound);
    uint64_t mn = (uint64_t)eval_bound(d->rule->cycles, nval, BOUND_MIN);
    uint64_t mx = (uint64_t)eval_bound(d->rule->cycles, nval, BOUND_MAX);

    add_cost_runtime(vcpu_index, dr, mn, mx, d->window, d->rule);
    if (track_rules) {
        add_param_contrib_runtime(d->rule->cycles, nval,
                                  d->rule->cycle_params, vcpu_index);
    }
    if (fetch_cfg.enabled) {
        vCPUState *st = vcpu_state(vcpu_index);
        fetch_instruction(vcpu_index, st, d->rule, d->pc, d->sz,
                          d->window, dr, mn, mx);
    }
}

static void fetch_exec_cb(unsigned int vcpu_index, void *udata)
{
    const FetchData *d = udata;
    vCPUState *st = vcpu_state(vcpu_index);

    fetch_instruction(vcpu_index, st, d->rule, d->pc, d->sz, d->window,
                      d->base_driven, d->base_min, d->base_max);
}

#ifdef HAVE_SILKIT
static uint64_t cycle_to_ns(uint64_t c)
{
    return (uint64_t)((double)c * 1e9 / (double)hz);
}

static bool io_range_match(uint64_t addr)
{
    for (guint i = 0; i < io_regions->len; i++) {
        const WaitRegion *r = &g_array_index(io_regions, WaitRegion, i);
        if (addr >= r->base && addr - r->base < r->size) {
            return true;
        }
    }
    return false;
}

/* With explicit io= ranges forward those addresses; otherwise real MMIO. */
static bool forward_access(uint64_t addr, qemu_plugin_meminfo_t info)
{
    if (io_regions->len) {
        return io_range_match(addr);
    }
    struct qemu_plugin_hwaddr *h = qemu_plugin_get_hwaddr(info, addr);
    return h && qemu_plugin_hwaddr_is_io(h);
}

static uint64_t mem_value(qemu_plugin_meminfo_t info)
{
    qemu_plugin_mem_value v = qemu_plugin_mem_get_value(info);

    switch (v.type) {
    case QEMU_PLUGIN_MEM_VALUE_U8: return v.data.u8;
    case QEMU_PLUGIN_MEM_VALUE_U16: return v.data.u16;
    case QEMU_PLUGIN_MEM_VALUE_U32: return v.data.u32;
    case QEMU_PLUGIN_MEM_VALUE_U64: return v.data.u64;
    case QEMU_PLUGIN_MEM_VALUE_U128: return v.data.u128.low;
    default: return 0;
    }
}
#endif

static void mem_cb(unsigned int vcpu_index, qemu_plugin_meminfo_t info,
                   uint64_t vaddr, void *udata)
{
    const MemData *md = udata;
    const bool is_mem_rule = md && md->mem_rule;
    const WaitRegion *r = (is_mem_rule && any_data_wait) ?
        find_region(vaddr) : NULL;
    uint64_t cost = 0;

    if (r && r->data_ws) {
        cost = r->data_ws;
        add_cost_runtime(vcpu_index, cost, cost, cost,
                         md ? md->window : -1, md ? md->rule : NULL);
        if (fetch_cfg.enabled) {
            vCPUState *st = vcpu_state(vcpu_index);
            st->fetch.exec_cycle += cost;
            if (fetch_cfg.branch_overlaps_data && md && md->overlap_next) {
                st->fetch.data_overlap_credit = 1;
                st->fetch.data_overlap_rule = md->rule;
                st->fetch.data_overlap_window = md->window;
            }
        }
    }
    if (marker_addr != UINT64_MAX && vaddr == marker_addr &&
        qemu_plugin_mem_is_store(info)) {
        qemu_plugin_mem_value v = qemu_plugin_mem_get_value(info);
        uint64_t mcycle = cur_cycles();
        if (markers) {
            MarkerRec *mr = g_new0(MarkerRec, 1);
            mr->id = v.data.u32;
            mr->cycle = mcycle;
            g_ptr_array_add(markers, mr);
        }
        g_autofree gchar *s = g_strdup_printf("MARK %" PRIu32 " %" PRIu64 "\n",
                                              v.data.u32, mcycle);
        qemu_plugin_outs(s);
        push_time();
        qemu_plugin_u64_set(sync_u64, vcpu_index, 0);
        if (v.data.u32 == 0xffffffffu) {
            end_frozen = true;
        }
    }
#ifdef HAVE_SILKIT
    if (silkit_bridge && forward_access(vaddr, info)) {
        SilKitTx tx;

        memset(&tx, 0, sizeof(tx));
        tx.version = SILKIT_WIRE_VERSION;
        tx.flags = qemu_plugin_mem_is_store(info) ? SILKIT_TX_WRITE : 0;
        tx.seq = ++io_seq;
        tx.cycle = cur_cycles();
        tx.ns = cycle_to_ns(tx.cycle);
        tx.addr = vaddr;
        tx.size = 1u << qemu_plugin_mem_size_shift(info);
        tx.data = qemu_plugin_mem_is_store(info) ? mem_value(info) : 0;
        tx.cost_cycles = cost;
        tx.hz = hz;
        silkit_bridge_publish(silkit_bridge, &tx);
    }
#endif
}

static void vcpu_init(unsigned int cpu_index, void *udata)
{
    vCPUState *st = qemu_plugin_scoreboard_find(vcpus, cpu_index);

    if (cpu_index == 0) {
        vcpu0_state = st;
    } else {
        /* scoreboards may have been reallocated when a new vCPU is added */
        vcpu0_state = qemu_plugin_scoreboard_find(vcpus, 0);
    }
    if (!st->regbuf) {
        st->regbuf = g_byte_array_new();
    }
    memset(&st->fetch, 0, sizeof(st->fetch));
    g_mutex_lock(&regs_lock);
    if (regs_by_index->len == 0) {
        GArray *regs = qemu_plugin_get_registers();

        for (guint i = 0; regs && i < regs->len; i++) {
            qemu_plugin_reg_descriptor *d =
                &g_array_index(regs, qemu_plugin_reg_descriptor, i);
            g_ptr_array_add(regs_by_index, d->handle);
            g_hash_table_insert(regs_by_name, g_strdup(d->name), d->handle);
        }
        if (regs) {
            g_array_free(regs, TRUE);
        }
    }
    g_mutex_unlock(&regs_lock);
    (void)udata;
}

static void vcpu_idle_cb(unsigned int cpu_index, void *udata)
{
    (void)cpu_index;
    (void)udata;
    /* vCPU halt/stop: do not queue more virtual-time work during teardown. */
    time_frozen = true;
}

static void vcpu_resume_cb(unsigned int cpu_index, void *udata)
{
    (void)cpu_index;
    (void)udata;
    time_frozen = false;
}

static void vcpu_exit_cb(unsigned int cpu_index, void *udata)
{
    (void)cpu_index;
    (void)udata;
    if (qemu_plugin_num_vcpus() <= 1) {
        time_frozen = true;
    }
}

static const Pair *match_pair(const Rule *prev, const Rule *rule,
                              const char *prev_dest, const char *text);

static void cross_enter_cb(unsigned int vcpu_index, void *udata)
{
    const CrossEnterData *d = udata;
    vCPUState *st = vcpu_state(vcpu_index);
    const Rule *cr = (const Rule *)(uintptr_t)st->carry_rule_ptr;
    const char *dest = (const char *)(uintptr_t)st->carry_dest_ptr;
    const Pair *pair;
    uint64_t disc;
    int64_t dd, dm, dx;

    if (!cr || st->carry_end_pc != d->pc) {
        return;
    }
    pair = match_pair(cr, d->rule, dest, d->text);
    if (!pair) {
        return;
    }
    if (pair->penalty) {
        dd = (int64_t)pair->penalty;
        dm = dx = dd;
    } else {
        disc = pair->discount;
        dd = -(int64_t)(d->base_driven < disc ? d->base_driven : disc);
        dm = has_range_params ?
            -(int64_t)(d->base_min < disc ? d->base_min : disc) : dd;
        dx = has_range_params ?
            -(int64_t)(d->base_max < disc ? d->base_max : disc) : dd;
    }
    if (!dd && !dm && !dx) {
        return;
    }
    st->cycles = (uint64_t)((int64_t)st->cycles + dd);
    if (track_min) {
        st->cycles_min = (uint64_t)((int64_t)st->cycles_min + dm);
    }
    if (track_max) {
        st->cycles_max = (uint64_t)((int64_t)st->cycles_max + dx);
    }
    if (track_spread && dx != dm) {
        st->spread = (uint64_t)((int64_t)st->spread + (dx - dm));
    }
    if (timectl || rp_mode) {
        st->sync_cycles = (uint64_t)((int64_t)st->sync_cycles + dd);
    }
    if (d->window >= 0) {
        Window *w = &g_array_index(windows, Window, d->window);
        WindowState *ws = qemu_plugin_scoreboard_find(w->sb, vcpu_index);
        ws->cycles = (uint64_t)((int64_t)ws->cycles + dd);
        if (track_min) {
            ws->cycles_min = (uint64_t)((int64_t)ws->cycles_min + dm);
        }
        if (track_max) {
            ws->cycles_max = (uint64_t)((int64_t)ws->cycles_max + dx);
        }
        if (track_spread && dx != dm) {
            ws->spread = (uint64_t)((int64_t)ws->spread + (dx - dm));
        }
    }
    if (track_rules && d->rule) {
        RuleStats *rs = qemu_plugin_scoreboard_find(d->rule->stats_sb,
                                                    vcpu_index);
        rs->cycles_driven = (uint64_t)((int64_t)rs->cycles_driven + dd);
        if (track_min) {
            rs->cycles_min = (uint64_t)((int64_t)rs->cycles_min + dm);
        }
        if (track_max) {
            rs->cycles_max = (uint64_t)((int64_t)rs->cycles_max + dx);
        }
        if (track_spread && dx != dm) {
            rs->spread = (uint64_t)((int64_t)rs->spread + (dx - dm));
        }
    }
}

static const Rule *match_rule(uint32_t w, const char *mnemonic, const char *text)
{
    for (guint i = 0; i < rules->len; i++) {
        const Rule *r = g_ptr_array_index(rules, i);

        for (guint k = 0; k < r->mv->len; k++) {
            const MV *m = &g_array_index(r->mv, MV, k);
            if ((w & m->mask) == m->value) {
                return r;
            }
        }
        if (r->mn || r->tx) {
            bool ok = true;

            if (r->mn) {
                ok = mnemonic && g_regex_match(r->mn, mnemonic, 0, NULL);
            }
            if (ok && r->tx) {
                ok = text && g_regex_match(r->tx, text, 0, NULL);
            }
            if (ok) {
                return r;
            }
        }
    }
    return NULL;
}

static bool needs_disas(void)
{
    if (report || trace || pairs->len) {
        return true;
    }
    for (guint i = 0; i < rules->len; i++) {
        const Rule *r = g_ptr_array_index(rules, i);
        if (r->mn || r->tx || r->nk == N_LAST || r->nk == N_REGLIST) {
            return true;
        }
    }
    return false;
}

static bool parse_int_operand(const char *s, int64_t *out)
{
    char *end;

    *out = strtoll(s, &end, 0);
    return end != s && *end == '\0';
}

/* Number of registers in the "{...}" list of a disassembly string; "r4-r7" counts 4. */
static int count_reglist(const char *text)
{
    const char *open = strchr(text, '{');
    const char *close = open ? strchr(open, '}') : NULL;
    int count = 0;

    if (!open || !close) {
        return 0;
    }
    g_autofree char *list = g_strndup(open + 1, close - open - 1);
    g_auto(GStrv) items = g_strsplit(list, ",", -1);

    for (int i = 0; items[i]; i++) {
        char *dash = strchr(items[i], '-');
        g_strstrip(items[i]);
        if (!*items[i]) {
            continue;
        }
        if (dash) {
            int a = atoi(items[i] + 1), b = atoi(dash + 2);
            count += b >= a ? b - a + 1 : 1;
        } else {
            count++;
        }
    }
    return count;
}

/* First operand of a disassembly string, e.g. "ldr r0, [r1]" -> "r0". */
static char *first_operand(const char *text)
{
    const char *p = text;
    size_t len;

    while (isspace((unsigned char)*p)) {
        p++;
    }
    p += strcspn(p, " \t");
    while (isspace((unsigned char)*p)) {
        p++;
    }
    len = strcspn(p, ",");
    return g_ascii_strdown(g_strstrip(g_strndup(p, len)), -1);
}

/* Does the address part "[...]" of the disassembly use register `reg`? */
static bool address_uses(const char *text, const char *reg)
{
    const char *open = strchr(text, '[');
    const char *close = open ? strchr(open, ']') : NULL;
    bool used = false;

    if (!open || !close || !reg) {
        return false;
    }
    g_autofree char *inside = g_strndup(open + 1, close - open - 1);
    g_auto(GStrv) items = g_strsplit(inside, ",", -1);

    for (int i = 0; items[i]; i++) {
        g_autofree char *tok = g_ascii_strdown(g_strstrip(items[i]), -1);
        if (!strcmp(tok, reg)) {
            used = true;
        }
    }
    return used;
}

/* Branch/pseudo instructions whose first operand is a source, not a
 * destination, so it must be inspected for dependencies. */
static bool first_operand_is_source(const char *text)
{
    static const char *const names[] = {
        "beq", "bne", "blt", "bge", "bltu", "bgeu",
        "beqz", "bnez", "blez", "bgez", "bltz", "bgtz",
        "ble", "bgt", "bleu", "bgtu", "bgt", "jr", "ret",
        "c.beqz", "c.bnez", "c.jr", "c.jalr", NULL
    };
    const char *p = text;
    size_t n;

    while (isspace((unsigned char)*p)) {
        p++;
    }
    n = strcspn(p, " \t");
    for (int i = 0; names[i]; i++) {
        if (strlen(names[i]) == n && !g_ascii_strncasecmp(p, names[i], n)) {
            return true;
        }
    }
    return false;
}

/* Mnemonic of a disassembly string (allocated) or NULL. */
static char *mnemonic_of(const char *text)
{
    const char *p = text;
    size_t n;

    while (isspace((unsigned char)*p)) {
        p++;
    }
    n = strcspn(p, " \t");
    return g_ascii_strdown(g_strndup(p, n), -1);
}

/* Does this RISC-V instruction write a result to its first operand?  Stores,
 * branches, jumps and system instructions do not produce a register result. */
static bool instruction_writes_rd(const char *text)
{
    static const char *const no_dest[] = {
        "j", "jr", "ret", "nop", "ecall", "ebreak", "mret", "sret", "wfi",
        "fence", "fence.i", "sfence.vma", "sw", "sh", "sb", "sd", "sc.w",
        "sc.d", "c.sw", "c.swsp", "c.sd", "c.sdsp", "c.j", "c.jr",
        "c.ebreak", "c.nop", NULL
    };
    g_autofree char *mn = mnemonic_of(text);
    if (!mn || !*mn || first_operand_is_source(text)) {
        return false;
    }
    for (int i = 0; no_dest[i]; i++) {
        if (!strcmp(mn, no_dest[i])) {
            return false;
        }
    }
    return true;
}

/* Does the token stream contain register `reg` as a whole operand token? */
static bool tokens_use_register(const char *s, const char *reg)
{
    size_t rlen;
    if (!s || !reg || !*reg) {
        return false;
    }
    rlen = strlen(reg);
    while (*s) {
        const char *p;
        if (*s == '#') {
            break;
        }
        if (!isalnum((unsigned char)*s) && *s != '_') {
            s++;
            continue;
        }
        p = s;
        while (isalnum((unsigned char)*p) || *p == '_') {
            p++;
        }
        if ((size_t)(p - s) == rlen &&
            !g_ascii_strncasecmp(s, reg, rlen)) {
            return true;
        }
        s = p;
    }
    return false;
}

/* Does the following instruction read the register produced by the previous
 * instruction?  The first operand is the destination for most RISC-V
 * instructions, so it is skipped; branches use it as a source, and stores use
 * it as store data (which the Hazard3 pipeline bypasses in M, so it is not a
 * load-use dependency).  Address operands in parentheses occur after the
 * first comma and are therefore included. */
static bool dependent_uses(const char *text, const char *prev_dest)
{
    const char *p;
    const char *ops;
    size_t mnlen;
    g_autofree char *mn = NULL;

    if (!text || !prev_dest || !*prev_dest) {
        return false;
    }
    p = text;
    while (isspace((unsigned char)*p)) {
        p++;
    }
    mnlen = strcspn(p, " \t");
    mn = g_ascii_strdown(g_strndup(p, mnlen), -1);
    ops = p + mnlen;
    while (isspace((unsigned char)*ops)) {
        ops++;
    }
    /* ret / c.jr? are pseudo-instructions whose implicit source is ra
     * (c.jr has an explicit operand and is in the source list). */
    if (!strcmp(mn, "ret")) {
        return !g_ascii_strcasecmp(prev_dest, "ra");
    }
    if (!first_operand_is_source(text)) {
        const char *comma = strchr(ops, ',');
        if (!comma) {
            /* jalr rs1 shorthand reads rs1; all other comma-less forms have
             * no register source operands. */
            return !strcmp(mn, "jalr") &&
                tokens_use_register(ops, prev_dest);
        }
        ops = comma + 1;
    }
    return tokens_use_register(ops, prev_dest);
}

static bool in_list(GPtrArray *list, const Rule *r)
{
    for (guint i = 0; i < list->len; i++) {
        if (g_ptr_array_index(list, i) == r) {
            return true;
        }
    }
    return false;
}

static const Pair *match_pair(const Rule *prev, const Rule *rule,
                              const char *prev_dest, const char *text)
{
    if (!prev) {
        return NULL;
    }
    for (guint i = 0; i < pairs->len; i++) {
        const Pair *p = g_ptr_array_index(pairs, i);
        if (!p->any_prev && !in_list(p->prev, prev)) {
            continue;
        }
        if (!p->any_next && (!rule || !in_list(p->next, rule))) {
            continue;
        }
        if (p->independent && text && address_uses(text, prev_dest)) {
            continue;
        }
        if (p->dependent && !dependent_uses(text, prev_dest)) {
            continue;
        }
        return p;
    }
    return NULL;
}

/* Apply a pair's penalty/discount to a translated instruction plan. */
static void apply_pair_to_plan(InsnPlan *t, const Pair *pair)
{
    if (!t || !pair) {
        return;
    }
    if (pair->penalty) {
        t->base_driven += pair->penalty;
        t->base_min += pair->penalty;
        t->base_max += pair->penalty;
        t->fixed_driven += pair->penalty;
        t->fixed_min += pair->penalty;
        t->fixed_max += pair->penalty;
    } else {
        t->base_driven = t->base_driven > pair->discount ?
            t->base_driven - pair->discount : 0;
        t->base_min = t->base_min > pair->discount ?
            t->base_min - pair->discount : 0;
        t->base_max = t->base_max > pair->discount ?
            t->base_max - pair->discount : 0;
        t->fixed_driven = t->fixed_driven > pair->discount ?
            t->fixed_driven - pair->discount : 0;
        t->fixed_min = t->fixed_min > pair->discount ?
            t->fixed_min - pair->discount : 0;
        t->fixed_max = t->fixed_max > pair->discount ?
            t->fixed_max - pair->discount : 0;
    }
}

static bool plan_boundary(const InsnPlan *p)
{
    return p->dynamic || p->branch || p->mem_cb;
}

static void compute_param_contribs(const Node *expr, int64_t v,
                                   GArray *used, uint64_t *out)
{
    int64_t prev, cur;
    uint64_t mask = 0;

    if (!expr || !used || !out) {
        return;
    }
    prev = eval_mask(expr, v, 0);
    for (guint i = 0; i < used->len; i++) {
        int idx = g_array_index(used, int, i);
        mask |= 1ULL << idx;
        cur = eval_mask(expr, v, mask);
        out[idx] = (uint64_t)(cur - prev);
        prev = cur;
    }
}

static void emit_param_contribs_inline(struct qemu_plugin_insn *insn,
                                       const Node *expr, GArray *used,
                                       int64_t nval)
{
    int64_t prev, cur;
    uint64_t mask = 0;

    if (!track_rules || !expr || !used || !used->len || params->len > 64) {
        return;
    }
    prev = eval_mask(expr, nval, 0);
    for (guint i = 0; i < used->len; i++) {
        int idx = g_array_index(used, int, i);
        mask |= 1ULL << idx;
        cur = eval_mask(expr, nval, mask);
        if (cur != prev) {
            Param *p = &g_array_index(params, Param, idx);
            qemu_plugin_register_vcpu_insn_exec_inline_per_vcpu(
                insn, QEMU_PLUGIN_INLINE_ADD_U64, p->spread,
                (uint64_t)(cur - prev));
        }
        prev = cur;
    }
}

static void emit_stats_inline(struct qemu_plugin_insn *insn,
                              qemu_plugin_u64 hits_u64,
                              qemu_plugin_u64 cyc_dr_u64,
                              qemu_plugin_u64 cyc_mn_u64,
                              qemu_plugin_u64 cyc_mx_u64,
                              qemu_plugin_u64 spread_arg,
                              uint64_t dr, uint64_t mn, uint64_t mx)
{
    qemu_plugin_register_vcpu_insn_exec_inline_per_vcpu(
        insn, QEMU_PLUGIN_INLINE_ADD_U64, hits_u64, 1);
    qemu_plugin_register_vcpu_insn_exec_inline_per_vcpu(
        insn, QEMU_PLUGIN_INLINE_ADD_U64, cyc_dr_u64, dr);
    if (track_min) {
        qemu_plugin_register_vcpu_insn_exec_inline_per_vcpu(
            insn, QEMU_PLUGIN_INLINE_ADD_U64, cyc_mn_u64, mn);
    }
    if (track_max) {
        qemu_plugin_register_vcpu_insn_exec_inline_per_vcpu(
            insn, QEMU_PLUGIN_INLINE_ADD_U64, cyc_mx_u64, mx);
    }
    if (track_spread && mx != mn) {
        qemu_plugin_register_vcpu_insn_exec_inline_per_vcpu(
            insn, QEMU_PLUGIN_INLINE_ADD_U64, spread_arg, mx - mn);
    }
}

static void vcpu_tb_trans(struct qemu_plugin_tb *tb, void *udata)
{
    size_t n = qemu_plugin_tb_n_insns(tb);
    bool disas = needs_disas();
    const Rule *prev_rule = NULL;
    char *prev_dest = NULL;
    InsnPlan *plans;
    uint64_t tb_vaddr = qemu_plugin_tb_vaddr(tb);

    if (n == 0) {
        return;
    }

    if (has_branch_rules || pairs->len) {
        qemu_plugin_register_vcpu_tb_exec_cb(
            tb, tb_start_cb, QEMU_PLUGIN_CB_NO_REGS,
            (void *)(uintptr_t)tb_vaddr);
    }
    if ((timectl || rp_mode) && quantum > 0) {
        qemu_plugin_register_vcpu_tb_exec_cond_cb(
            tb, sync_cb, QEMU_PLUGIN_CB_NO_REGS,
            QEMU_PLUGIN_COND_GE, sync_u64, quantum, NULL);
    }

    plans = g_new0(InsnPlan, n);
    for (size_t i = 0; i < n; i++) {
        struct qemu_plugin_insn *insn = qemu_plugin_tb_get_insn(tb, i);
        InsnPlan *p = &plans[i];
        uint32_t w = 0;
        uint64_t pc = qemu_plugin_insn_vaddr(insn);
        size_t sz = qemu_plugin_insn_size(insn);
        char *text = disas ? qemu_plugin_insn_disas(insn) : NULL;
        g_autofree char *mnemonic = NULL;
        const Rule *rule;
        uint64_t bdr, bmn, bmx;
        bool dynamic = false;
        int64_t trace_n = -2;
        struct qemu_plugin_register *dreg = NULL;
        const WaitRegion *wr;
        const Pair *pair;
        uint64_t fetch_ws = 0;
        int64_t nval = 0;
        bool have_n = false;

        qemu_plugin_insn_data(insn, &w, sz < 4 ? sz : 4);
        if (text) {
            const char *s = text;
            while (isspace((unsigned char)*s)) {
                s++;
            }
            mnemonic = g_strndup(s, strcspn(s, " \t"));
        }

        rule = match_rule(w, mnemonic, text);
        if (rule) {
            if (rule->nk == N_IMM) {
                nval = (w >> rule->lsb) & ((1u << rule->width) - 1);
                have_n = true;
            } else if (rule->nk == N_REG) {
                uint32_t idx = (w >> rule->lsb) & ((1u << rule->width) - 1);
                if (idx < regs_by_index->len) {
                    dreg = g_ptr_array_index(regs_by_index, idx);
                }
                dynamic = true;
            } else if (rule->nk == N_REGLIST && text) {
                nval = count_reglist(text);
                have_n = true;
            } else if (rule->nk == N_LAST && text) {
                const char *s = strrchr(text, ',');
                if (s) {
                    s++;
                } else {
                    s = strrchr(text, ' ');
                    s = s ? s + 1 : text;
                }
                g_autofree char *op = g_strstrip(g_strdup(s));
                if (parse_int_operand(op, &nval)) {
                    have_n = true;
                } else {
                    dreg = g_hash_table_lookup(regs_by_name, op);
                    dynamic = dreg != NULL;
                }
            }
        }

        if (!rule) {
            bdr = bmn = bmx = default_cycles;
        } else if (dynamic) {
            bdr = bmn = bmx = 0;
        } else {
            int64_t v = have_n ? nval : 0;
            bdr = (uint64_t)eval_bound(rule->cycles, v, bound);
            bmn = (uint64_t)eval_bound(rule->cycles, v, BOUND_MIN);
            bmx = (uint64_t)eval_bound(rule->cycles, v, BOUND_MAX);
        }
        trace_n = have_n ? nval : -1;

        pair = match_pair(prev_rule, rule, prev_dest, text);
        if (pair && !dynamic && !pair->on_prev) {
            if (pair->penalty) {
                bdr += pair->penalty;
                bmn += pair->penalty;
                bmx += pair->penalty;
            } else {
                bdr = bdr > pair->discount ? bdr - pair->discount : 0;
                bmn = bmn > pair->discount ? bmn - pair->discount : 0;
                bmx = bmx > pair->discount ? bmx - pair->discount : 0;
            }
        }
        prev_rule = rule;
        g_free(prev_dest);
        prev_dest = (text && instruction_writes_rd(text)) ?
            first_operand(text) : NULL;

        wr = find_region(pc);
        if (wr) {
            fetch_ws = wr->fetch_ws;
        }

        p->insn = insn;
        p->rule = rule;
        p->text = text;
        p->pc = pc;
        p->sz = sz;
        p->nval = nval;
        p->have_n = have_n;
        p->dreg = dreg;
        p->dynamic = dynamic;
        p->branch = rule && rule->branch;
        p->base_driven = bdr;
        p->base_min = bmn;
        p->base_max = bmx;
        p->fetch_ws = fetch_ws;
        if (fetch_cfg.enabled) {
            /* Phase 2 two-cursor model adds fetch wait states at run time. */
            p->fixed_driven = bdr;
            p->fixed_min = bmn;
            p->fixed_max = bmx;
        } else {
            p->fixed_driven = bdr + fetch_ws;
            p->fixed_min = bmn + fetch_ws;
            p->fixed_max = bmx + fetch_ws;
        }
        p->fetch_static = false;
        if (fetch_cfg.enabled && !fetch_buffered() && !dynamic) {
            int wb = fetch_word_bytes();
            if (wb > 0 && sz >= (size_t)wb &&
                pc % (uint64_t)wb == 0) {
                uint64_t hidden = 0;
                uint64_t delta;
                bool can_overlap = fetch_cfg.overlap_exec && rule &&
                    !rule->mem && !rule->branch && !rule->redirect;
                if (can_overlap && bdr > fetch_cfg.base_latency) {
                    hidden = bdr - fetch_cfg.base_latency;
                }
                delta = fetch_ws > hidden ? fetch_ws - hidden : 0;
                p->fixed_driven += delta;
                p->fixed_min += delta;
                p->fixed_max += delta;
                p->fetch_static = true;
            }
        }
        p->window = find_window(pc);
        p->pair = pair;
        if (pair && !dynamic && pair->on_prev && i > 0 &&
            !plans[i - 1].dynamic) {
            apply_pair_to_plan(&plans[i - 1], pair);
            plans[i - 1].pair = pair;
        }

        if (p->branch) {
            p->taken_driven = (uint64_t)eval_bound(rule->taken_expr, 0, bound);
            p->taken_min = (uint64_t)eval_bound(rule->taken_expr, 0, BOUND_MIN);
            p->taken_max = (uint64_t)eval_bound(rule->taken_expr, 0, BOUND_MAX);
        }

        /* Memory callback is registered only when it can observe something. */
        p->mem_cb = false;
        p->mem_rw = QEMU_PLUGIN_MEM_RW;
#ifdef HAVE_SILKIT
        if (silkit_bridge) {
            p->mem_cb = true;
            p->mem_rw = QEMU_PLUGIN_MEM_RW;
        } else
#endif
        if (rule && rule->mem) {
            if (any_data_wait) {
                p->mem_cb = true;
                p->mem_rw = QEMU_PLUGIN_MEM_RW;
            } else if (marker_addr != UINT64_MAX) {
                p->mem_cb = true;
                p->mem_rw = QEMU_PLUGIN_MEM_W;
            }
        }

        if (trace) {
            fprintf(stderr, "TRANS 0x%" PRIx64 " %-28s rule=%s cost=%" PRIu64 "%s n=%" PRId64 "%s\n",
                    pc, text ? text : "?", rule ? rule->name : "<default>",
                    p->fixed_driven, dynamic ? " (dynamic)" : "", trace_n,
                    pair ? (pair->on_prev ? " (paired prev)" : " (paired)") : "");
        }

        if (!rule && track_rules) {
            g_hash_table_add(unmatched,
                             g_strdup(mnemonic ? mnemonic : "<opcode>"));
        }
    }
    g_free(prev_dest);

    /* A memory instruction immediately before an independent redirect can
     * have its first data wait state overlap the redirect bubble. */
    for (size_t i = 0; i + 1 < n; i++) {
        InsnPlan *p = &plans[i];
        InsnPlan *q = &plans[i + 1];
        if (!fetch_cfg.enabled || !fetch_cfg.branch_overlaps_data ||
            !p->rule || !p->rule->mem || !q->rule || !q->rule->redirect) {
            continue;
        }
        bool dep = false;
        if (p->text && q->text && instruction_writes_rd(p->text)) {
            g_autofree char *dest = first_operand(p->text);
            dep = dependent_uses(q->text, dest);
        }
        if (!dep) {
            p->overlap_next = true;
        }
    }

    /* Second pass: emit coalesced straight-line segments and callbacks. */
    size_t i = 0;
    while (i < n) {
        size_t j;
        uint64_t sdr, smn, smx;
        int win = plans[i].window;

        if (plan_boundary(&plans[i])) {
            j = i + 1;
        } else {
            j = i + 1;
            while (j < n && plans[j].window == win) {
                if (plan_boundary(&plans[j])) {
                    j++;
                    break;
                }
                j++;
            }
        }
        sdr = smn = smx = 0;
        for (size_t k = i; k < j; k++) {
            sdr += plans[k].fixed_driven;
            smn += plans[k].fixed_min;
            smx += plans[k].fixed_max;
        }

        /* One inline add per cost/insn counter for the whole segment. */
        qemu_plugin_register_vcpu_insn_exec_inline_per_vcpu(
            plans[i].insn, QEMU_PLUGIN_INLINE_ADD_U64, cycles_u64, sdr);
        if (track_min) {
            qemu_plugin_register_vcpu_insn_exec_inline_per_vcpu(
                plans[i].insn, QEMU_PLUGIN_INLINE_ADD_U64, cycles_min_u64, smn);
        }
        if (track_max) {
            qemu_plugin_register_vcpu_insn_exec_inline_per_vcpu(
                plans[i].insn, QEMU_PLUGIN_INLINE_ADD_U64, cycles_max_u64, smx);
        }
        if (track_spread && smx != smn) {
            qemu_plugin_register_vcpu_insn_exec_inline_per_vcpu(
                plans[i].insn, QEMU_PLUGIN_INLINE_ADD_U64, spread_u64, smx - smn);
        }
        qemu_plugin_register_vcpu_insn_exec_inline_per_vcpu(
            plans[i].insn, QEMU_PLUGIN_INLINE_ADD_U64, insns_u64, j - i);
        if (timectl || rp_mode) {
            qemu_plugin_register_vcpu_insn_exec_inline_per_vcpu(
                plans[i].insn, QEMU_PLUGIN_INLINE_ADD_U64, sync_u64, sdr);
        }
        if (win >= 0) {
            Window *w = &g_array_index(windows, Window, win);
            qemu_plugin_register_vcpu_insn_exec_inline_per_vcpu(
                plans[i].insn, QEMU_PLUGIN_INLINE_ADD_U64, w->cycles, sdr);
            if (track_min) {
                qemu_plugin_register_vcpu_insn_exec_inline_per_vcpu(
                    plans[i].insn, QEMU_PLUGIN_INLINE_ADD_U64, w->cycles_min, smn);
            }
            if (track_max) {
                qemu_plugin_register_vcpu_insn_exec_inline_per_vcpu(
                    plans[i].insn, QEMU_PLUGIN_INLINE_ADD_U64, w->cycles_max, smx);
            }
            if (track_spread && smx != smn) {
                qemu_plugin_register_vcpu_insn_exec_inline_per_vcpu(
                    plans[i].insn, QEMU_PLUGIN_INLINE_ADD_U64, w->spread,
                    smx - smn);
            }
            qemu_plugin_register_vcpu_insn_exec_inline_per_vcpu(
                plans[i].insn, QEMU_PLUGIN_INLINE_ADD_U64, w->insns, j - i);
        }

        for (size_t k = i; k < j; k++) {
            InsnPlan *p = &plans[k];

            if (track_rules) {
                if (p->rule) {
                    emit_stats_inline(p->insn, p->rule->hits,
                                      p->rule->cycles_driven,
                                      p->rule->cycles_min,
                                      p->rule->cycles_max,
                                      p->rule->spread,
                                      p->fixed_driven, p->fixed_min,
                                      p->fixed_max);
                    if (!p->dynamic) {
                        emit_param_contribs_inline(
                            p->insn, p->rule->cycles,
                            p->rule->cycle_params,
                            p->have_n ? p->nval : 0);
                    }
                } else {
                    emit_stats_inline(p->insn, default_hits,
                                      default_cycles_driven,
                                      default_cycles_min,
                                      default_cycles_max,
                                      default_spread,
                                      p->fixed_driven, p->fixed_min,
                                      p->fixed_max);
                }
            }

            if (k == 0 && pairs->len && !p->dynamic &&
                (pairs_any_next ||
                 (p->rule && p->rule->in_pair_next))) {
                CrossEnterData *d = g_new0(CrossEnterData, 1);
                d->rule = p->rule;
                d->pc = p->pc;
                d->base_driven = p->base_driven;
                d->base_min = p->base_min;
                d->base_max = p->base_max;
                d->fetch_ws = p->fetch_ws;
                d->window = p->window;
                d->text = (pairs_need_text && p->text) ?
                    g_strdup(p->text) : NULL;
                qemu_plugin_register_vcpu_insn_exec_cb(
                    p->insn, cross_enter_cb, QEMU_PLUGIN_CB_NO_REGS, d);
            }

            if (p->dynamic) {
                DynData *d = g_new0(DynData, 1);
                d->rule = p->rule;
                d->reg = p->dreg;
                d->window = p->window;
                d->pc = p->pc;
                d->sz = p->sz;
                qemu_plugin_register_vcpu_insn_exec_cb(
                    p->insn, dyn_cb, QEMU_PLUGIN_CB_R_REGS, d);
            } else if (fetch_cfg.enabled && !p->fetch_static) {
                FetchData *d = g_new0(FetchData, 1);
                d->rule = p->rule;
                d->pc = p->pc;
                d->sz = p->sz;
                d->window = p->window;
                d->base_driven = p->base_driven;
                d->base_min = p->base_min;
                d->base_max = p->base_max;
                qemu_plugin_register_vcpu_insn_exec_cb(
                    p->insn, fetch_exec_cb, QEMU_PLUGIN_CB_NO_REGS, d);
            }

            if (p->branch) {
                BranchData *b = g_new0(BranchData, 1);
                b->rule = p->rule;
                b->pc = p->pc;
                b->fallthrough = p->pc + p->sz;
                b->taken_driven = p->taken_driven;
                b->taken_min = p->taken_min;
                b->taken_max = p->taken_max;
                b->window = p->window;
                if (track_rules && params->len &&
                    p->rule->taken_params->len) {
                    b->taken_contrib = g_new0(uint64_t, params->len);
                    compute_param_contribs(p->rule->taken_expr, 0,
                                           p->rule->taken_params,
                                           b->taken_contrib);
                }
                qemu_plugin_register_vcpu_insn_exec_inline_per_vcpu(
                    p->insn, QEMU_PLUGIN_INLINE_STORE_U64,
                    pending_branch_u64, (uint64_t)(uintptr_t)b);
            }

            if (p->mem_cb) {
                MemData *m = g_new0(MemData, 1);
                m->rule = p->rule;
                m->window = p->window;
                m->mem_rule = p->rule && p->rule->mem;
                m->overlap_next = p->overlap_next;
                qemu_plugin_register_vcpu_mem_cb(
                    p->insn, mem_cb, QEMU_PLUGIN_CB_NO_REGS,
                    p->mem_rw, m);
            }

            if (k == n - 1 && pairs->len) {
                if (p->rule && p->rule->in_pair_prev) {
                    const char *dest = NULL;
                    if (p->text) {
                        g_autofree char *d0 = first_operand(p->text);
                        dest = g_intern_string(d0);
                    }
                    qemu_plugin_register_vcpu_insn_exec_inline_per_vcpu(
                        p->insn, QEMU_PLUGIN_INLINE_STORE_U64,
                        carry_rule_u64, (uint64_t)(uintptr_t)p->rule);
                    qemu_plugin_register_vcpu_insn_exec_inline_per_vcpu(
                        p->insn, QEMU_PLUGIN_INLINE_STORE_U64,
                        carry_end_pc_u64, p->pc + p->sz);
                    qemu_plugin_register_vcpu_insn_exec_inline_per_vcpu(
                        p->insn, QEMU_PLUGIN_INLINE_STORE_U64,
                        carry_dest_u64, (uint64_t)(uintptr_t)dest);
                } else {
                    qemu_plugin_register_vcpu_insn_exec_inline_per_vcpu(
                        p->insn, QEMU_PLUGIN_INLINE_STORE_U64,
                        carry_rule_u64, 0);
                }
            }
        }
        i = j;
    }

    for (size_t i = 0; i < n; i++) {
        g_free(plans[i].text);
    }
    g_free(plans);
    (void)udata;
}

static void json_escape(FILE *f, const char *s)
{
    if (!s) {
        fputs("\"\"", f);
        return;
    }
    fputc('"', f);
    for (const unsigned char *p = (const unsigned char *)s; *p; p++) {
        switch (*p) {
        case '"': fputs("\\\"", f); break;
        case '\\': fputs("\\\\", f); break;
        case '\n': fputs("\\n", f); break;
        case '\r': fputs("\\r", f); break;
        case '\t': fputs("\\t", f); break;
        default:
            if (*p < 0x20) {
                fprintf(f, "\\u%04x", *p);
            } else {
                fputc(*p, f);
            }
        }
    }
    fputc('"', f);
}

static const char *bound_name(void)
{
    switch (bound) {
    case BOUND_MAX: return "max";
    case BOUND_MID: return "mid";
    default: return "min";
    }
}

static void write_json_report(uint64_t total, uint64_t tmin, uint64_t tmax,
                              uint64_t insns, double time_ns)
{
    FILE *f = fopen(out_path, "w");

    if (!f) {
        fprintf(stderr, "cyclemodel: cannot write %s\n", out_path);
        return;
    }
    fprintf(f, "{\n");
    fprintf(f, "  \"schema\": \"cyclemodel.report.v1\",\n");
    fprintf(f, "  \"schema_version\": 1,\n");
    fprintf(f, "  \"model\": {\n");
    fprintf(f, "    \"path\": ");
    json_escape(f, model_path ? model_path : "");
    fprintf(f, ",\n    \"core\": ");
    json_escape(f, model_core ? model_core : "");
    fprintf(f, ",\n    \"hz\": %" PRIu64 ",\n", hz);
    fprintf(f, "    \"default_cycles\": %" PRIu64 ",\n", default_cycles);
    fprintf(f, "    \"bound\": ");
    json_escape(f, bound_name());
    fprintf(f, ",\n    \"rule_count\": %u,\n", rules->len);
    fprintf(f, "    \"pair_count\": %u,\n", pairs->len);
    fprintf(f, "    \"fetch\": {\"enabled\": %s, \"width_bits\": %u, "
            "\"buffer_bytes\": %u, \"overlap_exec\": %s, "
            "\"branch_flushes\": %s, \"base_latency\": %u, "
            "\"bus_width_bits\": %u, \"branch_overlaps_data\": %s},\n",
            fetch_cfg.enabled ? "true" : "false",
            fetch_cfg.width_bits, fetch_cfg.buffer_bytes,
            fetch_cfg.overlap_exec ? "true" : "false",
            fetch_cfg.branch_flushes ? "true" : "false",
            fetch_cfg.base_latency, fetch_cfg.bus_width_bits,
            fetch_cfg.branch_overlaps_data ? "true" : "false");
    fprintf(f, "    \"params\": [");
    for (guint i = 0; i < params->len; i++) {
        const Param *p = &g_array_index(params, Param, i);
        fprintf(f, "%s{\"name\": ", i ? ", " : "");
        json_escape(f, p->name);
        fprintf(f, ", \"min\": %" PRId64 ", \"max\": %" PRId64
                ", \"kind\": \"%s\", \"assumed\": %s",
                p->lo, p->hi, p->is_conflict ? "conflict" : "range",
                p->assumed ? "true" : "false");
        if (p->has_doc) {
            fprintf(f, ", \"documented_cycles\": {\"min\": %" PRId64
                    ", \"max\": %" PRId64 "}", p->doc_lo, p->doc_hi);
        }
        if (p->has_cal) {
            fprintf(f, ", \"calibrated_cycles\": {\"min\": %" PRId64
                    ", \"max\": %" PRId64 "}", p->cal_lo, p->cal_hi);
        }
        fprintf(f, "}");
    }
    fprintf(f, "]\n  },\n");

    fprintf(f, "  \"totals\": {\n");
    fprintf(f, "    \"cycles\": %" PRIu64 ",\n", total);
    fprintf(f, "    \"cycles_driven\": %" PRIu64 ",\n", total);
    fprintf(f, "    \"cycles_min\": %" PRIu64 ",\n", tmin);
    fprintf(f, "    \"cycles_max\": %" PRIu64 ",\n", tmax);
    fprintf(f, "    \"spread\": %" PRId64 ",\n",
            (int64_t)tmax - (int64_t)tmin);
    fprintf(f, "    \"insns\": %" PRIu64 ",\n", insns);
    fprintf(f, "    \"time_ns\": %.0f\n", time_ns);
    fprintf(f, "  },\n");

    fprintf(f, "  \"windows\": [\n");
    for (guint i = 0; i < windows->len; i++) {
        const Window *w = &g_array_index(windows, Window, i);
        uint64_t c = qemu_plugin_u64_sum(w->cycles);
        uint64_t cmn, cmx;
        if (!has_range_params) {
            cmn = cmx = c;
        } else if (bound == BOUND_MID) {
            cmn = qemu_plugin_u64_sum(w->cycles_min);
            cmx = qemu_plugin_u64_sum(w->cycles_max);
        } else {
            uint64_t sp = qemu_plugin_u64_sum(w->spread);
            if (bound == BOUND_MIN) {
                cmn = c;
                cmx = c + sp;
            } else {
                cmx = c;
                cmn = c >= sp ? c - sp : 0;
            }
        }
        uint64_t wi = qemu_plugin_u64_sum(w->insns);
        fprintf(f, "    {\"start\": \"0x%" PRIx64 "\", \"stop\": \"0x%" PRIx64
                "\", \"cycles\": %" PRIu64 ", \"cycles_driven\": %" PRIu64
                ", \"cycles_min\": %" PRIu64 ", \"cycles_max\": %" PRIu64
                ", \"spread\": %" PRId64 ", \"insns\": %" PRIu64 "}%s\n",
                w->start, w->stop, c, c, cmn, cmx,
                (int64_t)cmx - (int64_t)cmn, wi,
                i + 1 < windows->len ? "," : "");
    }
    fprintf(f, "  ],\n");

    fprintf(f, "  \"rules\": [\n");
    for (guint i = 0; i < rules->len; i++) {
        const Rule *r = g_ptr_array_index(rules, i);
        uint64_t hits = qemu_plugin_u64_sum(r->hits);
        uint64_t cd = qemu_plugin_u64_sum(r->cycles_driven);
        uint64_t cmn, cmx;
        if (!has_range_params) {
            cmn = cmx = cd;
        } else if (bound == BOUND_MID) {
            cmn = qemu_plugin_u64_sum(r->cycles_min);
            cmx = qemu_plugin_u64_sum(r->cycles_max);
        } else {
            uint64_t sp = qemu_plugin_u64_sum(r->spread);
            if (bound == BOUND_MIN) {
                cmn = cd;
                cmx = cd + sp;
            } else {
                cmx = cd;
                cmn = cd >= sp ? cd - sp : 0;
            }
        }
        fprintf(f, "    {\"name\": ");
        json_escape(f, r->name);
        fprintf(f, ", \"hits\": %" PRIu64 ", \"cycles\": %" PRIu64
                ", \"cycles_driven\": %" PRIu64 ", \"cycles_min\": %" PRIu64
                ", \"cycles_max\": %" PRIu64 ", \"spread\": %" PRId64 "},\n",
                hits, cd, cd, cmn, cmx, (int64_t)cmx - (int64_t)cmn);
    }
    {
        uint64_t hits = qemu_plugin_u64_sum(default_hits);
        uint64_t cd = qemu_plugin_u64_sum(default_cycles_driven);
        uint64_t cmn, cmx;
        if (!has_range_params) {
            cmn = cmx = cd;
        } else if (bound == BOUND_MID) {
            cmn = qemu_plugin_u64_sum(default_cycles_min);
            cmx = qemu_plugin_u64_sum(default_cycles_max);
        } else {
            uint64_t sp = qemu_plugin_u64_sum(default_spread);
            if (bound == BOUND_MIN) {
                cmn = cd;
                cmx = cd + sp;
            } else {
                cmx = cd;
                cmn = cd >= sp ? cd - sp : 0;
            }
        }
        fprintf(f, "    {\"name\": \"<default>\", \"hits\": %" PRIu64
                ", \"cycles\": %" PRIu64 ", \"cycles_driven\": %" PRIu64
                ", \"cycles_min\": %" PRIu64 ", \"cycles_max\": %" PRIu64
                ", \"spread\": %" PRId64 "}\n",
                hits, cd, cd, cmn, cmx, (int64_t)cmx - (int64_t)cmn);
    }
    fprintf(f, "  ],\n");

    fprintf(f, "  \"params\": [\n");
    for (guint i = 0; i < params->len; i++) {
        const Param *p = &g_array_index(params, Param, i);
        uint64_t spread = p->spread_sb ?
            qemu_plugin_u64_sum(p->spread) : 0;
        fprintf(f, "    {\"name\": ");
        json_escape(f, p->name);
        fprintf(f, ", \"min\": %" PRId64 ", \"max\": %" PRId64
                ", \"spread_cycles\": %" PRId64
                ", \"kind\": \"%s\", \"assumed\": %s",
                p->lo, p->hi, (int64_t)spread,
                p->is_conflict ? "conflict" : "range",
                p->assumed ? "true" : "false");
        if (p->has_doc) {
            fprintf(f, ", \"documented_cycles\": {\"min\": %" PRId64
                    ", \"max\": %" PRId64 "}", p->doc_lo, p->doc_hi);
        }
        if (p->has_cal) {
            fprintf(f, ", \"calibrated_cycles\": {\"min\": %" PRId64
                    ", \"max\": %" PRId64 "}", p->cal_lo, p->cal_hi);
        }
        fprintf(f, "}%s\n", i + 1 < params->len ? "," : "");
    }
    fprintf(f, "  ],\n");

    fprintf(f, "  \"markers\": [");
    if (markers) {
        for (guint i = 0; i < markers->len; i++) {
            const MarkerRec *mr = g_ptr_array_index(markers, i);
            fprintf(f, "%s{\"id\": %" PRIu32 ", \"cycle\": %" PRIu64 "}",
                    i ? ", " : "", mr->id, mr->cycle);
        }
    }
    fprintf(f, "],\n");

    fprintf(f, "  \"unmatched_mnemonics\": [");
    {
        GList *keys = g_hash_table_get_keys(unmatched);
        keys = g_list_sort(keys, (GCompareFunc)g_strcmp0);
        guint k = 0;
        for (GList *l = keys; l; l = l->next, k++) {
            if (k) {
                fprintf(f, ", ");
            }
            json_escape(f, (const char *)l->data);
        }
        g_list_free(keys);
    }
    fprintf(f, "]\n");
    fprintf(f, "}\n");
    fclose(f);
}

static void plugin_exit(void *udata)
{
    uint64_t total = cur_cycles();
    uint64_t tmin, tmax;
    if (!has_range_params) {
        tmin = tmax = total;
    } else if (bound == BOUND_MID) {
        tmin = qemu_plugin_u64_sum(cycles_min_u64);
        tmax = qemu_plugin_u64_sum(cycles_max_u64);
    } else {
        uint64_t sp = qemu_plugin_u64_sum(spread_u64);
        if (bound == BOUND_MIN) {
            tmin = total;
            tmax = total + sp;
        } else {
            tmax = total;
            tmin = total >= sp ? total - sp : 0;
        }
    }
    uint64_t insns = qemu_plugin_u64_sum(insns_u64);
    double time_ns = (double)total * 1e9 / (double)hz;
    g_autofree gchar *s = g_strdup_printf(
        "CYCLES total=%" PRIu64 " insns=%" PRIu64 " time_ns=%.0f"
        " cycles_min=%" PRIu64 " cycles_max=%" PRIu64
        " cycles_driven=%" PRIu64 "\n",
        total, insns, time_ns, tmin, tmax, total);
    qemu_plugin_outs(s);
    if (rp_mode) {
        g_autofree gchar *rs = g_strdup_printf(
            "RP syncs=%" PRIu64 " delay_cycles=%" PRIu64 "\n",
            rp_sync_count, rp_delay_total);
        qemu_plugin_outs(rs);
    }

    if (report) {
        for (guint i = 0; i < rules->len; i++) {
            const Rule *r = g_ptr_array_index(rules, i);
            g_autofree gchar *l = g_strdup_printf(
                "RULE %s %" PRIu64 "\n", r->name,
                qemu_plugin_u64_sum(r->hits));
            qemu_plugin_outs(l);
        }
        g_autofree gchar *l = g_strdup_printf(
            "RULE <default> %" PRIu64 "\n",
            qemu_plugin_u64_sum(default_hits));
        qemu_plugin_outs(l);

        GHashTableIter it;
        gpointer k;
        g_hash_table_iter_init(&it, unmatched);
        while (g_hash_table_iter_next(&it, &k, NULL)) {
            g_autofree gchar *u = g_strdup_printf("UNMATCHED %s\n", (char *)k);
            qemu_plugin_outs(u);
        }
    }
    if (out_path) {
        write_json_report(total, tmin, tmax, insns, time_ns);
    }
#ifdef HAVE_SILKIT
    if (silkit_bridge) {
        SilKitTx tx;

        memset(&tx, 0, sizeof(tx));
        tx.version = SILKIT_WIRE_VERSION;
        tx.flags = SILKIT_TX_END;
        tx.seq = ++io_seq;
        tx.cycle = cur_cycles();
        tx.ns = cycle_to_ns(tx.cycle);
        tx.hz = hz;
        silkit_bridge_publish(silkit_bridge, &tx);
        /*
         * The response to END is sent after the model processed every earlier
         * transaction, so waiting for it drains the pipeline before shutdown.
         */
        if (silkit_bridge_wait(silkit_bridge, tx.seq, 3000) != 0) {
            fprintf(stderr, "cyclemodel: SIL Kit end-of-run response timed out\n");
        }
        silkit_bridge_destroy(silkit_bridge);
        silkit_bridge = NULL;
    }
#endif
    (void)udata;
}

static uint64_t parse_scaled(const char *s)
{
    char *end = NULL;
    uint64_t v = g_ascii_strtoull(s, &end, 0);

    if (end && *end) {
        switch (g_ascii_tolower(*end)) {
        case 'k': v *= 1000ULL; break;
        case 'm': v *= 1000000ULL; break;
        case 'g': v *= 1000000000ULL; break;
        }
    }
    return v;
}

/* ---- timing file loader ---- */

static const Rule *rule_by_name(const char *name)
{
    for (guint i = 0; i < rules->len; i++) {
        const Rule *r = g_ptr_array_index(rules, i);
        if (!strcmp(r->name, name)) {
            return r;
        }
    }
    return NULL;
}

static bool resolve_pairs(const char *path)
{
    for (guint i = 0; i < pairs->len; i++) {
        Pair *p = g_ptr_array_index(pairs, i);
        pairs_need_text |= p->independent || p->dependent;
        for (int side = 0; side < 2; side++) {
            GPtrArray *names = side ? p->next_names : p->prev_names;
            GPtrArray *out = side ? p->next : p->prev;
            for (guint k = 0; k < names->len; k++) {
                const char *name = g_ptr_array_index(names, k);
                const Rule *r;
                if (!strcmp(name, "*")) {
                    if (side) {
                        p->any_next = true;
                        pairs_any_next = true;
                        continue;
                    }
                    fprintf(stderr, "cyclemodel: %s: pair '%s': wildcard only supported in next\n",
                            path, p->name);
                    return false;
                }
                r = rule_by_name(name);
                if (!r) {
                    fprintf(stderr, "cyclemodel: %s: pair '%s' refers to unknown rule '%s'\n",
                            path, p->name, name);
                    return false;
                }
                if (side) {
                    ((Rule *)r)->in_pair_next = true;
                } else {
                    ((Rule *)r)->in_pair_prev = true;
                }
                g_ptr_array_add(out, (gpointer)r);
            }
        }
    }
    return true;
}

static gint cmp_int(gconstpointer a, gconstpointer b)
{
    int ia = *(const int *)a, ib = *(const int *)b;
    return (ia > ib) - (ia < ib);
}

static void collect_param_idxs(const Node *n, bool *seen, GArray *out)
{
    if (!n || n->op == 'c' || n->op == 'n') {
        return;
    }
    if (n->op == 'p') {
        int idx = (int)n->val;
        if (idx >= 0 && idx < (int)params->len && !seen[idx]) {
            seen[idx] = true;
            g_array_append_val(out, idx);
        }
        return;
    }
    collect_param_idxs(n->l, seen, out);
    collect_param_idxs(n->r, seen, out);
}

static bool prepare_rules(void)
{
    guint np = params->len;

    if (np > 64) {
        fprintf(stderr, "cyclemodel: at most 64 range parameters are supported\n");
        return false;
    }
    for (guint i = 0; i < rules->len; i++) {
        Rule *r = g_ptr_array_index(rules, i);
        bool *seen = g_new0(bool, np ? np : 1);

        r->cycle_params = g_array_new(FALSE, TRUE, sizeof(int));
        r->taken_params = g_array_new(FALSE, TRUE, sizeof(int));
        collect_param_idxs(r->cycles, seen, r->cycle_params);
        memset(seen, 0, np ? np : 1);
        collect_param_idxs(r->taken_expr, seen, r->taken_params);
        g_array_sort(r->cycle_params, cmp_int);
        g_array_sort(r->taken_params, cmp_int);
        g_free(seen);
        has_branch_rules |= r->branch;
    }
    return true;
}

static bool load_model(const char *path)
{
    g_autofree gchar *content = NULL;
    g_auto(GStrv) lines = NULL;
    Rule *cur = NULL;
    Pair *cur_pair = NULL;

    if (!g_file_get_contents(path, &content, NULL, NULL)) {
        fprintf(stderr, "cyclemodel: cannot read model %s\n", path);
        return false;
    }
    g_free(model_path);
    model_path = g_strdup(path);
    lines = g_strsplit(content, "\n", -1);

    for (int ln = 0; lines[ln]; ln++) {
        g_autofree gchar *line = NULL;
        char *hash;
        char *kw, *rest;

        if (g_str_has_prefix(lines[ln], "# core:")) {
            g_free(model_core);
            model_core = g_strstrip(g_strdup(lines[ln] + strlen("# core:")));
        }
        line = g_strdup(lines[ln]);
        hash = strchr(line, '#');
        if (hash) {
            *hash = '\0';
        }
        g_strstrip(line);
        if (!*line) {
            continue;
        }
        kw = line;
        rest = line + strcspn(line, " \t");
        if (*rest) {
            *rest++ = '\0';
            while (isspace((unsigned char)*rest)) {
                rest++;
            }
        }

        if (!strcmp(kw, "hz")) {
            if (!hz_from_cli) {
                hz = parse_scaled(rest);
            }
        } else if (!strcmp(kw, "default")) {
            default_cycles = g_ascii_strtoull(rest, NULL, 0);
        } else if (!strcmp(kw, "fetch")) {
            unsigned fw, fb, fo, ffl, fl, bw, bo = 0;
            int nf = sscanf(rest, "%u %u %u %u %u %u %u",
                            &fw, &fb, &fo, &ffl, &fl, &bw, &bo);
            if ((nf != 6 && nf != 7) || fw == 0 || fw % 8 != 0) {
                goto bad;
            }
            fetch_cfg.enabled = true;
            fetch_cfg.width_bits = fw;
            fetch_cfg.buffer_bytes = fb;
            fetch_cfg.overlap_exec = fo != 0;
            fetch_cfg.branch_flushes = ffl != 0;
            fetch_cfg.base_latency = fl;
            fetch_cfg.bus_width_bits = bw ? bw : fw;
            fetch_cfg.branch_overlaps_data = bo != 0;
        } else if (!strcmp(kw, "wait")) {
            WaitRegion r;
            unsigned wb = 32, pf = 0;
            int n = sscanf(rest, "%" SCNi64 " %" SCNi64 " %u %u %u %u",
                           (int64_t *)&r.base, (int64_t *)&r.size,
                           &r.fetch_ws, &r.data_ws, &wb, &pf);
            if (n != 4 && n != 6) {
                goto bad;
            }
            r.width_bits = wb ? wb : 32;
            r.prefetch = pf != 0;
            g_array_append_val(regions, r);
        } else if (!strcmp(kw, "param")) {
            char name[64];
            Param pm;
            memset(&pm, 0, sizeof(pm));
            if (sscanf(rest, "%63s %" SCNi64 " %" SCNi64, name, &pm.lo, &pm.hi) != 3 ||
                pm.lo > pm.hi) {
                goto bad;
            }
            pm.name = g_strdup(name);
            pm.spread_sb = NULL;
            g_array_append_val(params, pm);
        } else if (!strcmp(kw, "param_meta")) {
            char name[64], kind[16];
            int64_t dl, dh, cl, ch;
            int assumed, has_doc, has_cal;
            if (params->len == 0 ||
                sscanf(rest, "%63s %15s %" SCNi64 " %" SCNi64 " %" SCNi64
                       " %" SCNi64 " %d %d %d",
                       name, kind, &dl, &dh, &cl, &ch,
                       &assumed, &has_doc, &has_cal) != 9) {
                goto bad;
            }
            Param *pm = &g_array_index(params, Param, params->len - 1);
            if (strcmp(pm->name, name)) {
                goto bad;
            }
            pm->is_conflict = !strcmp(kind, "conflict");
            pm->assumed = assumed != 0;
            pm->has_doc = has_doc != 0;
            pm->has_cal = has_cal != 0;
            pm->doc_lo = dl;
            pm->doc_hi = dh;
            pm->cal_lo = cl;
            pm->cal_hi = ch;
        } else if (!strcmp(kw, "pair")) {
            cur_pair = g_new0(Pair, 1);
            cur_pair->name = g_strdup(rest);
            cur_pair->prev_names = g_ptr_array_new();
            cur_pair->next_names = g_ptr_array_new();
            cur_pair->prev = g_ptr_array_new();
            cur_pair->next = g_ptr_array_new();
        } else if (cur_pair && (!strcmp(kw, "prev") || !strcmp(kw, "next"))) {
            g_auto(GStrv) names = g_strsplit_set(rest, " \t", -1);
            for (int k = 0; names[k]; k++) {
                if (*names[k]) {
                    g_ptr_array_add(!strcmp(kw, "prev") ? cur_pair->prev_names
                                                        : cur_pair->next_names,
                                    g_strdup(names[k]));
                }
            }
        } else if (cur_pair && !strcmp(kw, "discount")) {
            cur_pair->discount = g_ascii_strtoull(rest, NULL, 0);
        } else if (cur_pair && !strcmp(kw, "penalty")) {
            cur_pair->penalty = g_ascii_strtoull(rest, NULL, 0);
        } else if (cur_pair && !strcmp(kw, "independent")) {
            cur_pair->independent = true;
        } else if (cur_pair && !strcmp(kw, "dependent")) {
            cur_pair->dependent = true;
        } else if (cur_pair && !strcmp(kw, "on_prev")) {
            cur_pair->on_prev = true;
        } else if (!strcmp(kw, "rule")) {
            cur = g_new0(Rule, 1);
            cur->name = g_strdup(rest);
            cur->mv = g_array_new(FALSE, TRUE, sizeof(MV));
            cur->cycles = mk('c', default_cycles, NULL, NULL);
        } else if (!strcmp(kw, "end")) {
            if (cur_pair) {
                g_ptr_array_add(pairs, cur_pair);
                cur_pair = NULL;
            } else if (cur) {
                g_ptr_array_add(rules, cur);
                cur = NULL;
            } else {
                goto bad;
            }
        } else if (cur && !strcmp(kw, "mv")) {
            int64_t a, b;
            MV m;
            if (sscanf(rest, "%" SCNi64 " %" SCNi64, &a, &b) != 2) {
                goto bad;
            }
            m.mask = (uint32_t)a;
            m.value = (uint32_t)b;
            g_array_append_val(cur->mv, m);
        } else if (cur && !strcmp(kw, "mn")) {
            GError *err = NULL;
            cur->mn = g_regex_new(rest, 0, 0, &err);
            if (!cur->mn) {
                fprintf(stderr, "cyclemodel: bad regex '%s': %s\n", rest, err->message);
                return false;
            }
        } else if (cur && !strcmp(kw, "tx")) {
            GError *err = NULL;
            cur->tx = g_regex_new(rest, 0, 0, &err);
            if (!cur->tx) {
                fprintf(stderr, "cyclemodel: bad regex '%s': %s\n", rest, err->message);
                return false;
            }
        } else if (cur && !strcmp(kw, "cycles")) {
            Parser ps = { rest, false };
            Node *e = parse_expr(&ps, 0);
            skip_ws(&ps);
            if (ps.err || *ps.p) {
                goto bad;
            }
            cur->cycles = e;
        } else if (cur && !strcmp(kw, "n")) {
            char what[8];
            if (!strcmp(rest, "last")) {
                cur->nk = N_LAST;
            } else if (!strcmp(rest, "reglist")) {
                cur->nk = N_REGLIST;
            } else if (sscanf(rest, "%7s %d %d", what, &cur->lsb, &cur->width) == 3 &&
                       (!strcmp(what, "imm") || !strcmp(what, "reg")) &&
                       cur->width > 0 && cur->width < 32) {
                cur->nk = !strcmp(what, "imm") ? N_IMM : N_REG;
            } else {
                goto bad;
            }
        } else if (cur && !strcmp(kw, "branch")) {
            Parser ps = { rest, false };
            cur->branch = true;
            cur->taken_expr = parse_expr(&ps, 0);
            skip_ws(&ps);
            if (ps.err || *ps.p) {
                goto bad;
            }
        } else if (cur && !strcmp(kw, "mem")) {
            cur->mem = true;
        } else if (cur && !strcmp(kw, "redirect")) {
            cur->redirect = true;
        } else {
            goto bad;
        }
        continue;
    bad:
        fprintf(stderr, "cyclemodel: %s:%d: cannot parse '%s'\n", path, ln + 1, lines[ln]);
        return false;
    }
    if (cur || cur_pair) {
        return false;
    }
    return resolve_pairs(path) && prepare_rules();
}

QEMU_PLUGIN_EXPORT int qemu_plugin_install(qemu_plugin_id_t id,
                                           const qemu_info_t *info,
                                           int argc, char **argv)
{
    const char *model = NULL;
    GArray *cli_regions = g_array_new(FALSE, TRUE, sizeof(WaitRegion));

    rules = g_ptr_array_new();
    pairs = g_ptr_array_new();
    params = g_array_new(FALSE, TRUE, sizeof(Param));
    regions = g_array_new(FALSE, TRUE, sizeof(WaitRegion));
    windows = g_array_new(FALSE, TRUE, sizeof(Window));
#ifdef HAVE_SILKIT
    io_regions = g_array_new(FALSE, TRUE, sizeof(WaitRegion));
#endif
    regs_by_index = g_ptr_array_new();
    regs_by_name = g_hash_table_new(g_str_hash, g_str_equal);
    g_mutex_init(&time_lock);
    g_mutex_init(&regs_lock);
    last_update_ns = 0;
    shutdown_requested_fn = resolve_shutdown_fn();

    for (int i = 0; i < argc; i++) {
        g_auto(GStrv) kv = g_strsplit(argv[i], "=", 2);

        if (!g_strcmp0(kv[0], "model") && kv[1]) {
            model = g_strdup(kv[1]);
        } else if (!g_strcmp0(kv[0], "hz") && kv[1]) {
            hz = parse_scaled(kv[1]);
            hz_from_cli = true;
        } else if (!g_strcmp0(kv[0], "quantum") && kv[1]) {
            quantum = g_ascii_strtoull(kv[1], NULL, 0);
        } else if (!g_strcmp0(kv[0], "marker") && kv[1]) {
            marker_addr = g_ascii_strtoull(kv[1], NULL, 0);
        } else if (!g_strcmp0(kv[0], "timectl") && kv[1]) {
            timectl = !g_strcmp0(kv[1], "on");
        } else if (!g_strcmp0(kv[0], "rp") && kv[1]) {
            rp_mode = !g_strcmp0(kv[1], "on") || !g_strcmp0(kv[1], "1");
        } else if (!g_strcmp0(kv[0], "bound") && kv[1]) {
            if (!g_strcmp0(kv[1], "min")) {
                bound = BOUND_MIN;
            } else if (!g_strcmp0(kv[1], "mid")) {
                bound = BOUND_MID;
            } else if (!g_strcmp0(kv[1], "max")) {
                bound = BOUND_MAX;
            } else {
                fprintf(stderr, "bound=min|mid|max expected\n");
                return -1;
            }
        } else if (!g_strcmp0(kv[0], "trace") && kv[1]) {
            trace = !g_strcmp0(kv[1], "on");
        } else if (!g_strcmp0(kv[0], "report") && kv[1]) {
            report = !g_strcmp0(kv[1], "on");
        } else if (!g_strcmp0(kv[0], "out") && kv[1]) {
            out_path = g_strdup(kv[1]);
        } else if (!g_strcmp0(kv[0], "window") && kv[1]) {
            g_auto(GStrv) f = g_strsplit(kv[1], ":", 2);
            Window w;
            if (g_strv_length(f) != 2) {
                fprintf(stderr, "window=<start>:<stop> expected\n");
                return -1;
            }
            memset(&w, 0, sizeof(w));
            w.start = g_ascii_strtoull(f[0], NULL, 0);
            w.stop = g_ascii_strtoull(f[1], NULL, 0);
            if (w.stop <= w.start) {
                fprintf(stderr, "window=<start>:<stop> needs stop > start\n");
                return -1;
            }
            g_array_append_val(windows, w);
        } else if (!g_strcmp0(kv[0], "silkit") && kv[1]) {
            silkit_name = g_strdup(kv[1]);
        } else if (!g_strcmp0(kv[0], "silkit-uri") && kv[1]) {
            silkit_uri = g_strdup(kv[1]);
        } else if (!g_strcmp0(kv[0], "silkit-topic") && kv[1]) {
            silkit_prefix = g_strdup(kv[1]);
        } else if (!g_strcmp0(kv[0], "silkit-log") && kv[1]) {
            silkit_log = g_strdup(kv[1]);
        } else if (!g_strcmp0(kv[0], "io") && kv[1]) {
#ifdef HAVE_SILKIT
            g_auto(GStrv) f = g_strsplit(kv[1], ":", 2);
            WaitRegion r;
            if (g_strv_length(f) != 2) {
                fprintf(stderr, "io=<base>:<size> expected\n");
                return -1;
            }
            r.base = g_ascii_strtoull(f[0], NULL, 0);
            r.size = g_ascii_strtoull(f[1], NULL, 0);
            r.fetch_ws = 0;
            r.data_ws = 0;
            r.width_bits = 32;
            r.prefetch = false;
            g_array_append_val(io_regions, r);
#else
            fprintf(stderr, "cyclemodel: built without SIL Kit support\n");
            return -1;
#endif
        } else if (!g_strcmp0(kv[0], "wait") && kv[1]) {
            g_auto(GStrv) f = g_strsplit(kv[1], ":", 4);
            WaitRegion r;
            if (g_strv_length(f) != 4) {
                fprintf(stderr, "wait=<base>:<size>:<fetch>:<data> expected\n");
                return -1;
            }
            r.base = g_ascii_strtoull(f[0], NULL, 0);
            r.size = g_ascii_strtoull(f[1], NULL, 0);
            r.fetch_ws = g_ascii_strtoull(f[2], NULL, 0);
            r.data_ws = g_ascii_strtoull(f[3], NULL, 0);
            r.width_bits = 32;
            r.prefetch = false;
            g_array_append_val(cli_regions, r);
        } else {
            fprintf(stderr, "cyclemodel: bad option %s\n", argv[i]);
            return -1;
        }
    }

    if (!model) {
        fprintf(stderr, "cyclemodel: model=<file.tm> is required\n");
        return -1;
    }
    track_rules = report || out_path != NULL;
    if (!load_model(model)) {
        return -1;
    }
    has_range_params = false;
    for (guint i = 0; i < params->len; i++) {
        Param *p = &g_array_index(params, Param, i);
        if (p->lo != p->hi) {
            has_range_params = true;
        }
    }
    track_min = has_range_params && bound == BOUND_MID;
    track_max = has_range_params && bound == BOUND_MID;
    track_spread = has_range_params && bound != BOUND_MID;
    /* Command-line regions are searched first, so they override the model's. */
    g_array_prepend_vals(regions, cli_regions->data, cli_regions->len);
    any_data_wait = false;
    for (guint i = 0; i < regions->len; i++) {
        WaitRegion *r = &g_array_index(regions, WaitRegion, i);
        if (r->data_ws) {
            any_data_wait = true;
        }
    }
#ifdef HAVE_SILKIT
    if (silkit_name) {
        if (!silkit_uri) {
            silkit_uri = g_strdup("silkit://localhost:8501");
        }
        if (!silkit_prefix) {
            silkit_prefix = g_strdup("cyclemodel");
        }
        silkit_bridge = silkit_bridge_create(silkit_name, silkit_uri,
                                             silkit_prefix, silkit_log);
        if (!silkit_bridge) {
            fprintf(stderr, "cyclemodel: cannot create SIL Kit participant '%s'\n",
                    silkit_name);
            return -1;
        }
    }
#else
    if (silkit_name || silkit_uri || silkit_prefix || silkit_log) {
        fprintf(stderr, "cyclemodel: built without SIL Kit support\n");
        return -1;
    }
#endif

    vcpus = qemu_plugin_scoreboard_new(sizeof(vCPUState));
    cycles_u64 = qemu_plugin_scoreboard_u64_in_struct(vcpus, vCPUState, cycles);
    cycles_min_u64 = qemu_plugin_scoreboard_u64_in_struct(vcpus, vCPUState, cycles_min);
    cycles_max_u64 = qemu_plugin_scoreboard_u64_in_struct(vcpus, vCPUState, cycles_max);
    spread_u64 = qemu_plugin_scoreboard_u64_in_struct(vcpus, vCPUState, spread);
    insns_u64 = qemu_plugin_scoreboard_u64_in_struct(vcpus, vCPUState, insns);
    sync_u64 = qemu_plugin_scoreboard_u64_in_struct(vcpus, vCPUState, sync_cycles);
    carry_rule_u64 = qemu_plugin_scoreboard_u64_in_struct(
        vcpus, vCPUState, carry_rule_ptr);
    carry_dest_u64 = qemu_plugin_scoreboard_u64_in_struct(
        vcpus, vCPUState, carry_dest_ptr);
    carry_end_pc_u64 = qemu_plugin_scoreboard_u64_in_struct(
        vcpus, vCPUState, carry_end_pc);
    pending_branch_u64 = qemu_plugin_scoreboard_u64_in_struct(
        vcpus, vCPUState, pending_branch_ptr);

    markers = g_ptr_array_new_with_free_func(g_free);
    unmatched = g_hash_table_new_full(g_str_hash, g_str_equal, g_free, NULL);
    default_stats_sb = qemu_plugin_scoreboard_new(sizeof(RuleStats));
    default_hits = qemu_plugin_scoreboard_u64_in_struct(
        default_stats_sb, RuleStats, hits);
    default_cycles_driven = qemu_plugin_scoreboard_u64_in_struct(
        default_stats_sb, RuleStats, cycles_driven);
    default_cycles_min = qemu_plugin_scoreboard_u64_in_struct(
        default_stats_sb, RuleStats, cycles_min);
    default_cycles_max = qemu_plugin_scoreboard_u64_in_struct(
        default_stats_sb, RuleStats, cycles_max);
    default_spread = qemu_plugin_scoreboard_u64_in_struct(
        default_stats_sb, RuleStats, spread);

    for (guint i = 0; i < rules->len; i++) {
        Rule *r = g_ptr_array_index(rules, i);
        r->stats_sb = qemu_plugin_scoreboard_new(sizeof(RuleStats));
        r->hits = qemu_plugin_scoreboard_u64_in_struct(
            r->stats_sb, RuleStats, hits);
        r->cycles_driven = qemu_plugin_scoreboard_u64_in_struct(
            r->stats_sb, RuleStats, cycles_driven);
        r->cycles_min = qemu_plugin_scoreboard_u64_in_struct(
            r->stats_sb, RuleStats, cycles_min);
        r->cycles_max = qemu_plugin_scoreboard_u64_in_struct(
            r->stats_sb, RuleStats, cycles_max);
        r->spread = qemu_plugin_scoreboard_u64_in_struct(
            r->stats_sb, RuleStats, spread);
    }
    for (guint i = 0; i < params->len; i++) {
        Param *p = &g_array_index(params, Param, i);
        if (track_rules) {
            p->spread_sb = qemu_plugin_scoreboard_new(sizeof(uint64_t));
            p->spread = qemu_plugin_scoreboard_u64(p->spread_sb);
        }
    }
    for (guint i = 0; i < windows->len; i++) {
        Window *w = &g_array_index(windows, Window, i);
        w->sb = qemu_plugin_scoreboard_new(sizeof(WindowState));
        w->cycles = qemu_plugin_scoreboard_u64_in_struct(
            w->sb, WindowState, cycles);
        w->cycles_min = qemu_plugin_scoreboard_u64_in_struct(
            w->sb, WindowState, cycles_min);
        w->cycles_max = qemu_plugin_scoreboard_u64_in_struct(
            w->sb, WindowState, cycles_max);
        w->spread = qemu_plugin_scoreboard_u64_in_struct(
            w->sb, WindowState, spread);
        w->insns = qemu_plugin_scoreboard_u64_in_struct(
            w->sb, WindowState, insns);
    }

    {
        void *reg = resolve_main_symbol("rp_proxy_timing_register");
        void *syn = resolve_main_symbol("rp_proxy_timing_sync");
        if (rp_mode && !reg) {
            fprintf(stderr, "cyclemodel: rp=on requires the QEMU rp_proxy device patch\n");
            return -1;
        }
        if (reg) {
            RpProxyTimingHooks hooks;
            void (*reg_fn)(const RpProxyTimingHooks *);
            memset(&hooks, 0, sizeof(hooks));
            hooks.abi_version = RP_PROXY_HOOKS_ABI;
            hooks.get_cycles = rp_get_cycles;
            hooks.get_hz = rp_get_hz;
            hooks.advance_cycles = rp_advance_cycles;
            memcpy(&reg_fn, &reg, sizeof(reg_fn));
            reg_fn(&hooks);
        }
        if (syn) {
            memcpy(&rp_sync_fn, &syn, sizeof(rp_sync_fn));
        }
    }

    if (timectl) {
        time_handle = qemu_plugin_request_time_control();
        if (!time_handle) {
            fprintf(stderr, "cyclemodel: time control not available\n");
            return -1;
        }
    }

    qemu_plugin_register_vcpu_init_cb(id, vcpu_init, NULL);
    qemu_plugin_register_vcpu_tb_trans_cb(id, vcpu_tb_trans, NULL);
    qemu_plugin_register_vcpu_idle_cb(id, vcpu_idle_cb, NULL);
    qemu_plugin_register_vcpu_resume_cb(id, vcpu_resume_cb, NULL);
    qemu_plugin_register_vcpu_exit_cb(id, vcpu_exit_cb, NULL);
    qemu_plugin_register_atexit_cb(id, plugin_exit, NULL);
    (void)info;
    return 0;
}
