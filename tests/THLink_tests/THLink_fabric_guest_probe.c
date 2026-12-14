/* Small Linux NUMA smoke test for the remote THLink fabric.
 * Only the explicitly bound 64 KiB mapping uses NUMA node 1.  The binary,
 * stack, libc, and 8 MiB cache-eviction buffer stay on the local node.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <inttypes.h>
#include <linux/mempolicy.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <unistd.h>

#define REMOTE_BYTES (64UL * 1024)
#define EVICT_BYTES (8UL * 1024 * 1024)

static int
bind_node(void *address, size_t length, unsigned node)
{
    const unsigned long mask = 1UL << node;
    return syscall(SYS_mbind, address, length, MPOL_BIND, &mask,
                   8 * sizeof(mask), MPOL_MF_STRICT);
}

static int
check_numa_maps(void *address, size_t expected_pages)
{
    FILE *input = fopen("/proc/self/numa_maps", "r");
    char *line = NULL;
    size_t capacity = 0;
    int found = 0;
    if (!input)
        return -1;
    while (getline(&line, &capacity, input) >= 0) {
        char *end;
        uintptr_t start = strtoull(line, &end, 16);
        if (start != (uintptr_t)address)
            continue;
        char *node = strstr(end, " N1=");
        if (!node)
            break;
        unsigned long pages = strtoul(node + 4, NULL, 10);
        if (pages != expected_pages || strstr(end, " N0="))
            break;
        found = 1;
        break;
    }
    free(line);
    fclose(input);
    return found ? 0 : -1;
}

static int
check_placement(void *address, size_t page_size, unsigned host)
{
    const size_t pages = REMOTE_BYTES / page_size;
    void **locations = calloc(pages, sizeof(*locations));
    int *status = calloc(pages, sizeof(*status));
    if (!locations || !status)
        return -1;
    for (size_t i = 0; i < pages; ++i)
        locations[i] = (char *)address + i * page_size;
    long result = syscall(SYS_move_pages, 0, pages, locations, NULL, status, 0);
    const char *method = "move_pages";
    int correct = result == 0;
    if (correct) {
        for (size_t i = 0; i < pages; ++i)
            if (status[i] != 1)
                correct = 0;
    } else {
        /* Kernels may restrict move_pages even for self-query.  The VMA
         * has guard pages, so its exact numa_maps start is unambiguous. */
        method = "numa_maps";
        correct = check_numa_maps(address, pages) == 0;
    }
    free(locations);
    free(status);
    if (!correct) {
        fprintf(stderr, "THLink probe placement is not exclusively NUMA node 1\n");
        return -1;
    }
    printf("SIMBRICKS_THLink_PROBE_PLACEMENT host=%u node=1 pages=%zu method=%s\n",
           host, pages, method);
    return 0;
}

static uint64_t
pattern(unsigned host, unsigned round, size_t word)
{
    return UINT64_C(0x8a39d64216bca507) ^ ((uint64_t)(host + 1) << 48) ^
           ((uint64_t)(round + 1) << 40) ^
           ((uint64_t)word * UINT64_C(0x9e3779b97f4a7c15));
}

int
main(int argc, char **argv)
{
    if (argc != 2 || (strcmp(argv[1], "0") && strcmp(argv[1], "1"))) {
        fprintf(stderr, "usage: %s HOST_ID[0|1]\n", argv[0]);
        return 2;
    }
    const unsigned host = (unsigned)strtoul(argv[1], NULL, 10);
    const size_t page_size = (size_t)sysconf(_SC_PAGESIZE);
    if (!page_size || REMOTE_BYTES % page_size)
        return 2;
    void *guard = mmap(NULL, REMOTE_BYTES + 2 * page_size, PROT_NONE,
                       MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (guard == MAP_FAILED) {
        perror("mmap remote");
        return 1;
    }
    void *remote = (char *)guard + page_size;
    if (mprotect(remote, REMOTE_BYTES, PROT_READ | PROT_WRITE) ||
        bind_node(remote, REMOTE_BYTES, 1)) {
        perror("bind remote node 1");
        return 1;
    }
    void *eviction = mmap(NULL, EVICT_BYTES, PROT_READ | PROT_WRITE,
                          MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (eviction == MAP_FAILED || bind_node(eviction, EVICT_BYTES, 0)) {
        perror("bind local eviction buffer");
        return 1;
    }
    volatile uint64_t *words = remote;
    volatile uint64_t *cold = eviction;
    uint64_t checksum = 0;
    for (unsigned round = 0; round < 2; ++round) {
        for (size_t i = 0; i < REMOTE_BYTES / sizeof(*words); ++i)
            words[i] = pattern(host, round, i);
        /* Evict the remote mapping from this example's 2 MiB LLC using
         * local RAM.  This avoids relying on an extra wire opcode for
         * CLFLUSH.  ROI counters also require real remote reads/writes. */
        for (size_t i = 0; i < EVICT_BYTES / sizeof(*cold); i += 64 / sizeof(*cold))
            cold[i] = i + round;
        __sync_synchronize();
        for (size_t i = 0; i < REMOTE_BYTES / sizeof(*words); ++i) {
            const uint64_t actual = words[i];
            const uint64_t expected = pattern(host, round, i);
            if (actual != expected) {
                fprintf(stderr, "THLink mismatch host=%u round=%u word=%zu got=%016" PRIx64
                        " expected=%016" PRIx64 "\n", host, round, i, actual, expected);
                return 1;
            }
            checksum += actual;
        }
    }
    if (check_placement(remote, page_size, host))
        return 1;
    printf("SIMBRICKS_THLink_PROBE_PASS host=%u bytes=%lu rounds=2 checksum=%016" PRIx64 "\n",
           host, REMOTE_BYTES, checksum);
    munmap(eviction, EVICT_BYTES);
    munmap(guard, REMOTE_BYTES + 2 * page_size);
    return 0;
}
