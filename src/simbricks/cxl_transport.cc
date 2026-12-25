#include "simbricks/cxl_transport.hh"

#include <algorithm>
#include <chrono>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <limits>
#include <map>
#include <time.h>
#include <numeric>
#include <sstream>
#include <thread>
#include <unistd.h>

#include "base/logging.hh"
#include "sim/core.hh"
#include "sim/sim_exit.hh"
#include "simbricks/cxl_pbr_wire.hh"

namespace gem5::simbricks::cxl
{
namespace {
constexpr uint64_t Magic = 0x43584c5342463031ULL;
constexpr uint64_t Protocol = 0x43584c4d454d0001ULL;
// Host IPC representation, NOT the CXL bit layout. A whole semantic flit is
// published atomically; its virtual wire cost remains 256B. No DATA slot
// carries a tag/pointer. Keep base-protocol ownership/timestamp at byte63/48.
struct HeaderWire {
    uint64_t tag, address;
    uint16_t spid, dpid, ldid, length, biId, biTag;
    uint8_t opcode, format, coherent, exclusive, meta, snoop;
    uint32_t status;
};
struct SlotWire {
    uint8_t kind, format, count, reserved;
    HeaderWire headers[3];
    uint8_t raw[16];
};
struct FlitWire {
    Message base;
    uint16_t occupied, headerSlots, dataSlots, trailerSlots;
    uint16_t headers, carriedIn, carriedOut, reserved;
    SlotWire slots[15];
};
constexpr size_t PackedEntryBytes = 4096;
static_assert(sizeof(FlitWire) <= PackedEntryBytes);
HeaderWire headerWire(const pbr::Transaction &t)
{
    return {t.tag, t.hpa, t.spid, t.dpid, t.ldid, t.length,
        t.biId, t.biTag, uint8_t(t.opcode), uint8_t(t.format),
        uint8_t(t.coherent), uint8_t(t.needExclusive), t.metaValue,
        t.snoopType, uint32_t(t.status)};
}
pbr::Transaction headerTransaction(const HeaderWire &h)
{
    pbr::Transaction t;
    t.tag=h.tag; t.hpa=h.address; t.spid=h.spid; t.dpid=h.dpid;
    t.ldid=h.ldid; t.length=h.length; t.biId=h.biId; t.biTag=h.biTag;
    t.opcode=pbr::Opcode(h.opcode); t.format=pbr::Format(h.format);
    t.coherent=h.coherent; t.needExclusive=h.exclusive;
    t.metaValue=h.meta; t.snoopType=h.snoop; t.status=pbr::Status(h.status);
    if (t.opcode == pbr::Opcode::MemWr) t.byteEnable=~uint64_t(0);
    return t;
}
using Clock = std::chrono::steady_clock;
bool expired(Clock::time_point start, uint64_t timeout)
{
    return Clock::now() - start > std::chrono::milliseconds(timeout);
}
}

std::vector<Fabric *> Fabric::members;

uint64_t
Fabric::wallNow() const
{
    if (!profiling) return 0;
    // Same host/clock as Python time.monotonic_ns().
    timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return uint64_t(ts.tv_sec) * 1000000000 + ts.tv_nsec;
}

void
Fabric::gateYield()
{
    const auto begin = wallNow();
    std::this_thread::yield();
    if (profiling) {
        ++retries;
        yieldNs += wallNow() - begin;
    }
}

Fabric::Fabric(const SimObjectParams &p, Tick link_latency, Tick sync_interval,
               unsigned queue_depth, unsigned ring_entries, bool sync_,
               const std::string &trace_path, const std::string &stop_file,
               Tick wall_timeout_ms, unsigned protocol_version,
               bool parallel_start, bool profile, bool fast_transport,
               bool partition)
    : SimObject(p), latency(link_latency), interval(sync_interval),
      depth(queue_depth), ringEntries(ring_entries), sync(sync_),
      parallelStart(parallel_start), profiling(profile), fast(fast_transport),
      grouped(partition),
      wireVersion(protocol_version), creditPools(protocol_version == 1 ? 1 : protocol_version == 2 ? 4 : 6),
      stopFile(stop_file), wallTimeoutMs(wall_timeout_ms),
      syncEvent([this] { processSync(); }, name() + ".sync", false, -80),
      gateEvent([this] { processGate(); }, name() + ".io", false, -70),
      stopEvent([this] { checkStop(); }, name() + ".stop"),
      flitEvent([this] { processFlits(); }, name() + ".flit", false, 20)
{
    if (grouped) members.push_back(this);
    fatal_if(!latency || !interval || (sync && interval > latency),
             "%s: require L>0 and I>0, and I<=L for synchronization", name());
    // Future SYNCs cannot be consumed until virtual time catches up. Reserve
    // space for every synchronization interval within one link latency too.
    fatal_if(wireVersion != 1 && wireVersion != 2 && wireVersion != 3,
             "%s: unsupported CXL transport version", name());
    const uint64_t minimumRing =
        4ULL * depth * creditPools + 8 + (latency - 1) / interval;
    fatal_if(!depth || uint64_t(ringEntries) < minimumRing,
             "%s: ring_entries must be >= %llu (credits plus SYNC lookahead)",
             name(), (unsigned long long)minimumRing);
    fatal_if(!wallTimeoutMs, "%s: wall timeout must be positive", name());
    if (!trace_path.empty()) {
        traceStream.open(trace_path);
        fatal_if(!traceStream, "%s: cannot open trace %s", name(), trace_path);
    }
}

void
Fabric::configureFlits(const std::string &mode, Tick duration,
                      Tick timeout, const std::string &policy,
                      const std::string &dispatch)
{
    fatal_if(started || (mode != "legacy" && mode != "packed") ||
             (policy != "fifo" && policy != "critical" &&
              policy != "slot-aware"), "%s: invalid FLIT engine settings", name());
    packedMode = mode == "packed";
    flitLatency = duration;
    packTimeout = timeout;
    packPolicy = policy;
    fatal_if(dispatch != "slot-order" && dispatch != "ndr-first" &&
             dispatch != "responses-first",
             "%s: invalid host FLIT receive dispatch", name());
    rxDispatch = dispatch;
    fatal_if(packedMode && (wireVersion != 3 || !sync || !duration),
             "%s: packed engine requires synchronized v3 and positive wire duration", name());
}

Fabric::~Fabric()
{
    if (grouped)
        members.erase(std::find(members.begin(), members.end(), this));
    // Do not call BaseIfClose: its blocking TERMINATE publication can hang
    // after the other process exits (and UINT64_MAX+latency wraps).
    for (auto &ptr : links) {
        auto &l = *ptr;
        if (!l.initialized)
            continue;
        auto &b = l.interface;
        if (b.listen_fd >= 0) ::close(b.listen_fd);
        if (b.conn_fd >= 0) ::close(b.conn_fd);
        if (b.shm && b.shm->base) SimbricksBaseIfSHMPoolUnmap(b.shm);
        if (!l.listener && b.shm) std::free(b.shm);
        if (l.listener) {
            if (parallelStart)
                ::unlink((l.socket + ".ready").c_str());
            ::unlink(l.socket.c_str());
            ::unlink(l.shmPath.c_str());
        }
    }
}

unsigned
Fabric::addLink(const std::string &socket, const std::string &shm,
                bool listen, uint32_t localRole, uint32_t peerRole)
{
    fatal_if(started || quiesced || socket.empty(),
             "%s: invalid/late link", name());
    auto l = std::make_unique<Link>();
    l->socket = socket;
    l->shmPath = shm.empty() ? socket + ".shm" : shm;
    l->listener = listen;
    l->role = localRole;
    l->peerRole = peerRole;
    links.push_back(std::move(l));
    return links.size() - 1;
}

void
Fabric::init()
{
    SimObject::init();
    fatal_if(links.empty(), "%s: no fabric links", name());
    // Establish every external socket together. Waiting for one switch's
    // handshake before another has listened can deadlock a partition.
    std::vector<Link *> external;
    if (grouped) {
        if (members.front() != this) return;
        std::map<std::string, Link *> bySocket;
        for (auto *f : members) {
            fatal_if(!packedMode || !parallelStart || !sync ||
                     f->eventQueue() != eventQueue() || f->latency != latency ||
                     f->interval != interval || f->depth != depth ||
                     f->ringEntries != ringEntries || !f->packedMode ||
                     !f->parallelStart || f->wireVersion != wireVersion ||
                     f->profiling != profiling || !f->stopFile.empty(),
                     "%s: incompatible static switch partition", f->name());
            for (auto &ptr : f->links) {
                auto &other = bySocket[ptr->socket];
                if (!other) {
                    other = ptr.get();
                    continue;
                }
                fatal_if(other->peer || other->listener == ptr->listener ||
                         other->role != ptr->peerRole || other->peerRole != ptr->role,
                         "%s: invalid local switch link", name());
                ptr->peer = other;
                other->peer = ptr.get();
                for (auto *l : {other, ptr.get()}) {
                    l->peerDepth = depth;
                    l->credits.fill(depth);
                    l->nextSync = MaxTick;
                }
            }
        }
        for (auto *f : members)
            for (auto &l : f->links)
                if (!l->peer) external.push_back(l.get());
        fatal_if(external.empty(), "%s: no partition boundary", name());
    } else {
        for (auto &l : links) external.push_back(l.get());
    }
    std::vector<SimBricksBaseIfEstablishData> handshakes;
    for (auto *ptr : external) {
        auto &l = *ptr;
        SimbricksBaseIfParams p;
        SimbricksBaseIfDefaultParams(&p);
        p.sock_path = l.socket.c_str();
        p.sync_mode = sync ? kSimbricksBaseIfSyncRequired :
                            kSimbricksBaseIfSyncDisabled;
        p.link_latency = latency;
        p.sync_interval = interval;
        p.in_num_entries = p.out_num_entries = ringEntries;
        p.in_entries_size = p.out_entries_size =
            packedMode ? PackedEntryBytes : sizeof(Message);
        p.upper_layer_proto = Protocol + wireVersion - 1;
        fatal_if(SimbricksBaseIfInit(&l.interface, &p),
                 "%s: base interface initialization failed", name());
        l.interface.listen_fd = l.interface.conn_fd = -1;
        l.pool.fd = -1;
        l.initialized = true;
        if (l.listener) {
            fatal_if(SimbricksBaseIfSHMPoolCreate(&l.pool, l.shmPath.c_str(),
                                               SimbricksBaseIfSHMSize(&p)),
                     "%s: shared-memory creation failed", name());
            fatal_if(SimbricksBaseIfListen(&l.interface, &l.pool),
                     "%s: listener failed: %s", name(), l.socket);
            if (parallelStart) {
                // Socket existence alone only proves bind(), not listen().
                // The launcher supplies a private, fresh directory per trial.
                const int fd = ::open((l.socket + ".ready").c_str(),
                                      O_CREAT | O_EXCL | O_WRONLY, 0600);
                fatal_if(fd < 0, "%s: cannot signal listener %s", name(), l.socket);
                ::close(fd);
            }
        } else if (!parallelStart) {
            fatal_if(SimbricksBaseIfConnect(&l.interface),
                     "%s: connect failed: %s", name(), l.socket);
        }
        l.outgoing = {Magic, wireVersion, l.role,
                      unsigned(packedMode ? PackedEntryBytes : sizeof(Message)), depth,
                      latency, interval, sync ? 1U : 0U, 0x01020304,
                      {wireVersion == 1 ? 0U : creditPools, 0}};
        handshakes.push_back({&l.interface, &l.outgoing, sizeof(Intro),
                              &l.incoming, sizeof(Intro)});
    }
    // Publish ALL local listeners before waiting for any connector. Preserve
    // the original port/handshake order, and do not change virtual time.
    if (parallelStart) {
        const auto start = Clock::now();
        for (auto *ptr : external) {
            auto &l = *ptr;
            if (l.listener)
                continue;
            const auto ready = l.socket + ".ready";
            while (::access(ready.c_str(), F_OK) != 0) {
                fatal_if(expired(start, wallTimeoutMs),
                         "%s: timed out waiting for %s", name(), l.socket);
                std::this_thread::sleep_for(std::chrono::milliseconds(1));
            }
            fatal_if(SimbricksBaseIfConnect(&l.interface),
                     "%s: connect failed: %s", name(), l.socket);
        }
    }
    fatal_if(SimBricksBaseIfEstablish(handshakes.data(), handshakes.size()),
             "%s: fabric handshake failed", name());
    for (unsigned i = 0; i < external.size(); ++i) {
        auto &l = *external[i];
        const auto &intro = l.incoming;
        fatal_if(handshakes[i].rx_intro_len != sizeof(Intro) ||
                 intro.magic != Magic || intro.version != wireVersion ||
                 intro.role != l.peerRole || intro.messageSize !=
                    (packedMode ? PackedEntryBytes : sizeof(Message)) ||
                 intro.rxDepth != depth || intro.latency != latency ||
                 intro.interval != interval || intro.sync != unsigned(sync) ||
                 intro.endian != 0x01020304 ||
                 intro.reserved[0] != (wireVersion == 1 ? 0U : creditPools),
                 "%s: incompatible CXL fabric peer on link %u", name(), i);
        auto &b = l.interface;
        fatal_if(b.in_elen != (packedMode ? PackedEntryBytes : sizeof(Message)) ||
                 b.out_elen != (packedMode ? PackedEntryBytes : sizeof(Message)) ||
                 b.in_enum < 4ULL * depth * creditPools + 8 +
                    (latency - 1) / interval ||
                 b.out_enum < 4ULL * intro.rxDepth * creditPools + 8 +
                    (latency - 1) / interval,
                 "%s: incompatible ring geometry on link %u", name(), i);
        l.peerDepth = intro.rxDepth;
        for (unsigned c = 0; c < creditPools; ++c)
            l.credits[c] = intro.rxDepth;
    }
}

void
Fabric::startup()
{
    fatal_if(started || quiesced,
             "%s: cannot start or restart an active/quiesced fabric", name());
    fatal_if(sim_clock::Frequency != 1000000000000ULL,
             "%s: CXL fabric requires 1ps ticks", name());
    origin = curTick();
    started = true;
    if (sync) schedule(syncEvent, curTick());
    if (!grouped || members.front() == this) schedule(gateEvent, curTick());
    if (!stopFile.empty()) schedule(stopEvent, curTick() + 1000000);
}

Tick Fabric::now() const { return curTick() - origin; }

unsigned
Fabric::messagePool(uint8_t kind) const
{
    if (wireVersion == 3 && kind == BISnoop) return 4;
    if (wireVersion == 3 && kind == BIResponse) return 5;
    panic_if(kind < ReadReq || kind > WriteResp,
             "%s: invalid data message type", name());
    return wireVersion == 1 ? 0 : kind - ReadReq;
}

bool
Fabric::reserveTx(unsigned index, unsigned channel)
{
    panic_if(quiesced, "%s: transmission after terminal quiesce", name());
    auto &l = *links.at(index);
    panic_if(channel >= creditPools, "%s: invalid credit channel", name());
    if (!l.credits[channel]) {
        ++l.creditBlockedAttempts[channel];
        return false;
    }
    --l.credits[channel];
    ++l.reserved[channel];
    return true;
}

void
Fabric::sendReserved(unsigned index, const Message &message)
{
    panic_if(quiesced, "%s: transmission after terminal quiesce", name());
    auto &l = *links.at(index);
    const unsigned channel = messagePool(type(message));
    panic_if(!l.reserved[channel],
             "%s: invalid/unreserved data transmission", name());
    --l.reserved[channel];
    if (packedMode) {
        l.packQueue.push_back({message, curTick()});
        l.peakPackQueue = std::max<uint64_t>(l.peakPackQueue, l.packQueue.size());
        trace("pack_enqueue", index, message);
        if (!fast || !l.serializing || l.finish <= curTick()) {
            l.revisit = curTick();
            wakeFlits();
        }
        return;
    }
    l.pending.push_back(message);
    flushBlocking();
    scheduleSync();
}

void
Fabric::wakeFlits()
{
    if (!packedMode || !started || quiesced) return;
    if (!flitEvent.scheduled()) schedule(flitEvent, curTick());
    else if (flitEvent.when() > curTick()) reschedule(flitEvent, curTick());
}

void
Fabric::processFlits()
{
    const auto wall = wallNow();
    if (profiling) ++flitCalls;
    Tick next = MaxTick;
    for (unsigned index = 0; index < links.size(); ++index) {
        auto &l = *links[index];
        if (fast && l.revisit > curTick()) {
            next = std::min(next, l.revisit);
            continue;
        }
        if (l.serializing) {
            if (l.finish > curTick()) {
                next = std::min(next, l.finish);
                continue;
            }
            if (!sendFlit(index)) {
                // Ring availability is a host implementation resource. Do
                // not invent virtual stalls: pump/flush under the existing
                // wall timeout, as for the original semantic transport.
                const auto start = Clock::now();
                while (!sendFlit(index)) {
                    progressInputs(); flush();
                    fatal_if(expired(start, wallTimeoutMs),
                        "%s: packed output ring timeout", name());
                    std::this_thread::yield();
                }
            }
            l.serializing = false;
            l.activeMessages.clear();
        }
        if (l.packQueue.empty() && !l.packer.hasPending()) continue;
        // Reuse scratch capacity, never a previous packer's state or payload.
        std::vector<pbr::Transaction> scratch;
        auto &available = fast ? l.decoded : scratch;
        available.clear();
        available.reserve(l.packQueue.size());
        for (const auto &q : l.packQueue) available.push_back(pbr::decode(q.message));
        if (profiling) ++previews;
        const auto policy = packPolicy == "critical" ? pbr::slot::Policy::Critical :
            packPolicy == "slot-aware" ? pbr::slot::Policy::SlotAware :
            pbr::slot::Policy::Fifo;
        auto packed = l.packer.preview(available, policy);
        Tick deadline = l.packQueue.empty() ? curTick() :
            l.packQueue.front().enqueued + packTimeout;
        if (packPolicy == "critical") {
            for (const auto &t : available) {
                const auto c = pbr::channel(t);
                if (c == pbr::Channel::BIRsp || c == pbr::Channel::BISnp ||
                    c == pbr::Channel::NDR ||
                    (c == pbr::Channel::RwD && t.coherent))
                    deadline = curTick();
            }
        }
        if (!packed.full && !l.packer.hasPending() && curTick() < deadline) {
            l.revisit = deadline;
            next = std::min(next, deadline);
            continue;
        }
        panic_if(!packed.flit.occupied,
                 "%s: packing engine made no progress", name());
        l.activeFlit = packed.flit;
        std::vector<bool> used(l.packQueue.size(), false);
        for (auto i : packed.consumed) {
            panic_if(i >= used.size() || used[i], "%s: invalid packing selection", name());
            used[i] = true;
            l.packingWait += curTick() - l.packQueue[i].enqueued;
            l.activeMessages.push_back(l.packQueue[i].message);
        }
        for (size_t i = used.size(); i-- > 0;)
            if (used[i]) l.packQueue.erase(l.packQueue.begin() + i);
        l.packer.commit(packed);
        l.serializing = true;
        l.finish = curTick() + flitLatency;
        l.revisit = l.finish;
        traceFlit("flit_tx_start", index, l.activeFlit);
        next = std::min(next, l.finish);
    }
    if (next != MaxTick) {
        if (flitEvent.scheduled()) reschedule(flitEvent, next);
        else schedule(flitEvent, next);
    }
    scheduleSync();
    if (profiling) flitNs += wallNow() - wall;
}

void
Fabric::deliver(Link &link, unsigned channel, const void *data, size_t bytes)
{
    const Tick when = now() + latency;
    auto &queue = link.peer->incomingLocal;
    queue.push_back({when, channel, {}});
    if (data) {
        auto *first = static_cast<const uint8_t *>(data);
        queue.back().flit.assign(first, first + bytes);
    }
    // A local arrival may be earlier than every known external head.
    auto *leader = members.front();
    if (leader->gateEvent.scheduled() && leader->gateEvent.when() > origin + when)
        leader->reschedule(leader->gateEvent, origin + when);
}

bool
Fabric::sendFlit(unsigned index)
{
    auto &l = *links[index];
    // Publish already queued credit returns first so local output order
    // agrees with timestamps and the normal flush path.
    flush();
    if (!l.pending.empty()) return false;
    auto *out = l.peer ? nullptr : SimbricksBaseIfOutAlloc(&l.interface, now());
    if (!l.peer && !out) return false;
    FlitWire wire{};
    setType(wire.base, PackedFlit);
    wire.base.timestamp = now() + latency;
    wire.base.transaction = l.flitsSent;
    wire.occupied = l.activeFlit.occupied;
    wire.headerSlots = l.activeFlit.headerSlots;
    wire.dataSlots = l.activeFlit.dataSlots;
    wire.trailerSlots = l.activeFlit.trailerSlots;
    wire.headers = l.activeFlit.headers;
    wire.carriedIn = l.activeFlit.carriedIn;
    wire.carriedOut = l.activeFlit.carriedOut;
    for (unsigned i = 0; i < 15; ++i) {
        const auto &s = l.activeFlit.slots[i];
        auto &dst = wire.slots[i];
        dst.kind = uint8_t(s.kind);
        dst.format = s.format;
        dst.count = s.headers.size();
        panic_if(dst.count > 3, "%s: too many headers in slot", name());
        for (unsigned h = 0; h < dst.count; ++h)
            dst.headers[h] = headerWire(s.headers[h]);
        std::copy(s.raw.begin(), s.raw.end(), dst.raw);
    }
    if (l.peer) {
        deliver(l, 0, &wire, sizeof(wire));
    } else {
        auto *dst = reinterpret_cast<volatile uint8_t *>(out);
        const auto *src = reinterpret_cast<const uint8_t *>(&wire);
        for (size_t b = 0; b < sizeof(wire); ++b)
            if (b != offsetof(Message, own_type)) dst[b] = src[b];
        SimbricksBaseIfOutSend(&l.interface, out, PackedFlit);
    }
    ++l.flitsSent;
    l.occupiedSlots += l.activeFlit.occupied;
    l.headerSlots += l.activeFlit.headerSlots;
    l.dataSlots += l.activeFlit.dataSlots;
    l.trailerSlots += l.activeFlit.trailerSlots;
    l.packedMessages += l.activeMessages.size();
    l.carryFlits += l.activeFlit.carriedOut != 0;
    traceFlit("flit_send", index, l.activeFlit);
    for (const auto &m : l.activeMessages) {
        ++l.sent;
        trace("wire_send", index, m);
    }
    if (sync && !l.peer) l.nextSync = SimbricksBaseIfOutNextSync(&l.interface);
    return true;
}

void
Fabric::receiveFlit(unsigned index, volatile const void *input)
{
    auto &l = *links[index];
    FlitWire wire{};
    const auto *src = reinterpret_cast<volatile const uint8_t *>(input);
    auto *dst = reinterpret_cast<uint8_t *>(&wire);
    for (size_t b = 0; b < sizeof(wire); ++b) dst[b] = src[b];
    fatal_if(wire.base.transaction != l.flitsReceived,
             "%s: missing/duplicate/out-of-order packed FLIT", name());
    pbr::slot::Flit flit;
    flit.occupied=wire.occupied; flit.headerSlots=wire.headerSlots;
    flit.dataSlots=wire.dataSlots; flit.trailerSlots=wire.trailerSlots;
    flit.headers=wire.headers; flit.carriedIn=wire.carriedIn;
    flit.carriedOut=wire.carriedOut;
    fatal_if(flit.carriedIn != l.decoder.pendingSlots(),
             "%s: inconsistent incoming rollover state", name());
    unsigned occupied=0, headerSlots=0, rawSlots=0, headers=0;
    for (unsigned i = 0; i < 15; ++i) {
        const auto &s = wire.slots[i];
        auto &target = flit.slots[i];
        fatal_if(s.kind > uint8_t(pbr::slot::Kind::Raw) || s.count > 3,
                 "%s: malformed packed slot", name());
        target.kind = pbr::slot::Kind(s.kind);
        target.format = s.format;
        occupied += target.kind != pbr::slot::Kind::Empty;
        headerSlots += target.kind == pbr::slot::Kind::Header;
        rawSlots += target.kind == pbr::slot::Kind::Raw;
        headers += s.count;
        for (unsigned h = 0; h < s.count; ++h) {
            auto t = headerTransaction(s.headers[h]);
            const auto c = pbr::creditChannel(t);
            fatal_if(l.rxUsed[c] >= depth,
                     "%s: packed message credit overflow", name());
            ++l.rxUsed[c];
            l.peakRxUsed[c] = std::max<uint64_t>(l.peakRxUsed[c], l.rxUsed[c]);
            target.headers.push_back(t);
        }
        std::copy_n(s.raw, 16, target.raw.begin());
    }
    std::vector<pbr::slot::Cell> cells;
    auto restored = l.decoder.consume(flit, streamCells() ? &cells : nullptr);
    fatal_if(flit.occupied != occupied || flit.headerSlots != headerSlots ||
             flit.dataSlots + flit.trailerSlots != rawSlots ||
             flit.headers != headers ||
             flit.carriedOut != l.decoder.pendingSlots(),
             "%s: inconsistent semantic FLIT accounting", name());
    ++l.flitsReceived;
    traceFlit("flit_recv", index, flit);
    if (rxDispatch != "slot-order" && l.role == Host) {
        // A host microarchitecture ablation: decode/associate all raw data
        // identically, then prioritize complete NDR from this SAME flit.
        // Keep NDR FIFO order, including Cmp vs BIConflictAck (Table3-58).
        // This is not a wire reordering or a change to switch forwarding.
        std::stable_partition(restored.begin(), restored.end(), [this](const auto &t) {
            return rxDispatch == "ndr-first" ? pbr::channel(t) == pbr::Channel::NDR :
                !pbr::isBISnp(t);
        });
    }
    for (const auto &cell : cells) {
        Message m{};
        if (!cell.index) m = pbr::encode(cell.header);
        else std::copy(cell.raw.begin(), cell.raw.end(), m.data);
        m.timestamp = wire.base.timestamp;
        staged.push_back({index, l.arrival++, m, cell.context, cell.index});
    }
    for (const auto &t : restored) {
        auto m = pbr::encode(t);
        m.timestamp = wire.base.timestamp;
        ++l.received;
        if (!streamCells()) staged.push_back({index, l.arrival++, m});
        trace("wire_recv", index, m);
    }
}

void
Fabric::traceFlit(const std::string &event, unsigned index,
                  const pbr::slot::Flit &flit)
{
    if (!traceStream.is_open()) return;
    traceStream << "{\"event\":\"" << event << "\",\"tick\":" << curTick()
        << ",\"relative_tick\":" << relativeTick() << ",\"link\":" << index
        << ",\"flit_bytes\":256,\"occupied_slots\":" << flit.occupied
        << ",\"header_slots\":" << flit.headerSlots
        << ",\"data_slots\":" << flit.dataSlots
        << ",\"trailer_slots\":" << flit.trailerSlots
        << ",\"headers\":" << flit.headers
        << ",\"carry_in\":" << flit.carriedIn
        << ",\"carry_out\":" << flit.carriedOut << ",\"slots\":[";
    for (unsigned i = 0; i < 15; ++i) {
        if (i) traceStream << ',';
        const auto &s = flit.slots[i];
        traceStream << "{\"kind\":" << unsigned(s.kind)
            << ",\"format\":" << unsigned(s.format) << ",\"messages\":[";
        for (size_t j = 0; j < s.headers.size(); ++j) {
            if (j) traceStream << ',';
            const auto &t = s.headers[j];
            traceStream << "{\"tag\":" << t.tag << ",\"channel\":"
                << pbr::creditChannel(t) << ",\"opcode\":" << unsigned(t.opcode)
                << ",\"coherent\":" << unsigned(t.coherent) << '}';
        }
        traceStream << "]}";
    }
    traceStream << "]}\n";
    traceStream.flush();
}

void
Fabric::releaseRx(unsigned index, unsigned channel)
{
    panic_if(quiesced, "%s: receive release after terminal quiesce", name());
    auto &l = *links.at(index);
    panic_if(channel >= creditPools || !l.rxUsed[channel],
             "%s: invalid/duplicate receive credit release", name());
    --l.rxUsed[channel];
    Message credit{};
    setType(credit, Credit);
    credit.context = 1;
    credit.flags = channel;
    if (l.peer) {
        deliver(l, channel);
        ++l.creditSent;
        return;
    }
    l.pending.push_back(credit);
    flushBlocking();
    scheduleSync();
}

bool
Fabric::flush()
{
    panic_if(quiesced, "%s: output flush after terminal quiesce", name());
    bool progress = false;
    for (unsigned i = 0; i < links.size(); ++i) {
        auto &l = *links[i];
        while (!l.pending.empty()) {
            auto *out = SimbricksBaseIfOutAlloc(&l.interface, now());
            if (!out) break;
            Message message = l.pending.front();
            message.timestamp = now() + latency;
            // Never overwrite ownership before the final release store.
            auto *dst = reinterpret_cast<volatile uint8_t *>(out);
            const auto *src = reinterpret_cast<const uint8_t *>(&message);
            for (size_t b = 0; b < sizeof(Message); ++b)
                if (b != offsetof(Message, own_type)) dst[b] = src[b];
            SimbricksBaseIfOutSend(&l.interface, out, type(message));
            if (type(message) == Credit) ++l.creditSent;
            else { ++l.sent; trace("wire_send", i, message); }
            l.pending.pop_front();
            if (sync && !l.peer) l.nextSync = SimbricksBaseIfOutNextSync(&l.interface);
            progress = true;
        }
    }
    return progress;
}

void
Fabric::acceptCredit(unsigned index, unsigned channel)
{
    auto &l = *links[index];
    fatal_if(channel >= creditPools || l.credits[channel] >= l.peerDepth,
             "%s: invalid/duplicate data credit", name());
    ++l.credits[channel];
    ++l.creditReceived;
    onCredit(index);
}

bool
Fabric::progressInputs()
{
    if (!grouped) return pump();
    bool progress = false;
    for (auto *f : members) {
        progress |= f->pump();
        progress |= f->flush();
        progress |= f->publishSync();
    }
    return progress;
}

bool
Fabric::pump()
{
    panic_if(quiesced, "%s: receive poll after terminal quiesce", name());
    bool progress = false;
    // Fair: consume at most a bounded ringful from one input per pass.
    for (unsigned i = 0; i < links.size(); ++i) {
        auto &l = *links[i];
        if (l.peer) {
            auto &q = l.incomingLocal;
            while (!q.empty() && q.front().when <= now()) {
                const auto &d = q.front();
                panic_if(d.when != now(), "%s: late local input", name());
                if (d.flit.empty()) acceptCredit(i, d.channel);
                else receiveFlit(i, d.flit.data());
                q.pop_front();
                progress = true;
            }
            continue;
        }
        // A previously observed future head cannot be consumed or overtaken.
        // An empty ring alone never grants permission to advance.
        if (fast && sync && SimbricksBaseIfInTimestamp(&l.interface) > now()) {
            if (profiling) ++skipped;
            continue;
        }
        for (unsigned n = 0; n < ringEntries; ++n) {
            if (profiling) ++polls;
            auto *in = SimbricksBaseIfInPoll(&l.interface, now());
            if (!in) break;
            const uint8_t ty = SimbricksBaseIfInType(&l.interface, in);
            fatal_if(ty == SIMBRICKS_PROTO_MSG_TYPE_TERMINATE,
                     "%s: peer terminated before coordinated stop", name());
            fatal_if(sync && in->header.timestamp < now(),
                     "%s: late CXL message on link %u: %llu < %llu", name(), i,
                     (unsigned long long)in->header.timestamp,
                     (unsigned long long)now());
            Message message{};
            if (ty == PackedFlit) {
                fatal_if(!packedMode, "%s: packed FLIT on legacy link", name());
                receiveFlit(i, in);
                SimbricksBaseIfInDone(&l.interface, in);
                progress = true;
                continue;
            }
            if (ty != SIMBRICKS_PROTO_MSG_TYPE_SYNC) {
                const auto *src = reinterpret_cast<volatile const uint8_t *>(in);
                auto *dst = reinterpret_cast<uint8_t *>(&message);
                for (size_t b = 0; b < sizeof(Message); ++b) dst[b] = src[b];
                message.own_type = ty;
            }
            SimbricksBaseIfInDone(&l.interface, in);
            progress = true;
            if (ty == SIMBRICKS_PROTO_MSG_TYPE_SYNC) {
                ++l.syncReceived;
            } else if (ty == Credit) {
                fatal_if(message.context != 1, "%s: invalid credit", name());
                acceptCredit(i, message.flags);
            } else {
                const unsigned channel = messagePool(ty);
                fatal_if(l.rxUsed[channel] >= depth,
                         "%s: invalid CXL message or input overflow", name());
                ++l.rxUsed[channel];
                l.peakRxUsed[channel] = std::max<uint64_t>(l.peakRxUsed[channel], l.rxUsed[channel]);
                ++l.received;
                staged.push_back({i, l.arrival++, message});
                trace("wire_recv", i, message);
            }
        }
    }
    return progress;
}

bool
Fabric::publishSync()
{
    panic_if(quiesced, "%s: synchronization after terminal quiesce", name());
    if (!sync) return false;
    bool progress = false;
    for (auto &ptr : links) {
        auto &l = *ptr;
        if (l.nextSync <= now() && l.pending.empty() &&
            !SimbricksBaseIfOutSync(&l.interface, now())) {
            ++l.syncSent;
            l.nextSync = SimbricksBaseIfOutNextSync(&l.interface);
            panic_if(l.nextSync <= now(), "%s: nonadvancing SYNC deadline", name());
            progress = true;
        }
    }
    return progress;
}

void
Fabric::flushBlocking()
{
    const auto start = Clock::now();
    for (;;) {
        flush();
        bool pending = false;
        for (const auto &l : links) pending |= !l->pending.empty();
        if (!pending) return;
        const bool progress = progressInputs();
        fatal_if(expired(start, wallTimeoutMs),
                 "%s: wall timeout waiting for output ring at tick %llu", name(),
                 (unsigned long long)curTick());
        if (!progress) std::this_thread::yield();
    }
}

void
Fabric::dispatch()
{
    if (dispatching) return;
    dispatching = true;
    while (!staged.empty()) {
        std::vector<Staged> batch;
        batch.swap(staged);
        std::stable_sort(batch.begin(), batch.end(), [](const auto &a, const auto &b) {
            if (a.message.timestamp != b.message.timestamp)
                return a.message.timestamp < b.message.timestamp;
            if (a.link != b.link) return a.link < b.link;
            return a.order < b.order;
        });
        for (const auto &item : batch) {
            if (item.context) onCell(item.link, item.context, item.index, item.message);
            else onMessage(item.link, item.message);
        }
    }
    dispatching = false;
}

void
Fabric::scheduleSync()
{
    if (!sync || !started) return;
    Tick next = MaxTick;
    for (const auto &l : links)
        if (!l->peer) next = std::min(next, l->nextSync + origin);
    if (next == MaxTick) return;
    next = std::max(next, curTick());
    if (!syncEvent.scheduled()) schedule(syncEvent, next);
    else if (syncEvent.when() != next) reschedule(syncEvent, next);
}

void
Fabric::processSync()
{
    const auto wall = wallNow();
    const auto start = Clock::now();
    for (;;) {
        flush();
        publishSync();
        bool due = false;
        for (const auto &l : links) due |= l->nextSync <= now();
        if (!due) break;
        const bool progress = progressInputs();
        fatal_if(expired(start, wallTimeoutMs), "%s: SYNC ring wall timeout", name());
        if (!progress) std::this_thread::yield();
    }
    scheduleSync();
    if (profiling) syncNs += wallNow() - wall;
}

void
Fabric::partitionGate()
{
    // Never wait inside a single member's gate. A time step is safe only
    // after *all* boundary heads are in the future and local inputs drained.
    const auto start = Clock::now();
    const auto wall = wallNow();
    ++gateCount;
    Tick next;
    for (;;) {
        const bool progress = progressInputs();
        next = MaxTick;
        for (auto *f : members) {
            for (auto &l : f->links) {
                if (!l->peer)
                    next = std::min<Tick>(next, SimbricksBaseIfInTimestamp(&l->interface));
                else if (!l->incomingLocal.empty())
                    next = std::min(next, l->incomingLocal.front().when);
            }
        }
        if (next > now()) break;
        fatal_if(expired(start, wallTimeoutMs), "%s: partition gate timeout", name());
        if (!progress) gateYield();
    }
    panic_if(next == MaxTick || next > MaxTick - origin, "%s: no next gate", name());
    schedule(gateEvent, origin + next);
    if (profiling) gateNs += wallNow() - wall;
    const auto before = wallNow();
    for (auto *f : members) {
        f->dispatch();
        f->flushBlocking();
        f->scheduleSync();
    }
    if (profiling) dispatchNs += wallNow() - before;
}

void
Fabric::processGate()
{
    if (grouped) return partitionGate();
    const auto wall = wallNow();
    ++gateCount;
    const auto start = Clock::now();
    Tick next = now() + interval;
    for (;;) {
        const bool progress = progressInputs();
        flush();
        publishSync();
        if (!sync) break;
        bool safe = true;
        next = MaxTick;
        for (const auto &l : links) {
            const Tick upper = SimbricksBaseIfInTimestamp(&l->interface);
            if (upper <= now()) safe = false;
            else next = std::min(next, upper);
        }
        if (safe) break;
        fatal_if(expired(start, wallTimeoutMs),
                 "%s: waiting for peer permission timed out at tick %llu", name(),
                 (unsigned long long)curTick());
        if (!progress) gateYield();
    }
    if (profiling) gateNs += wallNow() - wall;
    const auto before = wallNow();
    dispatch();
    flushBlocking();
    scheduleSync();
    if (profiling) dispatchNs += wallNow() - before;
    panic_if(next <= now() || next > MaxTick - origin,
             "%s: invalid next input gate", name());
    schedule(gateEvent, origin + next);
}

void
Fabric::pollFunctional()
{
    panic_if(quiesced, "%s: functional poll after terminal quiesce", name());
    panic_if(sync, "%s: functional poll with synchronization enabled", name());
    const auto start = Clock::now();
    while (!pump()) {
        flush();
        fatal_if(expired(start, wallTimeoutMs),
                 "%s: functional response wall timeout", name());
        std::this_thread::yield();
    }
    dispatch();
    flushBlocking();
}

void
Fabric::quiesceTransport()
{
    // Called from Python only after the final top-level simulate() returns.
    // Keep the mappings alive for normal destruction, but never wait on a
    // peer again while m5.drain() runs this process's remaining DDR events.
    panic_if(!started || quiesced || dispatching ||
             !modelIdle() || !transportIdle(),
             "%s: terminal quiesce requires a started, idle fabric", name());
    for (const auto &l : links) {
        for (unsigned c = 0; c < creditPools; ++c)
            panic_if(l->credits[c] != l->peerDepth,
                     "%s: terminal quiesce with outstanding peer credits", name());
    }
    if (syncEvent.scheduled()) deschedule(syncEvent);
    if (gateEvent.scheduled()) deschedule(gateEvent);
    if (stopEvent.scheduled()) deschedule(stopEvent);
    if (flitEvent.scheduled()) deschedule(flitEvent);
    started = false;
    quiesced = true;
}

bool
Fabric::transportIdle() const
{
    if (!staged.empty()) return false;
    for (const auto &l : links) {
        if (!l->incomingLocal.empty() || !l->pending.empty() || !l->packQueue.empty() || l->serializing ||
            l->packer.hasPending() || !l->decoder.idle()) return false;
        for (unsigned c = 0; c < creditPools; ++c)
            if (l->rxUsed[c] || l->reserved[c] ||
                l->credits[c] != l->peerDepth) return false;
    }
    return true;
}

void
Fabric::checkStop()
{
    if (!stopScheduled) {
        std::ifstream file(stopFile);
        if (file) {
            Tick stop;
            fatal_if(!(file >> stop), "%s: stop file must contain a Tick", name());
            if (sync) {
                fatal_if(stop <= now() || stop > MaxTick - origin,
                         "%s: coordinated relative stop tick already passed or overflows", name());
                fatal_if(!modelIdle() || !transportIdle(),
                         "%s: requested coordinated stop before fabric drained", name());
                exitSimLoop("CXL fabric coordinated stop", 0, origin + stop);
                stopScheduled = true;
            } else if (modelIdle() && transportIdle()) {
                exitSimLoop("CXL fabric coordinated stop");
                stopScheduled = true;
            }
        }
    }
    if (!stopScheduled) schedule(stopEvent, curTick() + 1000000);
}

void
Fabric::trace(const std::string &event, unsigned link, const Message &m, Tick aux)
{
    if (profiling && (event == "host_accept" || event == "host_complete")) {
        marks.push_back({now(), m.transaction, wallNow(), gateNs, yieldNs,
                         syncNs, flitNs, dispatchNs, event == "host_accept"});
    }
    if (!traceStream.is_open()) return;
    traceStream << "{\"event\":\"" << event << "\",\"tick\":" << curTick()
        << ",\"relative_tick\":" << relativeTick()
        << ",\"link\":" << link << ",\"txn\":" << m.transaction
        << ",\"host\":" << m.host << ",\"address\":" << m.address
        << ",\"length\":" << m.length << ",\"aux\":" << aux
        << ",\"type\":" << unsigned(type(m));
    if (wireVersion >= 2) {
        traceStream << ",\"spid\":" << (m.host & 0xffff)
            << ",\"dpid\":" << (m.host >> 16)
            << ",\"ld_id\":" << (m.context & 0xffff)
            << ",\"opcode\":" << ((m.context >> 16) & 0xff)
            << ",\"channel\":" << ((m.context >> 24) & 0xff)
            << ",\"format\":" << m.flags << ",\"flit_bytes\":"
            << (packedMode ? 0 : 256)
            << ",\"status\":" << m.status
            << ",\"coherent\":" << ((m.context >> 32) & 1)
            << ",\"exclusive\":" << ((m.context >> 33) & 1)
            << ",\"bi_id\":" << ((m.context >> 40) & 0xfff)
            << ",\"bi_tag\":" << ((m.context >> 52) & 0xfff);
    }
    traceStream << "}\n";
    traceStream.flush();
}

std::string
Fabric::profileJson() const
{
    std::ostringstream out;
    out << "{\"gate_ns\":" << gateNs << ",\"yield_ns\":" << yieldNs
        << ",\"sync_ns\":" << syncNs << ",\"flit_ns\":" << flitNs
        << ",\"dispatch_ns\":" << dispatchNs << ",\"polls\":" << polls
        << ",\"skipped_inputs\":" << skipped << ",\"yields\":" << retries
        << ",\"flit_callbacks\":" << flitCalls << ",\"previews\":" << previews
        << ",\"marks\":[";
    bool comma = false;
    for (const auto &m : marks) {
        if (comma) out << ',';
        comma = true;
        out << '[' << m.tick << ',' << m.tag << ',' << m.begin << ',' << m.wall
            << ',' << m.gate << ',' << m.yield << ',' << m.sync << ',' << m.flit
            << ',' << m.dispatch << ']';
    }
    out << "]}";
    return out.str();
}

std::string
Fabric::transportJson() const
{
    std::ostringstream out;
    out << '{';
    if (profiling) out << "\"profile\":" << profileJson() << ',';
    out << "\"sync\":" << (sync ? "true" : "false")
        << ",\"origin_tick\":" << origin
        << ",\"relative_tick\":" << relativeTick()
        << ",\"protocol_version\":" << wireVersion
        << ",\"flit_mode\":\"" << (packedMode ? "packed" : "legacy") << "\""
        << ",\"pack_policy\":\"" << packPolicy << "\""
        << ",\"rx_dispatch\":\"" << rxDispatch << "\""
        << ",\"rx_dispatch_scope\":\"host-only-same-flit\""
        << ",\"pack_timeout_ticks\":" << packTimeout
        << ",\"flit_latency_ticks\":" << flitLatency
        << ",\"credit_channels\":" << creditPools
        << ",\"quiesced\":" << (quiesced ? "true" : "false")
        << ",\"gate_events\":" << gateCount << ",\"links\":[";
    for (unsigned i = 0; i < links.size(); ++i) {
        if (i) out << ',';
        const auto &l = *links[i];
        out << "{\"sent\":" << l.sent << ",\"received\":" << l.received
            << ",\"actual_flits_sent\":" << (packedMode ? l.flitsSent : l.sent)
            << ",\"actual_flits_received\":" << (packedMode ? l.flitsReceived : l.received)
            << ",\"flit_wire_bytes\":" << 256 * (packedMode ? l.flitsSent : l.sent)
            << ",\"packed_messages\":" << l.packedMessages
            << ",\"slot_occupied\":" << l.occupiedSlots
            << ",\"slot_header\":" << l.headerSlots
            << ",\"slot_data\":" << l.dataSlots
            << ",\"slot_trailer\":" << l.trailerSlots
            << ",\"carry_flits\":" << l.carryFlits
            << ",\"packing_wait_ticks\":" << l.packingWait
            << ",\"peak_pack_queue_messages\":" << l.peakPackQueue
            << ",\"sync_sent\":" << l.syncSent
            << ",\"sync_received\":" << l.syncReceived
            << ",\"credit_sent\":" << l.creditSent
            << ",\"credit_received\":" << l.creditReceived
            << ",\"tx_credits\":" <<
                std::accumulate(l.credits.begin(), l.credits.end(), 0U)
            << ",\"rx_used\":" <<
                std::accumulate(l.rxUsed.begin(), l.rxUsed.end(), 0U)
            << ",\"reserved\":" <<
                std::accumulate(l.reserved.begin(), l.reserved.end(), 0U);
        if (wireVersion >= 2) {
            out << ",\"channels\":[";
            for (unsigned c = 0; c < creditPools; ++c) {
                if (c) out << ',';
                out << "{\"channel\":" << c << ",\"tx_credits\":" << l.credits[c]
                    << ",\"rx_used\":" << l.rxUsed[c]
                    << ",\"peak_rx_used\":" << l.peakRxUsed[c]
                    << ",\"credit_blocked_attempts\":" << l.creditBlockedAttempts[c]
                    << ",\"reserved\":" << l.reserved[c] << '}';
            }
            out << ']';
        }
        out << '}';
    }
    out << "]}";
    return out.str();
}

} // namespace gem5::simbricks::cxl
