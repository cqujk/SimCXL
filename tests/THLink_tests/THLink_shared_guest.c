/* SPDX-License-Identifier: BSD-3-Clause
 * Full-system driver + WB-cache coherent two-host smoke test. No CLFLUSH,
 * UC mapping, device-side RMW, shared futex, or cross-host OS service.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <inttypes.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>
#include <fcntl.h>
#include <glob.h>
#include <linux/THLinksim.h>

struct Shared {
    _Alignas(64) _Atomic uint64_t sequence;
    unsigned char pad0[56];
    _Alignas(64) _Atomic uint64_t ack;
    unsigned char pad1[56];
    _Alignas(64) uint64_t words[8];
};

static void fail(const char *what)
{
    fprintf(stderr, "THLinkSIM_SHARED_FAIL %s: %s\n", what, strerror(errno));
    exit(1);
}
static int open_control_device(void)
{
    glob_t devices = {0};
    int result = -1;
    const char *explicit_path = getenv("THLINK_CONTROL_DEVICE");
    if (explicit_path && *explicit_path)
        return open(explicit_path, O_RDWR | O_CLOEXEC);
    if (glob("/dev/*simctl", 0, NULL, &devices) == 0) {
        for (size_t i = 0; i < devices.gl_pathc; ++i) {
            int fd = open(devices.gl_pathv[i], O_RDWR | O_CLOEXEC);
            struct THLinksim_caps caps = {0};
            if (fd < 0)
                continue;
            if (!ioctl(fd, THLinkSIM_GET_CAPS, &caps) &&
                caps.abi_version == THLinkSIM_ABI_VERSION) {
                result = fd;
                break;
            }
            close(fd);
        }
    }
    globfree(&devices);
    if (result < 0)
        errno = ENODEV;
    return result;
}
static void timing_roi_barrier(void)
{
    /* Explicit MMIO m5op works in KVM as well as native gem5 execution;
     * never depend on an old image's m5 utility ABI/default delay. */
    int physical=open("/dev/mem",O_RDWR|O_SYNC);
    if (physical<0) fail("open m5ops aperture");
    void *ops=mmap(NULL,65536,PROT_READ|PROT_WRITE,MAP_SHARED,physical,0xffff0000ULL);
    if (ops==MAP_FAILED) fail("map m5ops aperture");
    uint64_t ignored;
    __asm__ volatile("movq (%1),%0" : "=a"(ignored) :
        "r"((char *)ops+0x2100), "D"(UINT64_C(0)) : "memory");
    /* KVM drain may retire a short tail before the CPU switches out. Keep
     * that tail local; all THLink accesses remain after the switch. */
    for (volatile unsigned i=0;i<1024;i++)
        __asm__ volatile("pause" ::: "memory");
}
static uint64_t ns(void)
{
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC, &t)) fail("clock_gettime");
    return (uint64_t)t.tv_sec * 1000000000ULL + t.tv_nsec;
}
static void wait_for(_Atomic uint64_t *word, uint64_t wanted, uint64_t deadline)
{
    unsigned spin = 0;
    while (atomic_load_explicit(word, memory_order_acquire) != wanted) {
        __asm__ volatile("pause" ::: "memory");
        if (!(++spin & 4095) && ns() >= deadline) {
            errno = ETIMEDOUT; fail("waiting for shared sequence/ack");
        }
    }
}
static uint64_t pattern(unsigned round, unsigned index)
{
    return 0xcafe5a5a12340000ULL ^ ((uint64_t)round << 32) ^
        ((uint64_t)index * 0x0101010101010101ULL);
}
static void flush_private(const volatile uint64_t *words)
{
    /* Private-pool backing isolation needs a fresh backend read, otherwise
     * each host's stale private cache could mask an erroneous alias. This
     * maintenance is never applied to the shared object. */
    for (unsigned i=0;i<64;i+=8)
        __asm__ volatile("clflush (%0)" : : "r"(words+i) : "memory");
    __asm__ volatile("mfence" ::: "memory");
}
#ifdef THLinkSIM_TEST_DC
static struct THLinksim_dc request_dc(int ctl, const uint8_t *uuid, unsigned kind, uint64_t size)
{
    struct THLinksim_dc dc = {.kind=kind, .size=size};
    memcpy(dc.uuid,uuid,16);
    if (ioctl(ctl,THLinkSIM_DC_REQUEST,&dc)) fail("FM request");
    if (!dc.lease || dc.size<size || !dc.hpa) { errno=EPROTO; fail("invalid DC grant"); }
    return dc;
}
static void release_dc(int ctl, struct THLinksim_dc *dc)
{
    if (ioctl(ctl,THLinkSIM_DC_RELEASE,dc)) fail("FM release");
}
/* ATTACH does not zero a shared object. This tests the device, not the
 * Linux pool allocator's memset. Close also forces the dirty line out. */
