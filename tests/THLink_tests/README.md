# THLink Linux guest acceptance tests

`THLink_acceptance.cpp` runs six acceptance cases against the THLink Type 2
device. The simulator and guest share
`src/dev/x86/THLink_acceptance_abi.h`; the program discovers PCI vendor/device
`8086:7890` through sysfs and maps the control page at `resource2 + 0x1000`.

Build a static x86-64 Linux guest binary on the host:

```sh
make -C tests/THLink_tests acceptance
file tests/THLink_tests/THLink_acceptance
```

The build needs a C++17 compiler and static libc/libstdc++ libraries. It does
not need libnuma headers or libraries. To request a dynamic binary for local
debugging, use `make -C tests/THLink_tests acceptance LDFLAGS=` after removing
the previous binary.

Copy the binary into the guest and run as root after the full-system runner
has switched from KVM boot CPUs to timing CPUs:

```sh
./THLink_acceptance --case all --host-node 0 --device-node 1
# Optional process policy; the test still binds and verifies each test buffer.
numactl --cpunodebind=0 ./THLink_acceptance --case all --device-node 1
```

The runner can invoke `./THLink_acceptance --m5-exit` before the suite and at
guest completion. This independent helper maps the m5ops aperture through
`/dev/mem` and issues a zero-delay MMIO exit at physical `0xffff2100`, followed
by a local pause tail for KVM draining. It does not allocate NUMA buffers or
access the THLink device, and avoids relying on the guest image's m5 utility.

Every allocation uses `mmap` and `mbind(MPOL_BIND)` before its first page fault,
then `mlock`. The program queries each page with `get_mempolicy` and reads its
physical address through `/proc/self/pagemap`. Device buffers must be wholly
inside the device's advertised `DEV_BASE/DEV_SIZE` range; host buffers must
be wholly outside that range. The normal setup uses host node 0 and device
node 1. An old kernel that omits node 1, lacks NUMA policy support, or leaves
device memory offline produces a clear failure. The program never silently
falls back to another node. Guest root needs access to PCI `resource2`, page
locking, and visible pagemap frame numbers (normally `CAP_SYS_ADMIN`).

| `--case` | Acceptance condition |
| --- | --- |
| `load-store` | CPU initializes `x = 10`, loads 10, stores 15 and loads 15 on device node 1; also checks a pattern of 101 64-bit values. |
| `atomics` | Device ADD, AND, OR, XOR and CSWAP at 32 and 64 bits. Every operation starts with `x = 1` and independently checks both returned old value and final value. CSWAP tests matching and mismatching comparisons. |
| `dma-read` | Device reads host memory: `DMA_COPY` transfers exactly 101 `uint32_t` values `0..100` from host to device memory and reports 404 completed bytes. |
| `dma-write` | Device writes host memory: `DMA_COPY` transfers exactly 101 `uint32_t` values `100..200` from device to host memory and reports 404 completed bytes. |
| `coherence-host` | CPU and device each atomically add 1 exactly 100 times to the same host variable; final value must be 200. |
| `coherence-device` | CPU and device each atomically add 2 exactly 100 times to the same device variable; final value must be 400. |

The DMA source is initialized by CPU stores and its destination is initialized
to a sentinel. The data transfer itself is submitted through `THLINK_OP_DMA_COPY`;
there is no CPU copy fallback. Both the source and the destination are checked
after the device acknowledges all bytes. Both buffers have checked 64-byte
guards before and after the exact transfer region.

The coherence cases use native lock-free `std::atomic<uint32_t>` CPU operations.
They require exactly 100 completed device operations, increasing CPU old values,
gaps proving device updates between CPU updates, and at least one CPU update
bracketed by a device completed count greater than zero before the CPU update
and less than 100 after it. Counts are recorded around the CPU atomics and
checked after the loop, without printing during the concurrent interval. A run whose
updates serialize fails even if its final value is correct. Device waits are
bounded by both a poll limit and `--timeout-ms` (default 10000; range 1..600000).
Run these cases on timing CPUs with the coherent device memory path configured.

The acceptance configuration sets `acceptance_atomic_gap=10000` device cycles
between repeated device atomics (about 4.17 microseconds at 2.4 GHz). The model
default is one cycle. The guest prepares the command before its CPU loop, warms
the first 50 CPU updates, then launches the single 100-operation device command
inside the same loop. These scheduling choices keep CPU work observable during
device progress across compiler versions; all update counts and checks above
remain required.

Options also include `--pci DOMAIN:BUS:DEV.FUNC` when more than one matching
device is present and `--help`. `--case all` is the default. All six successful
cases emit `THLINK_CASE_PASS case=...`; the ten atomic variants additionally
emit `THLINK_ATOMIC_PASS op=... width=32|64`. A complete successful run ends with
`THLINK_SUITE_PASS cases=6 atomic_variants=10` and exit status zero. Failures
emit `THLINK_CASE_FAIL case=... reason=...` and exit status one.
