/* CPU/cache timing regression: shared WB loads/stores without cache flush.
 * Private-only CLFLUSH verifies backing isolation instead of cache-local values. */
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

#define PRIVATE_VA UINT64_C(0x1000000000)
#define SHARED_VA UINT64_C(0x1000010000)
struct Shared {
    _Alignas(64) _Atomic uint64_t sequence;
    unsigned char pad0[56];
    _Alignas(64) _Atomic uint64_t ack;
    unsigned char pad1[56];
    _Alignas(64) uint64_t data[8];
    _Alignas(64) _Atomic uint64_t pair[2];
    _Alignas(64) _Atomic uint64_t ready;
    _Alignas(64) _Atomic uint64_t done;
    _Alignas(64) _Atomic uint64_t race[2];
    _Alignas(64) _Atomic uint64_t a_ready;
    _Alignas(64) _Atomic uint64_t b_ready;
};
static uint64_t value(unsigned r,unsigned i) {
    return UINT64_C(0xcafe123456780000) ^ ((uint64_t)r<<32) ^
        ((uint64_t)i*UINT64_C(0x0101010101010101));
}
static int wait_word(_Atomic uint64_t *p,uint64_t wanted) {
    for (unsigned i=0;i<10000000;i++) {
        if (atomic_load_explicit(p,memory_order_acquire)==wanted) return 0;
        __asm__ volatile("pause" ::: "memory");
    }
    fprintf(stderr,"CXL_SHARED_SE_FAIL spin timeout wanted=%llu\n",(unsigned long long)wanted);
    return 1;
}
static void flush_private(volatile uint64_t *p) {
    for (unsigned i=0;i<128;i+=8)
        __asm__ volatile("clflush (%0)" :: "r"(&p[i]) : "memory");
    __asm__ volatile("mfence" ::: "memory");
}
int main(int argc,char **argv) {
    if (argc!=3) return 2;
    unsigned host=atoi(argv[1]),rounds=atoi(argv[2]);
    if (host>1 || !rounds || rounds>10000) return 2;
    volatile uint64_t *private=(void *)(uintptr_t)PRIVATE_VA;
    struct Shared *s=(void *)(uintptr_t)SHARED_VA;
    for (unsigned i=0;i<128;i++) if (private[i]) return 3;
    for (unsigned i=0;i<128;i++) private[i]=value(host+100,i);
    flush_private(private);
    // Both hosts read the same clean line before A writes one word. B must
    // lose its S copy, then preserve A's word when writing the other half.
    if (atomic_load(&s->pair[0])) return 8;
    if (host) {
        atomic_store_explicit(&s->ready,1,memory_order_release);
        if (wait_word(&s->pair[0],11)) return 9;
        atomic_store_explicit(&s->pair[1],22,memory_order_release);
        atomic_store_explicit(&s->done,1,memory_order_release);
    } else {
        if (wait_word(&s->ready,1)) return 10;
        atomic_store_explicit(&s->pair[0],11,memory_order_release);
        if (wait_word(&s->done,1) || atomic_load(&s->pair[0])!=11 ||
            atomic_load(&s->pair[1])!=22) return 11;
    }
    // Both caches start with a clean copy. Race two ordinary stores to
    // different words on one line; neither store may erase the other word.
    if (atomic_load(&s->race[host])) return 12;
    _Atomic uint64_t *mine=host ? &s->b_ready : &s->a_ready;
    _Atomic uint64_t *peer=host ? &s->a_ready : &s->b_ready;
    atomic_store_explicit(mine,1,memory_order_release);
    if (wait_word(peer,1)) return 13;
    atomic_store_explicit(&s->race[host],100+host,memory_order_release);
    if (wait_word(&s->race[1-host],101-host) ||
        atomic_load(&s->race[host])!=100+host) return 14;
    for (unsigned r=1;r<=rounds;r++) {
        if (host==0) {
            for (unsigned i=0;i<8;i++) s->data[i]=value(r,i);
            atomic_store_explicit(&s->sequence,r,memory_order_release);
            if (wait_word(&s->ack,r)) return 4;
        } else {
            if (wait_word(&s->sequence,r)) return 5;
            for (unsigned i=0;i<8;i++) if (s->data[i]!=value(r,i)) {
                fprintf(stderr,"CXL_SHARED_SE_FAIL round=%u index=%u got=%llx expected=%llx\n",r,i,
                    (unsigned long long)s->data[i],(unsigned long long)value(r,i));
                return 6;
            }
            atomic_store_explicit(&s->ack,r,memory_order_release);
        }
    }
    flush_private(private);
    for (unsigned i=0;i<128;i++) if (private[i]!=value(host+100,i)) return 7;
    printf("CXL_SHARED_SE_PASS host=%u rounds=%u cache=WB private=isolated\n",host,rounds);
    return 0;
}
