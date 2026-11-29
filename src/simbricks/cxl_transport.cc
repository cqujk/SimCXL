#include "simbricks/cxl_transport.hh"

#include <algorithm>
#include <chrono>
#include <cstdlib>
#include <cstring>
#include <limits>
#include <numeric>
#include <sstream>
#include <thread>
#include <unistd.h>

#include "base/logging.hh"
#include "sim/core.hh"
#include "sim/sim_exit.hh"

namespace gem5::simbricks::cxl
{
namespace {
constexpr uint64_t Magic = 0x43584c5342463031ULL;
constexpr uint64_t Protocol = 0x43584c4d454d0001ULL;
using Clock = std::chrono::steady_clock;
bool expired(Clock::time_point start, uint64_t timeout)
{
    return Clock::now() - start > std::chrono::milliseconds(timeout);
}
}

Fabric::Fabric(const SimObjectParams &p, Tick link_latency, Tick sync_interval,
               unsigned queue_depth, unsigned ring_entries, bool sync_,
               const std::string &trace_path, const std::string &stop_file,
               Tick wall_timeout_ms, unsigned protocol_version)
    : SimObject(p), latency(link_latency), interval(sync_interval),
      depth(queue_depth), ringEntries(ring_entries), sync(sync_),
      wireVersion(protocol_version), creditPools(protocol_version == 1 ? 1 : 4),
      stopFile(stop_file), wallTimeoutMs(wall_timeout_ms),
      syncEvent([this] { processSync(); }, name() + ".sync", false, -80),
      gateEvent([this] { processGate(); }, name() + ".io", false, -70),
      stopEvent([this] { checkStop(); }, name() + ".stop")
{
    fatal_if(!latency || !interval || (sync && interval > latency),
             "%s: require L>0 and I>0, and I<=L for synchronization", name());
    // Future SYNCs cannot be consumed until virtual time catches up. Reserve
    // space for every synchronization interval within one link latency too.
    fatal_if(wireVersion != 1 && wireVersion != 2,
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

Fabric::~Fabric()
{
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
    std::vector<SimBricksBaseIfEstablishData> handshakes;
    for (auto &ptr : links) {
        auto &l = *ptr;
        SimbricksBaseIfParams p;
        SimbricksBaseIfDefaultParams(&p);
        p.sock_path = l.socket.c_str();
        p.sync_mode = sync ? kSimbricksBaseIfSyncRequired :
                            kSimbricksBaseIfSyncDisabled;
        p.link_latency = latency;
        p.sync_interval = interval;
        p.in_num_entries = p.out_num_entries = ringEntries;
        p.in_entries_size = p.out_entries_size = sizeof(Message);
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
        } else {
            fatal_if(SimbricksBaseIfConnect(&l.interface),
                     "%s: connect failed: %s", name(), l.socket);
        }
        l.outgoing = {Magic, wireVersion, l.role, sizeof(Message), depth,
                      latency, interval, sync ? 1U : 0U, 0x01020304,
                      {wireVersion == 1 ? 0U : creditPools, 0}};
        handshakes.push_back({&l.interface, &l.outgoing, sizeof(Intro),
                              &l.incoming, sizeof(Intro)});
    }
    fatal_if(SimBricksBaseIfEstablish(handshakes.data(), handshakes.size()),
             "%s: fabric handshake failed", name());
    for (unsigned i = 0; i < links.size(); ++i) {
        auto &l = *links[i];
        const auto &intro = l.incoming;
        fatal_if(handshakes[i].rx_intro_len != sizeof(Intro) ||
                 intro.magic != Magic || intro.version != wireVersion ||
                 intro.role != l.peerRole || intro.messageSize != sizeof(Message) ||
                 intro.rxDepth != depth || intro.latency != latency ||
                 intro.interval != interval || intro.sync != unsigned(sync) ||
                 intro.endian != 0x01020304 ||
                 intro.reserved[0] != (wireVersion == 1 ? 0U : creditPools),
                 "%s: incompatible CXL fabric peer on link %u", name(), i);
        auto &b = l.interface;
        fatal_if(b.in_elen != sizeof(Message) || b.out_elen != sizeof(Message) ||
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
    schedule(gateEvent, curTick());
    if (!stopFile.empty()) schedule(stopEvent, curTick() + 1000000);
}

Tick Fabric::now() const { return curTick() - origin; }

unsigned
Fabric::messagePool(uint8_t kind) const
{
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
    if (!l.credits[channel]) return false;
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
    l.pending.push_back(message);
    flushBlocking();
    scheduleSync();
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
            if (sync) l.nextSync = SimbricksBaseIfOutNextSync(&l.interface);
            progress = true;
        }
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
        for (unsigned n = 0; n < ringEntries; ++n) {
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
                const unsigned channel = message.flags;
                fatal_if(message.context != 1 || channel >= creditPools ||
                         l.credits[channel] >= l.peerDepth,
                         "%s: invalid/duplicate data credit", name());
                ++l.credits[channel];
                ++l.creditReceived;
                onCredit(i);
            } else {
                const unsigned channel = messagePool(ty);
                fatal_if(l.rxUsed[channel] >= depth,
                         "%s: invalid CXL message or input overflow", name());
                ++l.rxUsed[channel];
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
        const bool progress = pump();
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
        for (const auto &item : batch) onMessage(item.link, item.message);
    }
    dispatching = false;
}

void
Fabric::scheduleSync()
{
    if (!sync || !started) return;
    Tick next = MaxTick;
    for (const auto &l : links) next = std::min(next, l->nextSync + origin);
    next = std::max(next, curTick());
    if (!syncEvent.scheduled()) schedule(syncEvent, next);
    else if (syncEvent.when() != next) reschedule(syncEvent, next);
}

void
Fabric::processSync()
{
    const auto start = Clock::now();
    for (;;) {
        flush();
        publishSync();
        bool due = false;
        for (const auto &l : links) due |= l->nextSync <= now();
        if (!due) break;
        const bool progress = pump();
        fatal_if(expired(start, wallTimeoutMs), "%s: SYNC ring wall timeout", name());
        if (!progress) std::this_thread::yield();
    }
    scheduleSync();
}

void
Fabric::processGate()
{
    ++gateCount;
    const auto start = Clock::now();
    Tick next = now() + interval;
    for (;;) {
        const bool progress = pump();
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
        if (!progress) std::this_thread::yield();
    }
    dispatch();
    flushBlocking();
    scheduleSync();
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
    started = false;
    quiesced = true;
}

bool
Fabric::transportIdle() const
{
    if (!staged.empty()) return false;
    for (const auto &l : links) {
        if (!l->pending.empty()) return false;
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
                fatal_if(stop <= curTick(), "%s: coordinated stop tick already passed", name());
                fatal_if(!modelIdle() || !transportIdle(),
                         "%s: requested coordinated stop before fabric drained", name());
                exitSimLoop("CXL fabric coordinated stop", 0, stop);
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
    if (!traceStream) return;
    traceStream << "{\"event\":\"" << event << "\",\"tick\":" << curTick()
        << ",\"link\":" << link << ",\"txn\":" << m.transaction
        << ",\"host\":" << m.host << ",\"address\":" << m.address
        << ",\"length\":" << m.length << ",\"aux\":" << aux
        << ",\"type\":" << unsigned(type(m));
    if (wireVersion == 2) {
        traceStream << ",\"spid\":" << (m.host & 0xffff)
            << ",\"dpid\":" << (m.host >> 16)
            << ",\"ld_id\":" << (m.context & 0xffff)
            << ",\"opcode\":" << ((m.context >> 16) & 0xff)
            << ",\"channel\":" << ((m.context >> 24) & 0xff)
            << ",\"format\":" << m.flags << ",\"flit_bytes\":256"
            << ",\"status\":" << m.status;
    }
    traceStream << "}\n";
    traceStream.flush();
}

std::string
Fabric::transportJson() const
{
    std::ostringstream out;
    out << "{\"sync\":" << (sync ? "true" : "false")
        << ",\"protocol_version\":" << wireVersion
        << ",\"credit_channels\":" << creditPools
        << ",\"quiesced\":" << (quiesced ? "true" : "false")
        << ",\"gate_events\":" << gateCount << ",\"links\":[";
    for (unsigned i = 0; i < links.size(); ++i) {
        if (i) out << ',';
        const auto &l = *links[i];
        out << "{\"sent\":" << l.sent << ",\"received\":" << l.received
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
        if (wireVersion == 2) {
            out << ",\"channels\":[";
            for (unsigned c = 0; c < creditPools; ++c) {
                if (c) out << ',';
                out << "{\"channel\":" << c << ",\"tx_credits\":" << l.credits[c]
                    << ",\"rx_used\":" << l.rxUsed[c]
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
