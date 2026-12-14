#ifndef __SIMBRICKS_THLink_TEST_HH__
#define __SIMBRICKS_THLink_TEST_HH__

#include <cstdint>
#include <string>
#include <unordered_map>
#include <vector>

#include "mem/packet.hh"
#include "mem/port.hh"
#include "params/SimBricksTHLinkFabricTest.hh"
#include "sim/eventq.hh"
#include "sim/sim_object.hh"

namespace gem5::simbricks::THLink
{

/** Checks data, partition isolation, timing, and native gem5 retry handling. */
class FabricTest : public SimObject
{
  private:
    class TestPort : public RequestPort
    {
      private:
        FabricTest &owner;
      public:
        TestPort(const std::string &name, FabricTest &o)
            : RequestPort(name), owner(o) {}
        bool recvTimingResp(PacketPtr packet) override;
        void recvReqRetry() override;
    } port;

    enum class Phase { Initial, Waiting, Writes, Reads, Done };
    struct Metadata
    {
        Phase phase;
        unsigned index;
        Addr address;
    };
    struct Record
    {
        const char *kind;
        Metadata metadata;
        Tick tick;
        uint32_t checksum;
    };

    const unsigned hostId;
    const Addr baseAddress;
    const Addr windowSize;
    const unsigned transactions;
    const Addr boundaryOffset;
    const unsigned accessSize;
    const Tick firstRequest;
    const Tick burstStart;
    const Tick requestInterval;
    const Tick readStart;
    const std::string destinationOrder;
    const std::vector<Addr> targetWindowBases;
    const Tick expectedFirstResponse;
    const bool requireRetry;
    const Tick responseStall;
    const unsigned pauseWallMs;
    const RequestorID requestorId;
    Tick startTick = 0;
    Tick firstResponse = 0;
    Tick phaseStart = 0;
    Phase phase = Phase::Initial;
    PacketPtr pending = nullptr;
    Metadata pendingMetadata{};
    std::unordered_map<PacketPtr, Metadata> outstanding;
    std::vector<Record> records;
    unsigned writesSent = 0;
    unsigned readsSent = 0;
    unsigned writesCompleted = 0;
    unsigned readsCompleted = 0;
    unsigned initialCompleted = 0;
    unsigned sent = 0;
    unsigned rejected = 0;
    unsigned retries = 0;
    unsigned maxOutstanding = 0;
    unsigned responseRejects = 0;
    unsigned responseRetries = 0;
    bool responseWaiting = false;
    bool paused = false;
    EventFunctionWrapper sendEvent;
    EventFunctionWrapper burstEvent;
    EventFunctionWrapper pauseEvent;
    EventFunctionWrapper responseRetryEvent;

    void drive();
    void beginBurst();
    void pause();
    void retry();
    void retryResponse();
    bool receive(PacketPtr packet);
    Addr address(unsigned index) const;
    unsigned dataIndex(unsigned index) const;
    static uint8_t referenceByte(unsigned host, unsigned index, unsigned byte);
    static uint32_t checksum(PacketPtr packet);
    static const char *phaseName(Phase p);

  public:
    explicit FabricTest(const SimBricksTHLinkFabricTestParams &p);
    Port &getPort(const std::string &name, PortID idx = InvalidPortID) override;
    void init() override;
    void startup() override;
    std::string result() const;
};

} // namespace gem5::simbricks::THLink

#endif // __SIMBRICKS_THLink_TEST_HH__
