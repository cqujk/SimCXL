/* Four real SE CPUs: contend on one line, then pass another line through
 * A -> B -> C -> D. Only the private isolation check uses CLFLUSH. */
#include <stdint.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>

struct Flag { _Alignas(64) _Atomic uint64_t value; };
struct Shared {
    _Alignas(64) _Atomic uint64_t words[4];
    _Alignas(64) _Atomic uint64_t race[4];
    struct Flag ready[4], done[4], turn[4];
};
static int wait_for(struct Flag *flag, unsigned value)
{
    for (unsigned n = 0; n < 10000000; ++n) {
        if (atomic_load_explicit(&flag->value, memory_order_acquire) == value)
            return 1;
        __asm__ volatile("pause" ::: "memory");
    }
    return 0;
}
static void publish(struct Flag *flag, unsigned value)
{
    atomic_store_explicit(&flag->value, value, memory_order_release);
}
int main(int argc, char **argv)
{
    if (argc != 3) return 2;
    unsigned id = atoi(argv[1]), rounds = atoi(argv[2]);
    if (id >= 4 || !rounds || rounds > 10000) return 2;
    volatile uint64_t *private = (void *)(uintptr_t)0x1000000000ULL;
    struct Shared *s = (void *)(uintptr_t)0x1000010000ULL;
    *private = 100 + id;
    __asm__ volatile("clflush (%0); mfence" :: "r"(private) : "memory");
    __asm__ volatile(".byte 0x0f,0x04; .word 0x5a" :: "D"(0UL), "S"(0UL) : "rax", "memory");
    if (s->race[id] || s->words[id]) return 3;
    publish(&s->ready[id], 1);
    for (unsigned i = 0; i < 4; ++i)
        if (!wait_for(&s->ready[i], 1)) return 4;
    atomic_store_explicit(&s->race[id], id + 10, memory_order_release);
    publish(&s->done[id], 1);
    for (unsigned i = 0; i < 4; ++i)
        if (!wait_for(&s->done[i], 1) || s->race[i] != i + 10) return 5;
    for (unsigned r = 1; r <= rounds; ++r) {
        if (!wait_for(&s->turn[(id + 3) % 4], r - (id == 0))) return 6;
        for (unsigned i = 0; i < 4; ++i)
            if (s->words[i] != r - (i >= id)) return 7;
        atomic_store_explicit(&s->words[id], r, memory_order_release);
        publish(&s->turn[id], r);
    }
    if (!wait_for(&s->turn[3], rounds)) return 8;
    for (unsigned i = 0; i < 4; ++i)
        if (s->words[i] != rounds) return 9;
    __asm__ volatile(".byte 0x0f,0x04; .word 0x5b" :: "D"(0UL), "S"(0UL) : "rax", "memory");
    if (*private != 100 + id) return 10;
    printf("CXL_SHARED_SE_PASS host=%u rounds=%u four-writer-ring\n", id, rounds);
    return 0;
}
