/* SPDX-License-Identifier: BSD-3-Clause
 * Small CPU-executed memory benchmarks for the static pooled THLink model.
 *
 * STREAM kernels follow John D. McCalpin's Copy/Scale/Add/Triad definitions:
 * https://www.cs.virginia.edu/stream/FTP/Code/stream.c
 * The driver, mapped allocation, scalar volatile accesses, ROI and JSON are
 * customized. This is a STREAM-derived variant, not a standard STREAM score.
 * Pointer rings are lmbench-inspired experiments, not the lat_mem_rd binary.
 */
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <inttypes.h>
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#ifdef USE_M5OPS
#include <gem5/m5ops.h>
#define ROI_BEGIN() m5_work_begin(0, 0)
#define ROI_END() m5_work_end(0, 0)
#else
#define ROI_BEGIN() ((void)0)
#define ROI_END() ((void)0)
#endif

#define PAGE_BYTES UINT64_C(4096)
#define CACHELINE_BYTES UINT64_C(64)
#define MAX_ITERATIONS 64

struct options {
    const char *benchmark;
    const char *pattern;
    uintptr_t base;
    size_t bytes;
    unsigned iterations;
    uint64_t steps, stride, seed;
    int allocate_local;
};

static uint64_t
number(const char *text)
{
    char *end;
    if (!text[0] || text[0] == '-') {
        fprintf(stderr, "invalid nonnegative integer: %s\n", text);
        exit(2);
    }
    errno = 0;
    unsigned long long n = strtoull(text, &end, 0);
    if (errno || *end) {
        fprintf(stderr, "invalid integer: %s\n", text);
        exit(2);
    }
    return (uint64_t)n;
}

static int
usage(const char *name)
{
    fprintf(stderr, "usage: %s --benchmark stream|chase --bytes BYTES "
            "[--base ADDRESS] [--iterations 5] [--steps 8192] "
            "[--pattern stride|random] [--stride 64] [--seed 1] "
            "[--allocate-local]\n", name);
    return 2;
}

static uint64_t
now_ns(void)
{
    struct timespec value;
    if (clock_gettime(CLOCK_MONOTONIC, &value)) {
        perror("clock_gettime");
        exit(1);
    }
    if (value.tv_sec < 0 || value.tv_nsec < 0 || value.tv_nsec >= 1000000000L ||
        (uint64_t)value.tv_sec > (UINT64_MAX - (uint64_t)value.tv_nsec) / 1000000000ULL) {
        fprintf(stderr, "invalid monotonic clock\n");
        exit(1);
    }
    return (uint64_t)value.tv_sec * 1000000000ULL + (uint64_t)value.tv_nsec;
}

static uint64_t
elapsed(uint64_t begin, uint64_t end)
{
    if (end <= begin) {
        fprintf(stderr, "benchmark timer did not advance: begin=%" PRIu64
                " end=%" PRIu64 "\n", begin, end);
        exit(1);
    }
    return end - begin;
}

static uint64_t
random64(uint64_t *state)
{
    /* SplitMix64: deterministic, independent of libc's random implementation. */
    uint64_t z = (*state += UINT64_C(0x9e3779b97f4a7c15));
    z = (z ^ (z >> 30)) * UINT64_C(0xbf58476d1ce4e5b9);
    z = (z ^ (z >> 27)) * UINT64_C(0x94d049bb133111eb);
    return z ^ (z >> 31);
}

