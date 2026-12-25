/* The trace lives in local RAM. Only the replayed data lives in CXL memory. */
#include <inttypes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

struct Op {
    uint32_t offset;
    uint8_t width, write;
    uint16_t reserved;
};
_Static_assert(sizeof(struct Op) == 8, "trace format");

/* x86 permits unaligned scalar accesses, including across two cache lines. */
typedef uint16_t u16 __attribute__((aligned(1), may_alias));
typedef uint32_t u32 __attribute__((aligned(1), may_alias));
typedef uint64_t u64 __attribute__((aligned(1), may_alias));

int main(int argc, char **argv)
{
    if (argc != 5) return 2;
    unsigned host = atoi(argv[1]);
    unsigned count = atoi(argv[2]);
    size_t span = strtoul(argv[3], NULL, 10);
    FILE *file = fopen(argv[4], "rb");
    struct Op *ops = malloc(sizeof(*ops) * count);
    if (!file || !ops || !count || host > 1 ||
        fread(ops, sizeof(*ops), count, file) != count || fgetc(file) != EOF)
        return 3;
    fclose(file);
    for (unsigned i = 0; i < count; ++i) {
        unsigned w = ops[i].width;
        if (!w || w > 8 || (w & (w-1)) || (size_t)ops[i].offset + w > span ||
            ops[i].write > 1) return 4;
    }
    uint64_t hash = 0;
    unsigned writes = 0;
    const uint64_t pattern = host ? UINT64_C(0x5a5a5a5a5a5a5a5a) :
                                    UINT64_C(0xa5a5a5a5a5a5a5a5);
    __asm__ volatile(".byte 0x0f,0x04; .word 0x5a" :: "D"(0UL), "S"(0UL) : "memory");
    for (unsigned i = 0; i < count; ++i) {
        struct Op op = ops[i];
        void *p = (void *)(uintptr_t)(UINT64_C(0x1000000000) + op.offset);
        if (op.write) {
            ++writes;
            switch (op.width) {
              case 1: *(volatile uint8_t *)p = (uint8_t)pattern; break;
              case 2: *(volatile u16 *)p = (u16)pattern; break;
              case 4: *(volatile u32 *)p = (u32)pattern; break;
              case 8: *(volatile u64 *)p = pattern; break;
            }
        } else {
            uint64_t v = 0;
            switch (op.width) {
              case 1: v = *(volatile uint8_t *)p; break;
              case 2: v = *(volatile u16 *)p; break;
              case 4: v = *(volatile u32 *)p; break;
              case 8: v = *(volatile u64 *)p; break;
            }
            hash = hash * 131 + v;
        }
    }
    __asm__ volatile(".byte 0x0f,0x04; .word 0x5b" :: "D"(0UL), "S"(0UL) : "memory");
    printf("CXL_TRACE_PASS host=%u ops=%u writes=%u hash=%016" PRIx64 "\n",
           host, count, writes, hash);
    return 0;
}
