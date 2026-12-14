/* SPDX-License-Identifier: BSD-3-Clause
 * Shared WB THLink message exchange with optional private streaming work while
 * waiting. ROI includes real CPU/cache loops and communication; no shared
 * CLFLUSH. Background is closed-loop and may execute different iteration
 * counts when communication policy changes. It is not a fixed message trace.
 */
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

#define PRIVATE_VA UINT64_C(0x1000000000)
#define SHARED_VA UINT64_C(0x1000010000)
#define BACKGROUND_VA UINT64_C(0x1000100000)
#define BACKGROUND_LINES 4096u
static unsigned background_lines;
static uint64_t background_ops;

static uint64_t value(unsigned round, unsigned index)
{
    return UINT64_C(0xcafe123456780000) ^ ((uint64_t)round << 32) ^
        ((uint64_t)index * UINT64_C(0x0101010101010101));
}

static int background_step(void)
{
    volatile uint64_t *base = (void *)(uintptr_t)BACKGROUND_VA;
    for (unsigned i = 0; i < background_lines; ++i) {
        unsigned line = background_ops % BACKGROUND_LINES;
        uint64_t before = background_ops / BACKGROUND_LINES;
        if (base[line * 8] != before) {
            fprintf(stderr, "THLink_FLIT_SHARED_FAIL background line=%u op=%llu\n",
                    line, (unsigned long long)background_ops);
            return 1;
        }
        base[line * 8] = before + 1;
        ++background_ops;
    }
    return 0;
}

static int wait_word(_Atomic uint64_t *p, uint64_t wanted)
{
    for (unsigned i = 0; i < 10000000; ++i) {
        if (atomic_load_explicit(p, memory_order_acquire) == wanted) return 0;
        if (background_step()) return 1;
        __asm__ volatile("pause" ::: "memory");
    }
    fprintf(stderr, "THLink_FLIT_SHARED_FAIL timeout wanted=%llu\n",
            (unsigned long long)wanted);
    return 1;
}

static void flush_lines(volatile uint64_t *p, unsigned lines)
{
    for (unsigned i = 0; i < lines; ++i)
        __asm__ volatile("clflush (%0)" :: "r"(&p[i * 8]) : "memory");
    __asm__ volatile("mfence" ::: "memory");
}

static inline void work_begin(uint64_t id)
{
    __asm__ volatile(".byte 0x0f,0x04; .word 0x5a" ::
                     "D"(id), "S"(UINT64_C(0)) : "memory");
}

static inline void work_end(uint64_t id)
{
    __asm__ volatile(".byte 0x0f,0x04; .word 0x5b" ::
                     "D"(id), "S"(UINT64_C(0)) : "memory");
}

int main(int argc, char **argv)
{
    if (argc != 7) return 2;
    unsigned host = atoi(argv[1]), rounds = atoi(argv[2]);
    unsigned warmup = atoi(argv[3]), bytes = atoi(argv[4]);
    unsigned padded = atoi(argv[5]);
    background_lines = atoi(argv[6]);
    if (host > 1 || !rounds || rounds > 10000 || bytes < 8 || bytes > 4096 ||
        bytes % 8 || padded > 1 || warmup > 1000 || background_lines > 4096)
        return 2;
    volatile uint64_t *private = (void *)(uintptr_t)PRIVATE_VA;
    unsigned char *base = (void *)(uintptr_t)SHARED_VA;
    _Atomic uint64_t *sequence = (void *)base;
    _Atomic uint64_t *ack = (void *)(base + (padded ? 64 : 8));
    volatile uint64_t *data = (void *)(base + 128);
    _Atomic uint64_t *finished = (void *)(base + 8128);
    for (unsigned i = 0; i < 128; ++i) if (private[i]) return 3;
    for (unsigned i = 0; i < 128; ++i) private[i] = value(host + 100, i);
    flush_lines(private, 16);
    uint64_t roi_background_begin = 0, roi_background_end = 0;
    for (unsigned r = 1; r <= warmup + rounds; ++r) {
        if (r == warmup + 1) {
            roi_background_begin = background_ops;
            work_begin(0);
        }
        if (r > warmup) work_begin(r - warmup);
        if (host == 0) {
            for (unsigned i = 0; i < bytes / 8; ++i) data[i] = value(r, i);
            atomic_store_explicit(sequence, r, memory_order_release);
            if (wait_word(ack, r)) return 4;
        } else {
            if (wait_word(sequence, r)) return 5;
            for (unsigned i = 0; i < bytes / 8; ++i)
                if (data[i] != value(r, i)) {
                    fprintf(stderr, "THLink_FLIT_SHARED_FAIL round=%u index=%u\n", r, i);
                    return 6;
                }
            atomic_store_explicit(ack, r, memory_order_release);
        }
        if (r > warmup) work_end(r - warmup);
    }
    roi_background_end = background_ops;
    work_end(0);
    if (host == 0) atomic_store_explicit(finished, 1, memory_order_release);
    else if (wait_word(finished, 1)) return 8;
    flush_lines(private, 16);
    for (unsigned i = 0; i < 128; ++i)
        if (private[i] != value(host + 100, i)) return 7;
    if (background_lines) {
        volatile uint64_t *bg = (void *)(uintptr_t)BACKGROUND_VA;
        unsigned touched = background_ops < BACKGROUND_LINES ?
            (unsigned)background_ops : BACKGROUND_LINES;
        flush_lines(bg, touched);
        for (unsigned i = 0; i < touched; ++i) {
            uint64_t expected = background_ops / BACKGROUND_LINES +
                (i < background_ops % BACKGROUND_LINES);
            if (bg[i * 8] != expected) return 9;
        }
    }
    printf("THLink_FLIT_SHARED_PASS host=%u rounds=%u warmup=%u payload=%u padded=%u background=%u roi_background_ops=%llu\n",
           host, rounds, warmup, bytes, padded, background_lines,
           (unsigned long long)(roi_background_end - roi_background_begin));
    return 0;
}
