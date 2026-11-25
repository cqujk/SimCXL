#include "simbricks/ethernet_test.hh"

#include <chrono>
#include <sstream>
#include <thread>

#include "base/logging.hh"
#include "dev/net/etherpkt.hh"

namespace gem5
{
namespace simbricks
{

EthernetTest::EthernetTest(const SimBricksEthernetTestParams &p)
    : SimObject(p), interface(name() + ".int0", *this), role(p.role),
      latency(p.link_latency), pauseWallMs(p.pause_wall_ms),
      // Sync has priority 0 and adapter input has priority 10. Sending at
      // priority 20 exercises packets produced after a same-tick sync.
      sendEvent([this] { send(); }, name() + ".send", false, 20),
      pauseEvent([this] { pause(); }, name() + ".pause", false, 20)
{
    fatal_if(role > 1, "Ethernet test role must be zero or one");
    fatal_if(latency < 16, "Ethernet test needs a latency of at least 16 ticks");
    fatal_if(latency > MaxTick / 12, "Ethernet test stop time would overflow");
    // No data precedes L: the sync at L really is sent before the three
    // same-tick packets. Sending at L-1 would suppress that sync and miss
    // this case. Later packets straddle 3L and follow a long idle interval.
    sendTicks = {latency, latency, latency, latency + 1,
                 3 * latency - 1, 3 * latency + 1, 7 * latency + 3};
}

Port &
EthernetTest::getPort(const std::string &port_name, PortID idx)
{
    if (port_name == "int0")
        return interface;
    return SimObject::getPort(port_name, idx);
}

void
EthernetTest::init()
{
    SimObject::init();
    fatal_if(!interface.isConnected(), "Ethernet test interface is unconnected");
}

void
EthernetTest::startup()
{
    startTick = curTick();
    fatal_if(startTick > MaxTick - 12 * latency,
             "Ethernet test start and stop times would overflow");
    schedule(sendEvent, startTick + sendTicks.front());
    if (pauseWallMs)
        schedule(pauseEvent, startTick + 3 * latency);
}

uint8_t
EthernetTest::payloadByte(unsigned sender, unsigned index, unsigned byte)
{
    return static_cast<uint8_t>(31 + sender * 73 + index * 19 + byte * 7);
}

unsigned
EthernetTest::packetLength(unsigned index)
{
    if (index == 5)
        return 1514;
    if (index == 6)
        return 1536; // Default SimBricks network entry's payload capacity.
    return 64 + index * 17;
}

uint32_t
EthernetTest::checksum(const EthPacketData &packet)
{
    uint32_t hash = 2166136261u;
    for (unsigned i = 0; i < packet.length; ++i) {
        hash ^= packet.data[i];
        hash *= 16777619u;
    }
    return hash;
}

void
EthernetTest::send()
{
    panic_if(sent >= sendTicks.size() ||
             curTick() != startTick + sendTicks[sent],
             "Ethernet test sent a packet at an unexpected time");
    // Same-time frames must be sent in this callback: scheduling multiple
    // equal-priority events could itself change their order in gem5.
    do {
        auto packet = std::make_shared<EthPacketData>(packetLength(sent));
        packet->length = packet->simLength = packetLength(sent);
        for (unsigned i = 0; i < packet->length; ++i)
            packet->data[i] = payloadByte(role, sent, i);
        records.push_back({false, sent, curTick(), packet->length,
                           checksum(*packet)});
        panic_if(!interface.sendPacket(packet),
                 "Ethernet test packet unexpectedly rejected");
        ++sent;
    } while (sent < sendTicks.size() &&
             startTick + sendTicks[sent] == curTick());

    if (sent < sendTicks.size())
        schedule(sendEvent, startTick + sendTicks[sent]);
}

bool
EthernetTest::receive(EthPacketPtr packet)
{
    panic_if(received >= sendTicks.size(), "Ethernet test received an extra packet");
    const Tick expected = startTick + sendTicks[received] + latency;
    panic_if(curTick() != expected,
             "Ethernet test receive tick %llu differs from expected %llu",
             static_cast<unsigned long long>(curTick()),
             static_cast<unsigned long long>(expected));
    panic_if(packet->length != packetLength(received),
             "Ethernet test received an incorrect packet length");
    panic_if(packet->simLength != packet->length,
             "Ethernet test received an incorrect effective length");
    for (unsigned i = 0; i < packet->length; ++i) {
        panic_if(packet->data[i] != payloadByte(1 - role, received, i),
                 "Ethernet test payload/order mismatch at packet %u byte %u",
                 received, i);
    }
    records.push_back({true, received, curTick(), packet->length,
                       checksum(*packet)});
    ++received;
    interface.recvDone();
    return true;
}

void
EthernetTest::pause()
{
    paused = true;
    std::this_thread::sleep_for(std::chrono::milliseconds(pauseWallMs));
}

bool
EthernetTest::Interface::recvPacket(EthPacketPtr packet)
{
    return owner.receive(packet);
}

void
EthernetTest::Interface::sendDone()
{
    ++owner.sendCompletions;
}

std::string
EthernetTest::result() const
{
    // A clean process exit or a peer termination alone never counts as PASS.
    panic_if(sent != sendTicks.size() || received != sendTicks.size() ||
             sendCompletions != sendTicks.size(),
             "Ethernet test incomplete: sent=%u received=%u completions=%u",
             sent, received, sendCompletions);
    panic_if(pauseWallMs && !paused, "Ethernet test never reached its pause event");

    std::ostringstream out;
    out << "{\"role\":" << role << ",\"latency_ps\":" << latency
        << ",\"start_tick\":" << startTick << ",\"stop_tick\":" << curTick()
        << ",\"sent\":" << sent << ",\"received\":" << received
        << ",\"send_completions\":" << sendCompletions << ",\"events\":[";
    for (size_t i = 0; i < records.size(); ++i) {
        if (i)
            out << ',';
        const auto &r = records[i];
        out << "{\"kind\":\"" << (r.received ? "rx" : "tx")
            << "\",\"index\":" << r.index << ",\"tick\":" << r.tick
            << ",\"length\":" << r.length << ",\"checksum\":" << r.checksum
            << '}';
    }
    out << "]}";
    return out.str();
}

} // namespace simbricks
} // namespace gem5
