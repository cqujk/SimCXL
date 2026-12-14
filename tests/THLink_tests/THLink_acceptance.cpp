// Linux x86-64 guest acceptance tests for the THLink Type 2 control ABI.
#include <algorithm>
#include <array>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <cinttypes>
#include <climits>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <dirent.h>
#include <fcntl.h>
#include <fstream>
#include <limits>
#include <linux/mempolicy.h>
#include <memory>
#include <new>
#include <stdexcept>
#include <string>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <unistd.h>
#include <vector>

#include "../../src/dev/x86/THLink_acceptance_abi.h"

#if !defined(__x86_64__)
#error THLink acceptance tests require an x86-64 guest
#endif

namespace {

constexpr unsigned SequenceCount = 101;
constexpr unsigned Increments = 100;
constexpr uint32_t Sentinel = 0xa5a5a5a5;
constexpr uint64_t PollLimit = 2000000;
using Clock = std::chrono::steady_clock;

struct Options {
    std::string test = "all";
    std::string pci;
    unsigned host_node = 0;
    unsigned device_node = 1;
    unsigned timeout_ms = 10000;
};

[[noreturn]] void fail(const std::string &message)
{
    throw std::runtime_error(message);
}

std::string system_error(const std::string &operation)
{
    return operation + ": " + std::strerror(errno);
}

uint64_t number(const char *text, const std::string &option)
{
    char *end = nullptr;
    errno = 0;
    const auto value = std::strtoull(text, &end, 0);
    if (text[0] == '-' || !text[0] || !end || *end || errno)
        fail("invalid value for " + option);
    return value;
}

void usage(const char *program)
{
    std::printf("Usage: %s [--case all|load-store|atomics|dma-read|dma-write|"
                "coherence-host|coherence-device] [--host-node N] "
                "[--device-node N] [--pci DOMAIN:BUS:DEV.FUNC] "
                "[--timeout-ms N]\n"
                "       %s --m5-exit\n", program, program);
}

void m5_exit()
{
    const int fd = open("/dev/mem", O_RDWR | O_SYNC | O_CLOEXEC);
    if (fd < 0)
        fail(system_error("open m5ops aperture /dev/mem"));
    void *mapping = mmap(nullptr, 65536, PROT_READ | PROT_WRITE,
                         MAP_SHARED, fd, UINT64_C(0xffff0000));
    const int saved_errno = errno;
    close(fd);
    errno = saved_errno;
    if (mapping == MAP_FAILED)
        fail(system_error("map m5ops aperture"));
    uint64_t ignored;
    asm volatile("movq (%1),%0" : "=a"(ignored) :
                 "r"(static_cast<char *>(mapping) + 0x2100),
                 "D"(UINT64_C(0)) : "memory");
    (void)ignored;
    // Keep the short KVM drain tail local until the timing CPU takes over.
    for (unsigned i = 0; i < 1024; ++i)
        asm volatile("pause" ::: "memory");
    munmap(mapping, 65536);
}

Options arguments(int argc, char **argv)
{
    Options options;
    for (int i = 1; i < argc; ++i) {
        const std::string option = argv[i];
        if (option == "--help") {
            usage(argv[0]);
            std::exit(0);
        }
        if (++i == argc)
            fail("missing value for " + option);
        if (option == "--case")
            options.test = argv[i];
        else if (option == "--pci")
            options.pci = argv[i];
        else if (option == "--host-node" || option == "--device-node") {
            const auto value = number(argv[i], option);
            if (value >= 8 * sizeof(unsigned long))
                fail(option + " exceeds this guest's NUMA mask capacity");
            (option == "--host-node" ? options.host_node : options.device_node) =
                static_cast<unsigned>(value);
        } else if (option == "--timeout-ms") {
            const auto value = number(argv[i], option);
            if (value == 0 || value > 600000)
                fail("--timeout-ms must be in 1..600000");
            options.timeout_ms = static_cast<unsigned>(value);
        } else {
            fail("unknown option " + option);
        }
    }
    if (options.host_node == options.device_node)
        fail("host and device NUMA nodes must differ");
    return options;
}

uint64_t read_number_file(const std::string &path)
{
    std::ifstream input(path);
    std::string value;
    if (!(input >> value))
        fail("cannot read " + path);
    return number(value.c_str(), path);
}

void check_node(unsigned node)
{
    const std::string path = "/sys/devices/system/node/node" +
        std::to_string(node) + "/meminfo";
    std::ifstream input(path);
    std::string line;
    while (std::getline(input, line)) {
        const auto start = line.find("MemTotal:");
        if (start != std::string::npos) {
            const auto total = std::strtoull(line.c_str() + start + 9, nullptr, 10);
            if (total != 0)
                return;
        }
    }
    fail("NUMA node " + std::to_string(node) +
         " has no online memory; boot the THLink NUMA-capable guest kernel "
         "and online device memory before running this test");
}

struct Range {
    uint64_t start;
    uint64_t size;