static int
stream_benchmark(const struct options *o, void *region)
{
    if (o->bytes % (3 * PAGE_BYTES) || o->iterations < 2 ||
        o->iterations > MAX_ITERATIONS) {
        fprintf(stderr, "STREAM variant needs bytes divisible by 12288 and 2..64 iterations\n");
        return 2;
    }
    const size_t array_bytes = o->bytes / 3;
    const size_t n = array_bytes / sizeof(double);
    volatile double *a = region;
    volatile double *b = (double *)((char *)region + array_bytes);
    volatile double *c = (double *)((char *)region + 2 * array_bytes);
    const double scalar = 3.0;
    double expected_a = 1.0 + (double)(o->seed & 15) / 16.0;
    double expected_b = 2.0;
    double expected_c = 0.0;
    for (size_t i = 0; i < n; ++i) {
        a[i] = expected_a;
        b[i] = expected_b;
        c[i] = expected_c;
    }
    uint64_t timings[4][MAX_ITERATIONS];
    puts("THLink_BENCH_READY stream variant initialized");
    fflush(stdout);
    ROI_BEGIN();
    const uint64_t roi_start = now_ns();
    for (unsigned iteration = 0; iteration < o->iterations; ++iteration) {
        uint64_t begin = now_ns();
        for (size_t j = 0; j < n; ++j) c[j] = a[j];
        timings[0][iteration] = elapsed(begin, now_ns());
        begin = now_ns();
        for (size_t j = 0; j < n; ++j) b[j] = scalar * c[j];
        timings[1][iteration] = elapsed(begin, now_ns());
        begin = now_ns();
        for (size_t j = 0; j < n; ++j) c[j] = a[j] + b[j];
        timings[2][iteration] = elapsed(begin, now_ns());
        begin = now_ns();
        for (size_t j = 0; j < n; ++j) a[j] = b[j] + scalar * c[j];
        timings[3][iteration] = elapsed(begin, now_ns());
    }
    const uint64_t roi_end = now_ns();
    ROI_END();
    for (unsigned i = 0; i < o->iterations; ++i) {
        expected_c = expected_a;
        expected_b = scalar * expected_c;
        expected_c = expected_a + expected_b;
        expected_a = expected_b + scalar * expected_c;
    }
    long double checksum = 0.0;
    for (size_t i = 0; i < n; ++i) {
        const double av = a[i], bv = b[i], cv = c[i];
        if (!isfinite(av) || !isfinite(bv) || !isfinite(cv) ||
            fabs(av - expected_a) > 1e-10 * fabs(expected_a) ||
            fabs(bv - expected_b) > 1e-10 * fabs(expected_b) ||
            fabs(cv - expected_c) > 1e-10 * fabs(expected_c)) {
            fprintf(stderr, "STREAM variant validation mismatch at index %zu\n", i);
            return 1;
        }
        checksum += av + bv + cv;
    }
    const char *names[] = {"Copy", "Scale", "Add", "Triad"};
    const unsigned accesses[] = {2, 2, 3, 3};
    printf("THLink_BENCH_RESULT {\"benchmark\":\"stream\","
           "\"variant\":\"STREAM-derived-scalar\",\"standard_stream_compliant\":false,"
           "\"validation\":true,\"clock\":\"CLOCK_MONOTONIC\","
           "\"bytes\":%zu,\"array_bytes\":%zu,\"elements\":%zu,"
           "\"mapped_base\":%" PRIuPTR ",\"iterations\":%u,"
           "\"reported_iterations\":%u,\"roi_includes_first_iteration\":true,"
           "\"steps\":0,\"pattern\":\"sequential\",\"stride\":8,"
           "\"seed\":%" PRIu64 ",\"elapsed_ns\":%" PRIu64 ",\"checksum\":%.17Lg,\"kernels\":[",
           o->bytes, array_bytes, n, (uintptr_t)region, o->iterations,
           o->iterations - 1, o->seed, elapsed(roi_start, roi_end), checksum);
    for (unsigned k = 0; k < 4; ++k) {
        uint64_t minimum = UINT64_MAX, total = 0;
        for (unsigned i = 1; i < o->iterations; ++i) {
            if (timings[k][i] < minimum) minimum = timings[k][i];
            total += timings[k][i];
        }
        const uint64_t transferred = (uint64_t)accesses[k] * array_bytes;
        const double bandwidth = (double)transferred * 1000.0 / minimum;
        printf("%s{\"name\":\"%s\",\"elapsed_ns\":%" PRIu64 ","
               "\"minimum_ns\":%" PRIu64 ",\"average_ns\":%.3f,"
               "\"bytes_per_iteration\":%" PRIu64 ",\"iterations\":%u,"
               "\"bandwidth_MBps\":%.9f,\"checksum\":%.17Lg,\"timings_ns\":[",
               k ? "," : "", names[k], total, minimum,
               (double)total / (o->iterations - 1), transferred,
               o->iterations - 1, bandwidth, checksum);
        for (unsigned i = 0; i < o->iterations; ++i)
            printf("%s%" PRIu64, i ? "," : "", timings[k][i]);
        printf("]}");
    }
    puts("]}");
    return 0;
}