static void test_reuse(int ctl, const uint8_t *id, int dirty)
{
    struct THLinksim_attach obj = {0};
    memcpy(obj.uuid,id,16);
    if (ioctl(ctl,THLinkSIM_ATTACH,&obj)) fail("attach reused backing");
    volatile uint64_t *p=mmap(0,4096,PROT_READ|PROT_WRITE,MAP_SHARED,obj.fd,0);
    if (p==MAP_FAILED) fail("map reused backing");
    for (unsigned i=0;i<8;i++) {
        if (p[i]) { errno=EIO; fail("previous lease data visible"); }
        if (dirty) p[i]=pattern(42,i);
    }
    if (munmap((void *)p,4096) || close(obj.fd)) fail("close reused backing");
}
static void expect_error(int ctl, unsigned long op, struct THLinksim_dc *dc, int err)
{
    if (ioctl(ctl,op,dc)!=-1 || errno!=err) fail("unexpected DC ioctl result");
}
#else
static void register_extent(int ctl, const uint8_t uuid[16], unsigned kind,
                            uint64_t hpa, uint64_t size, unsigned flags)
{
    struct THLinksim_extent extent = { .hpa=hpa, .size=size,
        .kind=kind, .flags=flags, .uid=0, .gid=0, .mode=0600 };
    memcpy(extent.uuid, uuid, 16);
    if (ioctl(ctl, THLinkSIM_REGISTER, &extent)) fail("register extent");
}
#endif
int main(int argc, char **argv)
{
    static const uint8_t pool_uuid[16] = {0x11,0x11,0x11,0x11,0x11,0x11,
        0x41,0x11,0x81,0x11,0x11,0x11,0x11,0x11,0x11,0x11};
    static const uint8_t shared_uuid[16] = {0x22,0x22,0x22,0x22,0x22,0x22,
        0x42,0x22,0x82,0x22,0x22,0x22,0x22,0x22,0x22,0x22};
    if (argc != 5) { fprintf(stderr,"usage: %s HOST ROUNDS POOL_HPA SHARED_HPA\n",argv[0]); return 2; }
    unsigned host = strtoul(argv[1],0,0), rounds = strtoul(argv[2],0,0);
    uint64_t pool_hpa = strtoull(argv[3],0,0), shared_hpa = strtoull(argv[4],0,0);
    if (host > 1 || !rounds || rounds > 10000) return 2;
    timing_roi_barrier();
    int ctl = open_control_device();
    if (ctl < 0) fail("open THLinksimctl");
    struct THLinksim_caps caps = {0};
    if (ioctl(ctl,THLinkSIM_GET_CAPS,&caps)) fail("get caps");
    if (caps.abi_version != THLinkSIM_ABI_VERSION) { errno=EPROTO; fail("ABI"); }
#ifdef THLinkSIM_TEST_DC
    if (!(caps.features & THLinkSIM_CAP_DCD)) { errno=ENODEV; fail("missing FM"); }
    struct THLinksim_dc impossible = {.kind=THLinkSIM_KIND_POOL, .size=1ULL<<40, .uuid={0x77}};
    expect_error(ctl,THLinkSIM_DC_REQUEST,&impossible,ENOSPC);
    // copy_from_user succeeds but copy_to_user must fail: the kernel must
    // cancel its FM reservation and tear down the not-yet-visible mapping.
    struct THLinksim_dc *ro=mmap(NULL,4096,PROT_READ|PROT_WRITE,MAP_PRIVATE|MAP_ANONYMOUS,-1,0);
    if (ro==MAP_FAILED) fail("map request buffer");
    // Reserve one full pool unit. When both hosts race a smaller temporary
    // allocation could split the other host's 16 KiB fit into two holes.
    *ro=(struct THLinksim_dc){.kind=THLinkSIM_KIND_POOL,.size=12345,.uuid={0x66}};
    if (mprotect(ro,4096,PROT_READ)) fail("protect request buffer");
    expect_error(ctl,THLinkSIM_DC_REQUEST,ro,EFAULT);
    if (munmap(ro,4096)) fail("unmap request buffer");
    struct THLinksim_dc pool=request_dc(ctl,pool_uuid,THLinkSIM_KIND_POOL,12345);
    // Deliberately offset the two hosts' DPAs for the very same backing.
    const uint8_t pad_id[16]={0x33};
    struct THLinksim_dc pad={0};
    if (!host) pad=request_dc(ctl,pad_id,THLinkSIM_KIND_SHARED,4096);
    struct THLinksim_dc group=request_dc(ctl,shared_uuid,THLinkSIM_KIND_SHARED,4096);
    pool_hpa=pool.hpa;
    shared_hpa=group.hpa;
#else
    register_extent(ctl,pool_uuid,THLinkSIM_KIND_POOL,pool_hpa,16384,THLinkSIM_F_CACHE_WB);
    register_extent(ctl,shared_uuid,THLinkSIM_KIND_SHARED,shared_hpa,4096,
                    THLinkSIM_F_CACHE_WB|THLinkSIM_F_COHERENT);
#endif
    struct THLinksim_alloc allocation = {.size=4096};
    memcpy(allocation.uuid,pool_uuid,16);
    if (ioctl(ctl,THLinkSIM_ALLOC,&allocation)) fail("pool alloc");
    volatile uint64_t *private = mmap(0,4096,PROT_READ|PROT_WRITE,MAP_SHARED,allocation.fd,0);
    if (private == MAP_FAILED) fail("pool mmap");
    for (unsigned i=0;i<64;i++) if (private[i]) { errno=EIO; fail("pool zeroing"); }
    for (unsigned i=0;i<64;i++) private[i] = pattern(host+100,i);
    flush_private(private);
    struct THLinksim_attach attachment = {0};
    memcpy(attachment.uuid,shared_uuid,16);
    if (ioctl(ctl,THLinkSIM_ATTACH,&attachment)) fail("shared attach");
    struct Shared *shared = mmap(0,4096,PROT_READ|PROT_WRITE,MAP_SHARED,attachment.fd,0);
    if (shared == MAP_FAILED) fail("shared mmap");
    if (!atomic_is_lock_free(&shared->sequence)) { errno=ENOTSUP; fail("64bit load/store atomics"); }
    const uint64_t session = UINT64_C(73)<<32;
    uint64_t deadline = ns()+UINT64_C(300)*1000000000;
    for (unsigned r=1;r<=rounds;r++) {
        if (host==0) {
            for (unsigned i=0;i<8;i++) shared->words[i] = pattern(r,i);
            atomic_store_explicit(&shared->sequence,session+r,memory_order_release);
            wait_for(&shared->ack,session+r,deadline);
        } else {
            wait_for(&shared->sequence,session+r,deadline);
            for (unsigned i=0;i<8;i++) if (shared->words[i] != pattern(r,i)) {
                fprintf(stderr,"round=%u word=%u got=%"PRIx64" expected=%"PRIx64"\n",
                        r,i,shared->words[i],pattern(r,i));
                errno=EIO; fail("cross-host payload");
            }
            atomic_store_explicit(&shared->ack,session+r,memory_order_release);
        }
    }
    flush_private(private);
    for (unsigned i=0;i<64;i++) if (private[i] != pattern(host+100,i)) {
        errno=EIO; fail("private pool isolation");
    }
#ifdef THLinkSIM_TEST_DC
#ifdef THLinkSIM_PRESSURE
    // B is still using its private extent. A cannot consume the remaining
    // budget until B releases it. Coordinate only via the shared WB lines.
    if (!host) {
        struct THLinksim_dc extra={.kind=THLinkSIM_KIND_POOL,.uuid={0x44},
                               .size=THLinkSIM_PRESSURE-pool.size};
        expect_error(ctl,THLinkSIM_DC_REQUEST,&extra,ENOSPC);
        atomic_store_explicit(&shared->sequence,session+rounds+1,memory_order_release);
        wait_for(&shared->ack,session+rounds+1,deadline);
        if (ioctl(ctl,THLinkSIM_DC_REQUEST,&extra)) fail("retry after B release");
        struct THLinksim_alloc sub={.size=4096,.uuid={0x44}};
        if (ioctl(ctl,THLinkSIM_ALLOC,&sub)) fail("allocate on B's former backing");
        volatile uint64_t *m=mmap(0,4096,PROT_READ|PROT_WRITE,MAP_SHARED,sub.fd,0);
        if (m==MAP_FAILED) fail("map transferred pool");
        if (*m) { errno=EIO; fail("private contents leaked on transfer"); }
        *m=pattern(123,0);
        flush_private(m);
        if (*m!=pattern(123,0)) { errno=EIO; fail("transferred pool readback"); }
        if (munmap((void *)m,4096) || close(sub.fd)) fail("close transferred pool");
        release_dc(ctl,&extra);
        atomic_store_explicit(&shared->sequence,session+rounds+2,memory_order_release);
    } else {
        wait_for(&shared->sequence,session+rounds+1,deadline);
        if (munmap((void *)private,4096) || close(allocation.fd)) fail("close B pool");
        release_dc(ctl,&pool);
        private=NULL;
        atomic_store_explicit(&shared->ack,session+rounds+1,memory_order_release);
        wait_for(&shared->sequence,session+rounds+2,deadline);
    }
#endif
    if (!host) {
        // Keep the other shared allocation live across reclaim, so first-fit
        // must reuse this exact backing even if B has already departed.
        test_reuse(ctl,pad_id,1);
        release_dc(ctl,&pad);
        struct THLinksim_dc fresh=request_dc(ctl,pad_id,THLinkSIM_KIND_SHARED,4096);
        if (fresh.lease==pad.lease || fresh.hpa!=pad.hpa) { errno=EPROTO; fail("DC reuse"); }
        test_reuse(ctl,pad_id,0);
        release_dc(ctl,&fresh);
        // The surviving member must still see the last payload.
        for (unsigned i=0;i<8;i++) if (shared->words[i]!=pattern(rounds,i)) {
            errno=EIO; fail("shared payload after release");
        }
    }
    expect_error(ctl,THLinkSIM_DC_RELEASE,&group,EBUSY);
    if (close(attachment.fd)) fail("close shared");
    expect_error(ctl,THLinkSIM_DC_RELEASE,&group,EBUSY); // VMA retains the object
    if (munmap(shared,4096)) fail("unmap shared");
    release_dc(ctl,&group);
    if (private) {
        if (munmap((void *)private,4096) || close(allocation.fd)) fail("close pool");
        release_dc(ctl,&pool);
    }
    struct THLinksim_dc again=request_dc(ctl,pool_uuid,THLinkSIM_KIND_POOL,4096);
    expect_error(ctl,THLinkSIM_DC_RELEASE,&pool,ESTALE);
    release_dc(ctl,&again);
    struct THLinksim_enumerate en={0};
    if (ioctl(ctl,THLinkSIM_ENUMERATE,&en)!=-1 || errno!=ENOENT) { errno=EBUSY; fail("DC grant leaked"); }
#endif
    printf("THLinkSIM_SHARED_PASS host=%u rounds=%u pool=0x%"PRIx64" shared=0x%"PRIx64" cache=WB coherent=1\n",
           host,rounds,pool_hpa,shared_hpa);
    int console=open("/dev/ttyS0",O_WRONLY|O_NOCTTY);
    if (console<0) fail("open serial completion channel");
    dprintf(console,"THLinkSIM_SHARED_PASS host=%u rounds=%u pool=0x%"PRIx64" shared=0x%"PRIx64" cache=WB coherent=1\n",
            host,rounds,pool_hpa,shared_hpa);
#ifdef THLinkSIM_TEST_DC
    dprintf(console,"THLinkSIM_DC_PASS host=%u busy=1 stale=1 enospc=1 released=1\n",host);
#endif
    /* The static variant deliberately keeps its object fds open here. */
    fflush(stdout);
    __asm__ volatile(".byte 0x0f,0x04; .word 0x21" : : "D"(UINT64_C(0)) : "memory");
    for (;;) __asm__ volatile("pause" ::: "memory");
}
