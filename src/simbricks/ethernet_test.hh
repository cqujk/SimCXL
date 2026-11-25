#ifndef __SIMBRICKS_ETHERNET_TEST_HH__
#define __SIMBRICKS_ETHERNET_TEST_HH__

#include <cstdint>
#include <string>
#include <vector>

#include "dev/net/etherint.hh"
#include "params/SimBricksEthernetTest.hh"
#include "sim/sim_object.hh"

namespace gem5
{
namespace simbricks
{

/** A test-only endpoint. Its packets exercise the real Ethernet adapter. */
class EthernetTest : public SimObject
{
  private:
    class Interface : public EtherInt
    {
      private:
        EthernetTest &owner;

      public:
        Interface(const std::string &name, EthernetTest &owner_)
            : EtherInt(name), owner(owner_)
        {}
        bool recvPacket(EthPacketPtr packet) override;
        void sendDone() override;
    } interface;

    struct Record
    {
        bool received;
        unsigned index;
        Tick tick;
        unsigned length;
        uint32_t checksum;
    };

    const unsigned role;
    const Tick latency;
    const unsigned pauseWallMs;
    Tick startTick = 0;
    std::vector<Tick> sendTicks;
    std::vector<Record> records;
    unsigned sent = 0;
    unsigned received = 0;
    unsigned sendCompletions = 0;
    bool paused = false;
    EventFunctionWrapper sendEvent;
    EventFunctionWrapper pauseEvent;

    void send();
    bool receive(EthPacketPtr packet);
    void pause();
    static uint8_t payloadByte(unsigned sender, unsigned index, unsigned byte);
    static unsigned packetLength(unsigned index);
    static uint32_t checksum(const EthPacketData &packet);

  public:
    explicit EthernetTest(const SimBricksEthernetTestParams &p);
    Port &getPort(const std::string &name,
                  PortID idx = InvalidPortID) override;
    void init() override;
    void startup() override;
    std::string result() const;
};

} // namespace simbricks
} // namespace gem5

#endif // __SIMBRICKS_ETHERNET_TEST_HH__
