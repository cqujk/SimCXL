/* SPDX-License-Identifier: BSD-3-Clause
 * Application-level message exchange through shared WB THLink memory.
 * No shared-memory CLFLUSH, uncached access or device-side RMW.
 * Timing is delimited by m5 workbegin/workend after warm-up.
 */
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

#define PRIVATE_VA UINT64_C(0x1000000000)
#define SHARED_VA UINT64_C(0x1000010000)
static uint64_t value(unsigned round, unsigned index)
{
    return UINT64_C(0xcafe123456780000) ^ ((uint64_t)round << 32) ^
        ((uint64_t)index * UINT64_C(0x0101010101010101));
}
static int wait_word(_Atomic uint64_t *p, uint64_t wanted)
{
    for (unsigned i = 0; i < 10000000; ++i) {
        if (atomic_load_explicit(p, memory_order_acquire) == wanted) return 0;
        __asm__ volatile("pause" ::: "memory");
    }
    fprintf(stderr, "THLink_SHARED_EXPERIMENT_FAIL timeout wanted=%llu\n",
            (unsigned long long)wanted);
    return 1;
}
static void flush_private(volatile uint64_t *p)
{
    for (unsigned i = 0; i < 128; i += 8)
        __asm__ volatile("clflush (%0)" :: "r"(&p[i]) : "memory");
    __asm__ volatile("mfence" ::: "memory");
}
static inline void work_begin(void)
{
    __asm__ volatile(".byte 0x0f,0x04; .word 0x5a" ::
                     "D"(UINT64_C(0)), "S"(UINT64_C(0)) : "memory");
}
static inline void work_end(void)
{
    __asm__ volatile(".byte 0x0f,0x04; .word 0x5b" ::
                     "D"(UINT64_C(0)), "S"(UINT64_C(0)) : "memory");
}
int main(int argc, char **argv)
{
    if (argc != 6) return 2;
    unsigned host = atoi(argv[1]), rounds = atoi(argv[2]);
    unsigned warmup = atoi(argv[3]), bytes = atoi(argv[4]), padded = atoi(argv[5]);
    if (host > 1 || !rounds || rounds > 10000 || bytes < 8 || bytes > 4096 ||
        bytes % 8 || padded > 1 || warmup > 1000) return 2;
    volatile uint64_t *private = (void *)(uintptr_t)PRIVATE_VA;
    unsigned char *base = (void *)(uintptr_t)SHARED_VA;
    _Atomic uint64_t *sequence = (void *)base;
    _Atomic uint64_t *ack = (void *)(base + (padded ? 64 : 8));
    volatile uint64_t *data = (void *)(base + 128);
    _Atomic uint64_t *finished = (void *)(base + 8128);
    for (unsigned i = 0; i < 128; ++i) if (private[i]) return 3;
    for (unsigned i = 0; i < 128; ++i) private[i] = value(host + 100, i);
    flush_private(private);
    for (unsigned r = 1; r <= warmup + rounds; ++r) {
        if (r == warmup + 1) work_begin();
        if (host == 0) {
            for (unsigned i = 0; i < bytes / 8; ++i) data[i] = value(r, i);
            atomic_store_explicit(sequence, r, memory_order_release);
            if (wait_word(ack, r)) return 4;
        } else {
            if (wait_word(sequence, r)) return 5;
            for (unsigned i = 0; i < bytes / 8; ++i)
                if (data[i] != value(r, i)) {
                    fprintf(stderr, "THLink_SHARED_EXPERIMENT_FAIL round=%u index=%u\n", r, i);
                    return 6;
                }
            atomic_store_explicit(ack, r, memory_order_release);
        }
    }
    work_end();
    /* The consumer must not begin private flush/verification while the
     * producer still waits for the final acknowledgement. A separate control
     * line gates all private maintenance until the producer ended its ROI. */
    if (host == 0) atomic_store_explicit(finished, 1, memory_order_release);
    else if (wait_word(finished, 1)) return 8;
    flush_private(private);
    for (unsigned i = 0; i < 128; ++i)
        if (private[i] != value(host + 100, i)) return 7;
    printf("THLink_SHARED_EXPERIMENT_PASS host=%u rounds=%u warmup=%u payload=%u padded=%u\n",
           host, rounds, warmup, bytes, padded);
    return 0;
}