    bool contains(uint64_t address, size_t bytes) const
    {
        return address >= start && address - start < size &&
            bytes <= size - (address - start);
    }

    bool overlaps(uint64_t address, size_t bytes) const
    {
        return address < start + size &&
            (address >= start || bytes > start - address);
    }
};

class Deadline {
    Clock::time_point end;
    uint64_t polls = 0;

  public:
    explicit Deadline(unsigned milliseconds)
        : end(Clock::now() + std::chrono::milliseconds(milliseconds)) {}

    void poll(const std::string &description)
    {
        ++polls;
        if (polls >= PollLimit ||
            ((polls & 255) == 0 && Clock::now() >= end)) {
            fail(description + " timed out (bounded by time and poll count)");
        }
        asm volatile("pause" ::: "memory");
    }
};

class Device {
    volatile uint32_t *registers = nullptr;
    size_t mapping_size = THLINK_CONTROL_SIZE;
    unsigned timeout_ms;

    static std::string discover(const std::string &requested)
    {
        const std::string root = "/sys/bus/pci/devices/";
        std::unique_ptr<DIR, int (*)(DIR *)> directory(opendir(root.c_str()), closedir);
        if (!directory)
            fail(system_error("open PCI sysfs directory"));
        std::vector<std::string> matches;
        while (auto *entry = readdir(directory.get())) {
            const std::string name = entry->d_name;
            if (name[0] == '.' || (!requested.empty() && name != requested))
                continue;
            if (read_number_file(root + name + "/vendor") == 0x8086 &&
                read_number_file(root + name + "/device") == 0x7890)
                matches.push_back(root + name);
        }
        if (matches.empty())
            fail("PCI 8086:7890 not found; check THLink Type 2 configuration");
        if (matches.size() != 1)
            fail("multiple PCI 8086:7890 devices found; select one with --pci");
        return matches.front();
    }

    void write64(unsigned low, uint64_t value) const
    {
        reg(low) = static_cast<uint32_t>(value);
        reg(low + 4) = static_cast<uint32_t>(value >> 32);
    }

    uint64_t read64(unsigned low) const
    {
        const uint32_t lower = reg(low);
        const uint32_t upper = reg(low + 4);
        return uint64_t(lower) | (uint64_t(upper) << 32);
    }

  public:
    explicit Device(const Options &options) : timeout_ms(options.timeout_ms)
    {
        const std::string path = discover(options.pci);
        const std::string resource = path + "/resource2";
        const int fd = open(resource.c_str(), O_RDWR | O_SYNC | O_CLOEXEC);
        if (fd < 0)
            fail(system_error("open " + resource + " (run as guest root)"));
        void *mapping = mmap(nullptr, mapping_size, PROT_READ | PROT_WRITE,
                             MAP_SHARED, fd, THLINK_CONTROL_BASE);
        const int saved_errno = errno;
        close(fd);
        errno = saved_errno;
        if (mapping == MAP_FAILED)
            fail(system_error("mmap PCI resource2 THLink control page"));
        registers = static_cast<volatile uint32_t *>(mapping);
        if (reg(THLINK_MAGIC) != THLINK_MAGIC_VALUE ||
            reg(THLINK_VERSION) != THLINK_ABI_VERSION) {
            munmap(mapping, mapping_size);
            registers = nullptr;
            fail("THLink control MAGIC/VERSION mismatch at resource2+0x1000");
        }
        const Range memory = device_memory();
        if (!memory.size || memory.start > UINT64_MAX - memory.size)
            fail("THLink device advertised an invalid memory range");
        std::printf("THLINK_DEVICE pci=%s abi=%u control_bar=2 control_offset=0x%x "
                    "device_base=0x%" PRIx64 " device_size=0x%" PRIx64 "\n",
                    path.substr(path.find_last_of('/') + 1).c_str(),
                    THLINK_ABI_VERSION, THLINK_CONTROL_BASE,
                    memory.start, memory.size);
        if (status() == THLINK_STATUS_BUSY)
            fail("THLink control engine is already busy");
    }