static int
chase_benchmark(const struct options *o, void *region)
{
    if (o->stride < CACHELINE_BYTES || o->stride % CACHELINE_BYTES ||
        o->bytes % o->stride || o->bytes / o->stride < 2 || !o->steps) {
        fprintf(stderr, "pointer ring needs >=2 cacheline slots, bytes divisible by stride>=64, steps>0\n");
        return 2;
    }
    const size_t slots = o->bytes / o->stride;
    if (slots > SIZE_MAX / sizeof(size_t)) return 2;
    size_t *order = malloc(slots * sizeof(*order));
    unsigned char *seen = calloc(slots, 1);
    if (!order || !seen) {
        perror("pointer ring metadata allocation");
        free(order); free(seen);
        return 1;
    }
    for (size_t i = 0; i < slots; ++i) order[i] = slots - 1 - i;
    if (!strcmp(o->pattern, "random")) {
        uint64_t state = o->seed;
        for (size_t i = slots - 1; i > 0; --i) {
            size_t j = (size_t)(random64(&state) % (i + 1));
            const size_t tmp = order[i]; order[i] = order[j]; order[j] = tmp;
        }
    } else if (strcmp(o->pattern, "stride")) {
        fprintf(stderr, "unknown chase pattern\n");
        free(order); free(seen);
        return 2;
    }
    for (size_t i = 0; i < slots; ++i) {
        uintptr_t *slot = (uintptr_t *)((char *)region + order[i] * o->stride);
        *slot = (uintptr_t)region + order[(i + 1) % slots] * o->stride;
    }
    const uintptr_t start = (uintptr_t)region + order[0] * o->stride;
    uintptr_t cursor = start;
    /* Validate a single complete cycle before timed execution. */
    for (size_t i = 0; i < slots; ++i) {
        if (cursor < (uintptr_t)region || cursor - (uintptr_t)region >= o->bytes ||
            (cursor - (uintptr_t)region) % o->stride) {
            fprintf(stderr, "pointer ring address left mapping\n");
            free(order); free(seen); return 1;
        }
        const size_t index = (cursor - (uintptr_t)region) / o->stride;
        if (seen[index]) {
            fprintf(stderr, "pointer ring repeated a slot early\n");
            free(order); free(seen); return 1;
        }
        seen[index] = 1;
        cursor = *(volatile uintptr_t *)cursor;
    }
    if (cursor != start) {
        fprintf(stderr, "pointer ring failed to close\n");
        free(order); free(seen); return 1;
    }
    for (size_t i = 0; i < slots; ++i) cursor = *(volatile uintptr_t *)cursor;
    puts("THLink_BENCH_READY pointer ring initialized and validated");
    fflush(stdout);
    ROI_BEGIN();
    const uint64_t begin = now_ns();
    for (uint64_t i = 0; i < o->steps; ++i) cursor = *(volatile uintptr_t *)cursor;
    const uint64_t end = now_ns();
    ROI_END();
    const uintptr_t expected = (uintptr_t)region + order[o->steps % slots] * o->stride;
    if (cursor != expected) {
        fprintf(stderr, "pointer chase checksum mismatch\n");
        free(order); free(seen); return 1;
    }
    const uint64_t duration = elapsed(begin, end);
    printf("THLink_BENCH_RESULT {\"benchmark\":\"chase\","
           "\"variant\":\"lmbench-inspired-dependent-ring\",\"validation\":true,"
           "\"clock\":\"CLOCK_MONOTONIC\",\"bytes\":%zu,"
           "\"mapped_base\":%" PRIuPTR ",\"iterations\":1,\"steps\":%" PRIu64 ","
           "\"pattern\":\"%s\",\"stride\":%" PRIu64 ",\"seed\":%" PRIu64 ","
           "\"slots\":%zu,\"warmup_steps\":%zu,\"elapsed_ns\":%" PRIu64 ","
           "\"ns_per_access\":%.9f,\"checksum\":%" PRIuPTR "}\n",
           o->bytes, (uintptr_t)region, o->steps, o->pattern, o->stride,
           o->seed, slots, 2 * slots, duration, (double)duration / o->steps,
           cursor - (uintptr_t)region);
    free(order); free(seen);
    return 0;
}

int
main(int argc, char **argv)
{
    struct options options = {"stream", "random", UINT64_C(0x1000000000),
                              3 * 65536, 5, 8192, 64, 1, 0};
    for (int i = 1; i < argc; ++i) {
        if (!strcmp(argv[i], "--allocate-local")) {
            options.allocate_local = 1;
            continue;
        }
        if (i + 1 >= argc) return usage(argv[0]);
        const char *name = argv[i++], *value = argv[i];
        if (!strcmp(name, "--benchmark")) options.benchmark = value;
        else if (!strcmp(name, "--pattern")) options.pattern = value;
        else if (!strcmp(name, "--base")) options.base = (uintptr_t)number(value);
        else if (!strcmp(name, "--bytes")) options.bytes = (size_t)number(value);
        else if (!strcmp(name, "--iterations")) {
            uint64_t n = number(value);
            if (n > MAX_ITERATIONS) return usage(argv[0]);
            options.iterations = (unsigned)n;
        } else if (!strcmp(name, "--steps")) options.steps = number(value);
        else if (!strcmp(name, "--stride")) options.stride = number(value);
        else if (!strcmp(name, "--seed")) options.seed = number(value);
        else return usage(argv[0]);
    }
    if (!options.bytes || options.bytes % PAGE_BYTES || options.base % PAGE_BYTES ||
        options.base < PAGE_BYTES || options.base > UINTPTR_MAX - options.bytes)
        return usage(argv[0]);
    void *region = (void *)options.base;
    if (options.allocate_local) {
#ifdef USE_M5OPS
        fprintf(stderr, "--allocate-local requires the native binary without m5ops\n");
        return 2;
#else
        if (posix_memalign(&region, PAGE_BYTES, options.bytes)) {
            fprintf(stderr, "aligned benchmark allocation failed\n");
            return 1;
        }
#endif
    }
    int result;
    if (!strcmp(options.benchmark, "stream")) result = stream_benchmark(&options, region);
    else if (!strcmp(options.benchmark, "chase")) result = chase_benchmark(&options, region);
    else result = usage(argv[0]);
    if (options.allocate_local) free(region);
    return result;
}
