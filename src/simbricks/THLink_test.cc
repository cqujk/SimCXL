#include "simbricks/THLink_test.hh"

#include <algorithm>
#include <chrono>
#include <sstream>
#include <thread>

#include "base/logging.hh"
#include "sim/system.hh"

namespace gem5::simbricks::THLink
{

FabricTest::FabricTest(const SimBricksTHLinkFabricTestParams &p)
    : SimObject(p), port(name() + ".port", *this), hostId(p.host_id),
      baseAddress(p.base_address), windowSize(p.window_size),
      transactions(p.transactions), boundaryOffset(p.boundary_offset),
      accessSize(p.access_size), firstRequest(p.first_request),
      burstStart(p.burst_start), requestInterval(p.request_interval), readStart(p.read_start),
      destinationOrder(p.destination_order), targetWindowBases(p.target_window_bases),
      expectedFirstResponse(p.expected_first_response),
      requireRetry(p.require_retry), responseStall(p.response_stall),
      pauseWallMs(p.pause_wall_ms),
      requestorId(p.system->getRequestorId(this)),
      sendEvent([this] { drive(); }, name() + ".send"),
      burstEvent([this] { beginBurst(); }, name() + ".burst"),
      pauseEvent([this] { pause(); }, name() + ".pause"),
      responseRetryEvent([this] { retryResponse(); }, name() + ".response_retry")
{
    fatal_if(!transactions || transactions > 30000,
             "THLink test transaction count must be in [1,30000]");
    fatal_if(windowSize < (transactions + 2) * 64 ||
             baseAddress > MaxAddr - windowSize,
             "THLink test address window is too small or overflows");
    fatal_if(!accessSize || accessSize > 64,
             "THLink test access_size must be in [1,64]");
    const Addr edgeSpan = ((transactions + 3) / 4 + 1) * 64;
    fatal_if(boundaryOffset &&
             (boundaryOffset % 64 || boundaryOffset < edgeSpan ||
              boundaryOffset >= windowSize || windowSize - boundaryOffset < edgeSpan),
             "THLink test boundary must leave room on both sides");
    fatal_if(!firstRequest || burstStart <= firstRequest,
             "THLink test requires a nonzero initial time before the burst");
    fatal_if(destinationOrder != "legacy" && destinationOrder != "alternating" &&
             destinationOrder != "grouped" && destinationOrder != "round-robin",
             "unknown THLink destination order");
    const bool twoWindows = destinationOrder == "alternating" || destinationOrder == "grouped";
    fatal_if(twoWindows && (!boundaryOffset || transactions % 2),
             "controlled destination order requires two windows and an even count");
    fatal_if(twoWindows &&
             (boundaryOffset < (transactions/2+1)*64 ||
              windowSize-boundaryOffset < (transactions/2+1)*64),
             "controlled destination order exceeds an HDM window");
    fatal_if(destinationOrder == "round-robin" &&
             (targetWindowBases.empty() || targetWindowBases.size() > 32 ||
              transactions < targetWindowBases.size()),
             "round-robin source needs 1..32 targets and at least one request per target");
    fatal_if(destinationOrder != "round-robin" && !targetWindowBases.empty(),
             "target windows require round-robin order");
    for (const Addr base : targetWindowBases) {
        fatal_if((base & 63) || base < baseAddress || base >= baseAddress + windowSize ||
                 (transactions + 1ULL)*64 > baseAddress + windowSize - base,
                 "round-robin target is unaligned or outside the source span");
    }
    fatal_if(requestInterval && requestInterval > (MaxTick-burstStart)/transactions,
             "THLink test issue schedule overflows");
    fatal_if(readStart && readStart <= burstStart + (transactions-1)*requestInterval,
             "fixed read start must follow the intended write stream");
}

Port &
FabricTest::getPort(const std::string &port_name, PortID idx)
{
    if (port_name == "port")
        return port;
    return SimObject::getPort(port_name, idx);
}

void
FabricTest::init()
{
    SimObject::init();
    fatal_if(!port.isConnected(), "THLink fabric tester is unconnected");
}

void
FabricTest::startup()
{
    startTick = curTick();
    schedule(sendEvent, startTick + firstRequest);
    schedule(burstEvent, startTick + burstStart);
    if (pauseWallMs)
        schedule(pauseEvent, startTick + firstRequest + firstRequest / 20);
}

Addr
FabricTest::address(unsigned index) const
{
    if (destinationOrder == "round-robin")
        return targetWindowBases[index % targetWindowBases.size()] +
            (index / targetWindowBases.size() + 1ULL) * 64;
    if (destinationOrder != "legacy") {
        const bool far = destinationOrder == "alternating" ? index % 2 :
            index >= transactions / 2;
        const unsigned line = destinationOrder == "alternating" ? index / 2 :
            index % (transactions / 2);
        return baseAddress + (far ? boundaryOffset : 0) + (line + 1) * 64;
    }
    if (boundaryOffset) {
        const unsigned pair = index / 2;
        if (pair & 1)
            return index & 1 ? baseAddress + boundaryOffset + (pair / 2) * 64
                : baseAddress + boundaryOffset - (pair / 2 + 1) * 64;
        return index & 1 ? baseAddress + windowSize - (pair / 2 + 1) * 64
            : baseAddress + (pair / 2 + 1) * 64;
    }
    // The hosts use identical HPAs, including both ends of the THLink window.
    return index & 1 ? baseAddress + windowSize - (index / 2 + 1) * 64
                     : baseAddress + (index / 2 + 1) * 64;
}

uint8_t
FabricTest::referenceByte(unsigned host, unsigned index, unsigned byte)
{
    return static_cast<uint8_t>(31 + host * 97 + index * 19 + byte * 7);
}

unsigned
FabricTest::dataIndex(unsigned index) const
{
    // Controlled orders write identical bytes to identical addresses; only
    // the temporal permutation and therefore Tag/address association changes.
    return destinationOrder == "alternating" ?
        index / 2 + (index % 2) * (transactions / 2) : index;
}

uint32_t
FabricTest::checksum(PacketPtr packet)
{
    uint32_t hash = 2166136261u;
    const auto *data = packet->getConstPtr<uint8_t>();
    for (unsigned i = 0; i < packet->getSize(); ++i) {
        hash ^= data[i];
        hash *= 16777619u;
    }
    return hash;
}

const char *
FabricTest::phaseName(Phase p)
{
    switch (p) {
      case Phase::Initial: return "initial";
      case Phase::Writes: return "write";
      case Phase::Reads: return "read";
      case Phase::Waiting: return "waiting";
      case Phase::Done: return "done";
    }
    panic("Unknown THLink test phase");
}

void
FabricTest::drive()
{
    while (phase == Phase::Initial ||
           (phase == Phase::Writes && writesSent < transactions) ||
           (phase == Phase::Reads && readsSent < transactions)) {
        if (phase != Phase::Initial && requestInterval) {
            const unsigned index = phase == Phase::Writes ? writesSent : readsSent;
            const Tick intended = phaseStart + index * requestInterval;
            if (curTick() < intended) {
                panic_if(sendEvent.scheduled(), "duplicate paced issue event");
                schedule(sendEvent, intended);
                return;
            }
        }
        if (!pending) {
            const unsigned index = phase == Phase::Writes ? writesSent : readsSent;
            pendingMetadata = {phase, index,
                               phase == Phase::Initial ? baseAddress : address(index)};
            auto request = std::make_shared<Request>(pendingMetadata.address, accessSize,
                                                     Request::Flags(), requestorId);
            request->setContext(hostId);
            pending = new Packet(request,
                                 phase == Phase::Writes ? MemCmd::WriteReq
                                                       : MemCmd::ReadReq);
            pending->allocate();
            for (unsigned i = 0; i < accessSize; ++i)
                pending->getPtr<uint8_t>()[i] = phase == Phase::Writes
                    ? referenceByte(hostId, dataIndex(index), i) : 0;
        }
        PacketPtr packet = pending;
        const Metadata metadata = pendingMetadata;
        outstanding.emplace(packet, metadata);
        if (!port.sendTimingReq(packet)) {
            outstanding.erase(packet);
            ++rejected;
            records.push_back({"reject", metadata, curTick(), checksum(packet)});
            return;
        }
        pending = nullptr;
        ++sent;
        maxOutstanding = std::max(maxOutstanding,
                                  static_cast<unsigned>(outstanding.size()));
        records.push_back({"tx", metadata, curTick(), checksum(packet)});
        if (phase == Phase::Initial)
            phase = Phase::Waiting;
        else if (phase == Phase::Writes)
            ++writesSent;
        else
            ++readsSent;
    }
}

void
FabricTest::beginBurst()
{
    panic_if(initialCompleted != 1 || phase != Phase::Waiting,
             "THLink test initial read did not finish before its write burst");
    phase = Phase::Writes;
    phaseStart = curTick();
    drive();
}

bool
FabricTest::receive(PacketPtr packet)
{
    const auto found = outstanding.find(packet);
    panic_if(found == outstanding.end(), "THLink test received an unknown response");
    const Metadata metadata = found->second;
    panic_if(packet->isError() || !packet->isResponse() || packet->getSize() != accessSize ||
             packet->getAddr() != metadata.address,
             "THLink test received an invalid/error response");
    panic_if((metadata.phase == Phase::Writes) != packet->isWrite(),
             "THLink test response command differs from its request");
    if (metadata.phase == Phase::Writes && responseStall && !responseRejects) {
        ++responseRejects;
        responseWaiting = true;
        records.push_back({"rx_reject", metadata, curTick(), checksum(packet)});
        schedule(responseRetryEvent, curTick() + responseStall);
        return false;
    }
    panic_if(responseWaiting, "THLink test received response before granting its retry");
    if (metadata.phase != Phase::Writes) {
        const auto *data = packet->getConstPtr<uint8_t>();
        for (unsigned i = 0; i < accessSize; ++i) {
            const uint8_t expected = metadata.phase == Phase::Initial ? 0
                : referenceByte(hostId, dataIndex(metadata.index), i);
            panic_if(data[i] != expected,
                     "THLink host %u phase %s index %u byte %u has %u, expected %u",
                     hostId, phaseName(metadata.phase), metadata.index, i,
                     static_cast<unsigned>(data[i]), static_cast<unsigned>(expected));
        }
    }
    records.push_back({"rx", metadata, curTick(), checksum(packet)});
    outstanding.erase(found);
    if (metadata.phase == Phase::Initial) {
        ++initialCompleted;
        firstResponse = curTick();
        panic_if(expectedFirstResponse &&
                 firstResponse != startTick + expectedFirstResponse,
                 "THLink host %u first response at %llu, expected %llu", hostId,
                 static_cast<unsigned long long>(firstResponse),
                 static_cast<unsigned long long>(startTick + expectedFirstResponse));
    } else if (metadata.phase == Phase::Writes) {
        ++writesCompleted;
        if (writesCompleted == transactions) {
            panic_if(writesSent != transactions || pending,
                     "THLink test completed writes that were not all accepted");
            phase = Phase::Reads;
            panic_if(readStart && curTick() >= startTick + readStart,
                     "writes did not drain before fixed read phase");
            phaseStart = readStart ? startTick + readStart : curTick();
            schedule(sendEvent, phaseStart);
        }
    } else {
        ++readsCompleted;
        if (readsCompleted == transactions)
            phase = Phase::Done;
    }
    delete packet;
    return true;
}

void
FabricTest::retry()
{
    panic_if(!pending, "THLink tester received an unsolicited request retry");
    ++retries;
    drive();
}

void
FabricTest::retryResponse()
{
    panic_if(!responseWaiting, "THLink test response-retry event without a rejection");
    responseWaiting = false;
    ++responseRetries;
    port.sendRetryResp();
}

void
FabricTest::pause()
{
    paused = true;
    std::this_thread::sleep_for(std::chrono::milliseconds(pauseWallMs));
}

bool
FabricTest::TestPort::recvTimingResp(PacketPtr packet)
{
    return owner.receive(packet);
}

void
FabricTest::TestPort::recvReqRetry()
{
    owner.retry();
}

std::string
FabricTest::result() const
{
    panic_if(phase != Phase::Done || initialCompleted != 1 ||
             writesSent != transactions || readsSent != transactions ||
             writesCompleted != transactions || readsCompleted != transactions ||
             sent != 1 + 2 * transactions || pending || !outstanding.empty() ||
             responseWaiting || responseRetryEvent.scheduled(),
             "THLink test incomplete: sent=%u initial=%u writes=%u/%u reads=%u/%u",
             sent, initialCompleted, writesCompleted, writesSent,
             readsCompleted, readsSent);
    panic_if(requireRetry && (!rejected || !retries),
             "THLink test did not exercise rejected requests and retries");
    panic_if(retries != rejected,
             "THLink test has unmatched request rejections and retries");
    panic_if(responseStall && (responseRejects != 1 || responseRetries != 1),
             "THLink test did not exercise response backpressure and retry");
    panic_if(pauseWallMs && !paused, "THLink test did not reach its wall pause");
    std::ostringstream out;
    out << "{\"host\":" << hostId << ",\"start_tick\":" << startTick
        << ",\"stop_tick\":" << curTick() << ",\"sent\":" << sent
        << ",\"initial_completed\":" << initialCompleted
        << ",\"writes_completed\":" << writesCompleted
        << ",\"reads_completed\":" << readsCompleted
        << ",\"first_response\":" << firstResponse
        << ",\"rejected\":" << rejected << ",\"retries\":" << retries
        << ",\"response_rejects\":" << responseRejects
        << ",\"response_retries\":" << responseRetries
        << ",\"max_outstanding\":" << maxOutstanding
        << ",\"request_interval_ticks\":" << requestInterval
        << ",\"read_start_ticks\":" << readStart
        << ",\"destination_order\":\"" << destinationOrder << "\""
        << ",\"target_window_count\":" << targetWindowBases.size()
        << ",\"outstanding\":" << outstanding.size() << ",\"events\":[";
    for (size_t i = 0; i < records.size(); ++i) {
        if (i)
            out << ',';
        const auto &r = records[i];
        out << "{\"kind\":\"" << r.kind << "\",\"phase\":\""
            << phaseName(r.metadata.phase) << "\",\"index\":" << r.metadata.index
            << ",\"tick\":" << r.tick << ",\"address\":" << r.metadata.address
            << ",\"length\":" << accessSize << ",\"checksum\":" << r.checksum << '}';
    }
    out << "]}";
    return out.str();
}

} // namespace gem5::simbricks::THLink