    Device(const Device &) = delete;
    Device &operator=(const Device &) = delete;
    ~Device()
    {
        if (registers)
            munmap(const_cast<uint32_t *>(registers), mapping_size);
    }

    volatile uint32_t &reg(unsigned offset) const
    {
        return registers[offset / sizeof(uint32_t)];
    }
    uint32_t status() const { return reg(THLINK_STATUS); }
    uint32_t completed() const { return reg(THLINK_COMPLETED); }
    uint64_t result() const { return read64(THLINK_RESULT_LO); }
    Range device_memory() const
    {
        return {read64(THLINK_DEV_BASE_LO), read64(THLINK_DEV_SIZE_LO)};
    }

    void prepare(uint32_t operation, unsigned width, uint64_t address,
                 uint32_t count = 1, uint64_t operand = 0,
                 uint64_t compare = 0, uint64_t destination = 0,
                 uint32_t length = 0) const
    {
        if (status() == THLINK_STATUS_BUSY)
            fail("attempted to submit a command while THLink engine is busy");
        reg(THLINK_OP) = operation;
        reg(THLINK_WIDTH) = width;
        reg(THLINK_COUNT) = count;
        write64(THLINK_ADDR_LO, address);
        write64(THLINK_DST_LO, destination);
        write64(THLINK_OPERAND_LO, operand);
        write64(THLINK_COMPARE_LO, compare);
        reg(THLINK_LENGTH) = length;
        std::atomic_thread_fence(std::memory_order_seq_cst);
    }

    void start(uint32_t operation, unsigned width, uint64_t address,
               uint32_t count = 1, uint64_t operand = 0,
               uint64_t compare = 0, uint64_t destination = 0,
               uint32_t length = 0) const
    {
        prepare(operation, width, address, count, operand, compare,
                destination, length);
        reg(THLINK_START) = 1;
    }

    void wait(uint32_t expected_completed) const
    {
        Deadline deadline(timeout_ms);
        while (status() == THLINK_STATUS_BUSY)
            deadline.poll("THLink command");
        std::atomic_thread_fence(std::memory_order_seq_cst);
        const auto state = status();
        const auto error = reg(THLINK_ERROR);
        const auto count = completed();
        if (state != THLINK_STATUS_DONE || error != THLINK_ERROR_NONE ||
            count != expected_completed) {
            fail("THLink completion mismatch: status=" + std::to_string(state) +
                 " error=" + std::to_string(error) +
                 " completed=" + std::to_string(count) +
                 " expected=" + std::to_string(expected_completed));
        }
    }
};

class Memory {
    void *mapping = MAP_FAILED;
    size_t mapping_size = 0;
    size_t page_size;
    size_t bytes;
    void *data_address = nullptr;
    std::vector<uint64_t> physical_pages;

