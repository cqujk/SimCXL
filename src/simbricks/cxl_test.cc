#include "simbricks/cxl_test.hh"

#include <algorithm>
#include <chrono>
#include <sstream>
#include <thread>

#include "base/logging.hh"
#include "sim/system.hh"

namespace gem5::simbricks::cxl
{

FabricTest::FabricTest(const SimBricksCXLFabricTestParams &p)
    : SimObject(p), port(name() + ".port", *this), hostId(p.host_id),
      baseAddress(p.base_address), windowSize(p.window_size),
      transactions(p.transactions), boundaryOffset(p.boundary_offset),
      accessSize(p.access_size), firstRequest(p.first_request),
      burstStart(p.burst_start), expectedFirstResponse(p.expected_first_response),
      requireRetry(p.require_retry), responseStall(p.response_stall),
      pauseWallMs(p.pause_wall_ms),
      requestorId(p.system->getRequestorId(this)),
      sendEvent([this] { drive(); }, name() + ".send"),
      burstEvent([this] { beginBurst(); }, name() + ".burst"),
      pauseEvent([this] { pause(); }, name() + ".pause"),
      responseRetryEvent([this] { retryResponse(); }, name() + ".response_retry")
{
    fatal_if(!transactions || transactions > 1024,
             "CXL test transaction count must be in [1,1024]");
    fatal_if(windowSize < (transactions + 2) * 64 ||
             baseAddress > MaxAddr - windowSize,
             "CXL test address window is too small or overflows");
    fatal_if(!accessSize || accessSize > 64,
             "CXL test access_size must be in [1,64]");
    const Addr edgeSpan = ((transactions + 3) / 4 + 1) * 64;
    fatal_if(boundaryOffset &&
             (boundaryOffset % 64 || boundaryOffset < edgeSpan ||
              boundaryOffset >= windowSize || windowSize - boundaryOffset < edgeSpan),
             "CXL test boundary must leave room on both sides");
    fatal_if(!firstRequest || burstStart <= firstRequest,
             "CXL test requires a nonzero initial time before the burst");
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
    fatal_if(!port.isConnected(), "CXL fabric tester is unconnected");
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
    if (boundaryOffset) {
        const unsigned pair = index / 2;
        if (pair & 1)
            return index & 1 ? baseAddress + boundaryOffset + (pair / 2) * 64
                : baseAddress + boundaryOffset - (pair / 2 + 1) * 64;
        return index & 1 ? baseAddress + windowSize - (pair / 2 + 1) * 64
            : baseAddress + (pair / 2 + 1) * 64;
    }
    // The hosts use identical HPAs, including both ends of the CXL window.
    return index & 1 ? baseAddress + windowSize - (index / 2 + 1) * 64
                     : baseAddress + (index / 2 + 1) * 64;
}

uint8_t
FabricTest::referenceByte(unsigned host, unsigned index, unsigned byte)
{
    return static_cast<uint8_t>(31 + host * 97 + index * 19 + byte * 7);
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
    panic("Unknown CXL test phase");
}

void
FabricTest::drive()
{
    while (phase == Phase::Initial ||
           (phase == Phase::Writes && writesSent < transactions) ||
           (phase == Phase::Reads && readsSent < transactions)) {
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
                    ? referenceByte(hostId, index, i) : 0;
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
             "CXL test initial read did not finish before its write burst");
    phase = Phase::Writes;
    drive();
}

bool
FabricTest::receive(PacketPtr packet)
{
    const auto found = outstanding.find(packet);
    panic_if(found == outstanding.end(), "CXL test received an unknown response");
    const Metadata metadata = found->second;
    panic_if(packet->isError() || !packet->isResponse() || packet->getSize() != accessSize ||
             packet->getAddr() != metadata.address,
             "CXL test received an invalid/error response");
    panic_if((metadata.phase == Phase::Writes) != packet->isWrite(),
             "CXL test response command differs from its request");
    if (metadata.phase == Phase::Writes && responseStall && !responseRejects) {
        ++responseRejects;
        responseWaiting = true;
        records.push_back({"rx_reject", metadata, curTick(), checksum(packet)});
        schedule(responseRetryEvent, curTick() + responseStall);
        return false;
    }
    panic_if(responseWaiting, "CXL test received response before granting its retry");
    if (metadata.phase != Phase::Writes) {
        const auto *data = packet->getConstPtr<uint8_t>();
        for (unsigned i = 0; i < accessSize; ++i) {
            const uint8_t expected = metadata.phase == Phase::Initial ? 0
                : referenceByte(hostId, metadata.index, i);
            panic_if(data[i] != expected,
                     "CXL host %u phase %s index %u byte %u has %u, expected %u",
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
                 "CXL host %u first response at %llu, expected %llu", hostId,
                 static_cast<unsigned long long>(firstResponse),
                 static_cast<unsigned long long>(startTick + expectedFirstResponse));
    } else if (metadata.phase == Phase::Writes) {
        ++writesCompleted;
        if (writesCompleted == transactions) {
            panic_if(writesSent != transactions || pending,
                     "CXL test completed writes that were not all accepted");
            phase = Phase::Reads;
            schedule(sendEvent, curTick());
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
    panic_if(!pending, "CXL tester received an unsolicited request retry");
    ++retries;
    drive();
}

void
FabricTest::retryResponse()
{
    panic_if(!responseWaiting, "CXL test response-retry event without a rejection");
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
             "CXL test incomplete: sent=%u initial=%u writes=%u/%u reads=%u/%u",
             sent, initialCompleted, writesCompleted, writesSent,
             readsCompleted, readsSent);
    panic_if(requireRetry && (!rejected || !retries),
             "CXL test did not exercise rejected requests and retries");
    panic_if(retries != rejected,
             "CXL test has unmatched request rejections and retries");
    panic_if(responseStall && (responseRejects != 1 || responseRetries != 1),
             "CXL test did not exercise response backpressure and retry");
    panic_if(pauseWallMs && !paused, "CXL test did not reach its wall pause");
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

} // namespace gem5::simbricks::cxl