  public:
    Memory(unsigned node, size_t requested, bool device, const Range &range)
        : page_size(static_cast<size_t>(sysconf(_SC_PAGESIZE))), bytes(requested)
    {
        if (page_size == 0 || page_size > 1024 * 1024 || requested == 0)
            fail("invalid page size or allocation size");
        const size_t pages = (requested + page_size - 1) / page_size;
        const size_t rounded = pages * page_size;
        mapping_size = rounded + 2 * page_size;
        mapping = mmap(nullptr, mapping_size, PROT_NONE,
                       MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (mapping == MAP_FAILED)
            fail(system_error("mmap guarded test memory"));
        data_address = static_cast<char *>(mapping) + page_size;
        try {
            if (mprotect(data_address, rounded, PROT_READ | PROT_WRITE))
                fail(system_error("mprotect test memory"));
            // Apply policy before the first fault; never accept allocator fallback.
            const unsigned long mask = 1UL << node;
            if (syscall(SYS_mbind, data_address, rounded, MPOL_BIND, &mask,
                        8 * sizeof(mask), MPOL_MF_STRICT)) {
                fail(system_error("mbind node " + std::to_string(node)) +
                     "; guest kernel must support NUMA and expose this node");
            }
            (void)madvise(data_address, rounded, MADV_NOHUGEPAGE);
            std::memset(data_address, 0, rounded);
            if (mlock(data_address, rounded))
                fail(system_error("mlock test pages (run as guest root)"));
            const int fd = open("/proc/self/pagemap", O_RDONLY | O_CLOEXEC);
            if (fd < 0)
                fail(system_error("open /proc/self/pagemap"));
            for (size_t page = 0; page < pages; ++page) {
                void *address = static_cast<char *>(data_address) + page * page_size;
                int actual_node = -1;
                if (syscall(SYS_get_mempolicy, &actual_node, nullptr, 0UL,
                            address, MPOL_F_NODE | MPOL_F_ADDR)) {
                    const std::string message = system_error("get_mempolicy placement query");
                    close(fd);
                    fail(message);
                }
                if (actual_node != static_cast<int>(node)) {
                    close(fd);
                    fail("NUMA placement mismatch: expected=" + std::to_string(node) +
                         " actual=" + std::to_string(actual_node));
                }
                uint64_t entry = 0;
                const off_t offset = reinterpret_cast<uintptr_t>(address) /
                    page_size * sizeof(entry);
                const ssize_t count = pread(fd, &entry, sizeof(entry), offset);
                const uint64_t frame = entry & ((UINT64_C(1) << 55) - 1);
                if (count != sizeof(entry) || !(entry & (UINT64_C(1) << 63)) ||
                    (entry & (UINT64_C(1) << 62)) || frame == 0) {
                    close(fd);
                    fail("pagemap did not expose a resident physical page; "
                         "run as guest root with CAP_SYS_ADMIN");
                }
                const uint64_t physical = frame * page_size;
                if ((device && !range.contains(physical, page_size)) ||
                    (!device && range.overlaps(physical, page_size))) {
                    close(fd);
                    fail(device ? "node page lies outside THLink device memory range" :
                                  "host node page overlaps THLink device memory range");
                }
                physical_pages.push_back(physical);
                std::printf("THLINK_PLACEMENT kind=%s node=%u page=%zu phys=0x%" PRIx64
                            " page_bytes=%zu\n", device ? "device" : "host", node,
                            page, physical, page_size);
            }
            close(fd);
        } catch (...) {
            munmap(mapping, mapping_size);
            mapping = MAP_FAILED;
            throw;
        }
    }

    Memory(const Memory &) = delete;
    Memory &operator=(const Memory &) = delete;
    ~Memory()
    {
        if (mapping != MAP_FAILED) {
            munlock(data_address, mapping_size - 2 * page_size);
            munmap(mapping, mapping_size);
        }
    }
    void *data() const { return data_address; }
    size_t size() const { return bytes; }
    uint64_t physical(size_t offset = 0) const
    {
        if (offset >= bytes)
            fail("physical address offset is outside allocation");
        return physical_pages.at(offset / page_size) + offset % page_size;
    }
    bool contiguous() const
    {
        for (size_t i = 1; i < physical_pages.size(); ++i)
            if (physical_pages[i] != physical_pages[0] + i * page_size)
                return false;
        return true;
    }
};

void load_store(Device &device, const Options &options)
{
    Memory memory(options.device_node, (SequenceCount + 1) * sizeof(uint64_t), true,
                  device.device_memory());
    auto *values = static_cast<volatile uint64_t *>(memory.data());
    volatile uint64_t &x = values[SequenceCount];
    x = 10;
    const uint64_t initial = x;
    if (initial != 10)
        fail("CPU load/store initial x must equal 10");
    x = 15;
    const uint64_t final = x;
    if (final != 15)
        fail("CPU load/store updated x must equal 15");
    for (unsigned i = 0; i < SequenceCount; ++i)
        values[i] = UINT64_C(0x5a96000000000000) + i;
    std::atomic_thread_fence(std::memory_order_seq_cst);
    for (unsigned i = 0; i < SequenceCount; ++i) {
        const auto actual = values[i];
        const auto expected = UINT64_C(0x5a96000000000000) + i;
        if (actual != expected)
            fail("CPU load/store mismatch at element " + std::to_string(i));
    }
    if (x != 15)
        fail("CPU load/store x did not retain 15 after pattern checks");
    std::printf("THLINK_LOAD_STORE_VALUE x_initial=%" PRIu64
                " x_final=%" PRIu64 "\n", initial, uint64_t(x));
    std::printf("THLINK_LOAD_STORE words=%u width=64 checked=%u\n",
                SequenceCount, SequenceCount);
}

template<typename T>
void atomic_width(Device &device, Memory &memory)
{
    static_assert(std::atomic<T>::is_always_lock_free, "native atomics required");
    auto *value = new (memory.data()) std::atomic<T>(1);
    struct Operation { const char *name; uint32_t opcode; T operand; T expected; };
    const T operand = sizeof(T) == 8 ? static_cast<T>(UINT64_C(0x100000002)) : T(2);
    const std::array<Operation, 5> operations = {{
        {"ADD", THLINK_OP_ADD, operand, T(1) + operand},
        {"AND", THLINK_OP_AND, T(0), T(0)},
        {"OR", THLINK_OP_OR, operand, T(1) | operand},
        {"XOR", THLINK_OP_XOR, operand | T(1), T(1) ^ (operand | T(1))},
        {"CSWAP", THLINK_OP_CSWAP, operand, operand},
    }};
    for (const auto &operation : operations) {
        value->store(T(1), std::memory_order_seq_cst);
        device.start(operation.opcode, sizeof(T), memory.physical(), 1,
                     operation.operand, 1);
        device.wait(1);
        const uint64_t old = device.result();
        const T final = value->load(std::memory_order_seq_cst);
        if (old != 1 || final != operation.expected)
            fail(std::string(operation.name) + std::to_string(sizeof(T) * 8) +
                 " old/final mismatch: old=" + std::to_string(old) +
                 " final=" + std::to_string(final) +
                 " expected=" + std::to_string(operation.expected));
        if (operation.opcode == THLINK_OP_CSWAP) {
            value->store(T(1), std::memory_order_seq_cst);
            device.start(THLINK_OP_CSWAP, sizeof(T), memory.physical(), 1,
                         operation.operand, 0);
            device.wait(1);
            if (device.result() != 1 || value->load(std::memory_order_seq_cst) != 1)
                fail("CSWAP mismatch comparison unexpectedly changed the value");
        }
        std::printf("THLINK_ATOMIC_PASS op=%s width=%zu old=%" PRIu64
                    " final=%" PRIu64 " expected=%" PRIu64 " cas_paths=%s\n",
                    operation.name, sizeof(T) * 8, old, uint64_t(final),
                    uint64_t(operation.expected),
                    operation.opcode == THLINK_OP_CSWAP ? "match,mismatch" : "na");
    }
    std::destroy_at(value);
}

void atomics(Device &device, const Options &options)
{
    Memory memory(options.device_node, sizeof(uint64_t), true, device.device_memory());
    atomic_width<uint32_t>(device, memory);
    atomic_width<uint64_t>(device, memory);
}

void dma(Device &device, const Options &options, bool read)
{
    constexpr size_t bytes = SequenceCount * sizeof(uint32_t);
    constexpr size_t guard_bytes = 64;
    constexpr unsigned char guard_value = 0x6d;
    Memory host(options.host_node, bytes + 2 * guard_bytes, false,
                device.device_memory());
    Memory remote(options.device_node, bytes + 2 * guard_bytes, true,
                  device.device_memory());
    if (!host.contiguous() || !remote.contiguous())
        fail("DMA buffers must have contiguous guest physical pages");
    Memory &source = read ? host : remote;
    Memory &destination = read ? remote : host;
    std::memset(source.data(), guard_value, source.size());
    std::memset(destination.data(), guard_value ^ 0xff, destination.size());
    auto *source_words = reinterpret_cast<volatile uint32_t *>(
        static_cast<char *>(source.data()) + guard_bytes);
    auto *destination_words = reinterpret_cast<volatile uint32_t *>(
        static_cast<char *>(destination.data()) + guard_bytes);
    const unsigned first = read ? 0 : 100;
    for (unsigned i = 0; i < SequenceCount; ++i) {
        source_words[i] = first + i;
        destination_words[i] = Sentinel;
    }
    std::atomic_thread_fence(std::memory_order_seq_cst);
    // CPU stores only prepare source and sentinel. OP_DMA_COPY performs the copy.
    device.start(THLINK_OP_DMA_COPY, sizeof(uint32_t), source.physical(guard_bytes), 1,
                 0, 0, destination.physical(guard_bytes), bytes);
    device.wait(bytes);
    for (unsigned i = 0; i < SequenceCount; ++i) {
        if (destination_words[i] != first + i)
            fail("DMA destination mismatch at element " + std::to_string(i));
        if (source_words[i] != first + i)
            fail("DMA changed the source at element " + std::to_string(i));
    }
    for (const auto *buffer : {&source, &destination}) {
        const auto *data = static_cast<volatile unsigned char *>(buffer->data());
        const unsigned char expected_guard = buffer == &source ?
            guard_value : guard_value ^ 0xff;
        for (size_t i = 0; i < guard_bytes; ++i) {
            if (data[i] != expected_guard ||
                data[guard_bytes + bytes + i] != expected_guard)
                fail("DMA changed a guard byte outside the exact transfer length");
        }
    }
    std::printf("THLINK_DMA direction=%s words=%u bytes=%zu first=%u last=%u "
                "completed=%u src=0x%" PRIx64 " dst=0x%" PRIx64 "\n",
                read ? "host-to-device" : "device-to-host", SequenceCount,
                bytes, first, first + SequenceCount - 1, device.completed(),
                source.physical(guard_bytes), destination.physical(guard_bytes));
}

void coherence(Device &device, const Options &options, bool remote)
{
    Memory memory(remote ? options.device_node : options.host_node,
                  sizeof(uint32_t), remote, device.device_memory());
    static_assert(std::atomic<uint32_t>::is_always_lock_free, "native atomics required");
    auto *value = new (memory.data()) std::atomic<uint32_t>(0);
    const uint32_t step = remote ? 2 : 1;
    const uint32_t expected = 2 * Increments * step;
    std::array<uint32_t, Increments> old{};
    std::array<uint32_t, Increments> completed_before{};
    std::array<uint32_t, Increments> completed_after{};
    device.prepare(THLINK_OP_ADD, sizeof(uint32_t), memory.physical(),
                   Increments, step);
    volatile uint32_t &start = device.reg(THLINK_START);
    volatile uint32_t &completed = device.reg(THLINK_COMPLETED);
    volatile uint32_t &status = device.reg(THLINK_STATUS);
    constexpr unsigned launch_index = Increments / 2;
    // Warm this exact CPU loop, its data and MMIO accesses before launching the
    // device's single 100-operation command. Returning from a cold START helper
    // or fetching the first loop instructions can otherwise hide the whole
    // device burst, depending on compiler layout. The last 50 CPU operations
    // stay in this already-running loop with no calls on its normal path.
    for (unsigned i = 0; i < Increments; ++i) {
        if (i == launch_index) {
            start = 1;
            uint64_t polls = 0;
            while (completed == 0 && status == THLINK_STATUS_BUSY) {
                if (++polls == PollLimit)
                    fail("THLink coherence first device progress timed out");
                asm volatile("pause" ::: "memory");
            }
        }
        completed_before[i] = completed;
        old[i] = value->fetch_add(step, std::memory_order_seq_cst);
        completed_after[i] = completed;
    }
    device.wait(Increments);
    const uint32_t final = value->load(std::memory_order_seq_cst);
    unsigned overlap_updates = 0;
    unsigned first_overlap = 0;
    unsigned gaps = 0;
    uint32_t previous_completed = 0;
    bool monotonic_progress = true;
    for (unsigned i = 1; i < Increments; ++i) {
        if (i >= launch_index) {
            monotonic_progress &= completed_before[i] >= previous_completed &&
                completed_after[i] >= completed_before[i] &&
                completed_after[i] <= Increments;
            previous_completed = completed_after[i];
            if (completed_before[i] > 0 && completed_after[i] < Increments) {
                if (overlap_updates == 0)
                    first_overlap = i;
                ++overlap_updates;
            }
        }
        if (old[i] > old[i - 1] + step)
            ++gaps;
        if (old[i] <= old[i - 1] || old[i] % step)
            fail("CPU atomic old-value sequence is not strictly increasing by whole steps");
    }
    std::printf("THLINK_COHERENCE memory=%s cpu=%u device=%u step=%u final=%u "
                "expected=%u cpu_first=%u cpu_last=%u gaps=%u overlap_updates=%u "
                "overlap_first_cpu=%u overlap_before=%u overlap_after=%u "
                "launch_cpu=%u launch_before=%u launch_after=%u\n",
                remote ? "device" : "host", Increments, device.completed(), step,
                final, expected, old.front(), old.back(), gaps, overlap_updates,
                first_overlap, overlap_updates ? completed_before[first_overlap] : 0,
                overlap_updates ? completed_after[first_overlap] : 0,
                launch_index, completed_before[launch_index],
                completed_after[launch_index]);
    if (final != expected || old.front() != 0 || old.back() >= final ||
        !monotonic_progress || gaps == 0 || overlap_updates == 0) {
        fail("coherence requires final value, complete device count, monotonic CPU "
             "old values, interleaved updates, and CPU work during device progress");
    }
    std::destroy_at(value);
}

} // namespace

int main(int argc, char **argv)
{
    std::setvbuf(stdout, nullptr, _IOLBF, 0);
    std::string current = "setup";
    try {
        if (argc == 2 && std::strcmp(argv[1], "--m5-exit") == 0) {
            current = "m5-exit";
            m5_exit();
            return 0;
        }
        const Options options = arguments(argc, argv);
        const std::array<const char *, 6> cases = {{
            "load-store", "atomics", "dma-read", "dma-write",
            "coherence-host", "coherence-device"
        }};
        if (options.test != "all" &&
            std::find(cases.begin(), cases.end(), options.test) == cases.end())
            fail("unknown case " + options.test);
        check_node(options.host_node);
        check_node(options.device_node);
        Device device(options);
        unsigned completed = 0;
        for (const auto *test : cases) {
            if (options.test != "all" && options.test != test)
                continue;
            current = test;
            std::printf("THLINK_CASE_BEGIN case=%s\n", test);
            if (current == "load-store")
                load_store(device, options);
            else if (current == "atomics")
                atomics(device, options);
            else if (current == "dma-read" || current == "dma-write")
                dma(device, options, current == "dma-read");
            else
                coherence(device, options, current == "coherence-device");
            ++completed;
            std::printf("THLINK_CASE_PASS case=%s\n", test);
        }
        std::printf("THLINK_SUITE_PASS cases=%u atomic_variants=%u\n", completed,
                    options.test == "all" || options.test == "atomics" ? 10 : 0);
        return 0;
    } catch (const std::exception &error) {
        std::fprintf(stderr, "THLINK_CASE_FAIL case=%s reason=%s\n",
                     current.c_str(), error.what());
        return 1;
    }
}
