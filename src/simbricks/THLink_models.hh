#ifndef __SIMBRICKS_THLink_MODELS_HH__
#define __SIMBRICKS_THLink_MODELS_HH__

#include <deque>
#include <map>
#include <memory>
#include <string>
#include <vector>

#include "mem/port.hh"
#include "params/THLinkHostAdapter.hh"
#include "params/THLinkMemoryDevice.hh"
#include "params/THLinkSwitch.hh"
#include "sim/eventq.hh"
#include "simbricks/THLink_transport.hh"

namespace gem5
{
class System;

namespace simbricks::THLink
{

/** The only component retaining host gem5 Packet pointers. */
class HostAdapter : public Fabric
{
  private:
    class HostPort : public ResponsePort
    {
      private:
        HostAdapter &owner;
      public:
        HostPort(const std::string &name, HostAdapter &owner_);
        AddrRangeList getAddrRanges() const override;
        bool recvTimingReq(PacketPtr pkt) override;
        void recvRespRetry() override;
        Tick recvAtomic(PacketPtr pkt) override;
        void recvFunctional(PacketPtr pkt) override;
    } port;

    struct Pending
    {
        PacketPtr packet;
        Message message;
        Tick ready;
        bool needResponse;
        bool functional;
        bool sent = false;
        bool completed = false;
    };

    const uint32_t hostId;
    const Addr baseAddress;
    const Addr windowSize;
    const Tick sendLatency;
    const unsigned depth;
    const bool synchronized;
    uint64_t nextTransaction = 1;
    uint64_t accepted = 0;
    uint64_t completed = 0;
    uint64_t reads = 0;
    uint64_t writes = 0;
    bool frozen = false;
    bool retryRequest = false;
    bool responseBlocked = false;
    bool txBusy = false;
    uint64_t activeTransaction = 0;
    std::map<uint64_t, Pending> pending;
    std::deque<uint64_t> txQueue;
    std::deque<uint64_t> responseQueue;
    std::unique_ptr<Packet> pendingDelete;
    EventFunctionWrapper txEvent;
    EventFunctionWrapper responseEvent;

    Message encode(PacketPtr pkt, uint64_t transaction) const;
    void validate(PacketPtr pkt) const;
    bool timingRequest(PacketPtr pkt);
    Tick functionalRequest(PacketPtr pkt);
    void processTx();
    void processResponses();
    void maybeRetry();
    void wakeTx();
    void onMessage(unsigned link, const Message &message) override;
    void onCredit(unsigned link) override;
    bool modelIdle() const override;

  public:
    explicit HostAdapter(const THLinkHostAdapterParams &p);
    Port &getPort(const std::string &name,
                  PortID idx = InvalidPortID) override;
    void init() override;
    void freeze();
    std::string result() const override;
};

/** One downstream THLink.mem port and independently arbitrated host ports. */
class Switch : public Fabric
{
  private:
    struct Transaction
    {
        unsigned ingress;
        uint64_t original;
        uint32_t host;
        uint64_t address;
        uint16_t length;
        uint8_t opcode;
        bool sent = false;
        bool responseQueued = false;
    };
    struct Candidate
    {
        Message message{};
        unsigned ingress = 0;
        Tick ready = 0;
    };
    struct Output
    {
        std::vector<std::deque<Candidate>> inputs;
        unsigned nextInput = 0;
        bool busy = false;
        Candidate active;
        EventFunctionWrapper event;
        Output(Switch &owner, unsigned index, unsigned inputs_);
    };

    const unsigned hostCount;
    const unsigned downstream;
    const size_t maxTransactions;
    const Addr windowBase;
    const Addr windowSize;
    const Tick routeLatency;
    const Tick sendLatency;
    uint64_t nextTransaction = 1;
    uint64_t requests = 0;
    uint64_t responses = 0;
    uint64_t reads = 0;
    uint64_t writes = 0;
    uint64_t arbitrations = 0;
    std::map<uint64_t, Transaction> transactions;
    std::map<std::pair<uint32_t, uint64_t>, uint64_t> sourceTransactions;
    std::vector<std::unique_ptr<Output>> outputs;

    void queue(unsigned output, unsigned input, const Message &message);
    void processOutput(unsigned output);
    void wakeOutput(unsigned output);
    void onMessage(unsigned link, const Message &message) override;
    void onCredit(unsigned link) override;
    bool modelIdle() const override;

  public:
    explicit Switch(const THLinkSwitchParams &p);
    std::string result() const override;
};

/** Static per-host DPA partitions backed by a native gem5 memory port. */
class MemoryDevice : public Fabric
{
  private:
    class BackendPort : public RequestPort
    {
      private:
        MemoryDevice &owner;
      public:
        BackendPort(const std::string &name, MemoryDevice &owner_);
        bool recvTimingResp(PacketPtr pkt) override;
        void recvReqRetry() override;
    } memSide;

    struct BackendState : public Packet::SenderState
    {
        const uint64_t transaction;
        explicit BackendState(uint64_t id) : transaction(id) {}
    };
    struct Operation
    {
        Message request{};
        Message response{};
        PacketPtr packet = nullptr;
        Addr backendAddress = 0;
        Tick ready = 0;
        bool issued = false;
        bool returned = false;
    };

    const Addr backendBase;
    const Addr windowBase;
    const Addr partitionSize;
    const unsigned hostCount;
    const unsigned depth;
    const Tick requestLatency;
    const Tick responseLatency;
    const bool requireTHLinkResponse;
    const Tick sendLatency;
    const RequestorID requestorId;
    bool backendBlocked = false;
    bool txBusy = false;
    uint64_t activeTransaction = 0;
    uint64_t accepted = 0;
    uint64_t completed = 0;
    uint64_t backendRequests = 0;
    uint64_t backendResponses = 0;
    uint64_t backendRequestRejects = 0;
    uint64_t backendRetryCallbacks = 0;
    std::vector<uint64_t> partitionReads;
    std::vector<uint64_t> partitionWrites;
    std::map<uint64_t, Operation> operations;
    std::deque<uint64_t> requestQueue;
    std::deque<uint64_t> responseQueue;
    EventFunctionWrapper issueEvent;
    EventFunctionWrapper txEvent;

    void issueRequests();
    bool backendResponse(PacketPtr pkt);
    void backendRetry();
    void processTx();
    void wakeTx();
    void onMessage(unsigned link, const Message &message) override;
    void onCredit(unsigned link) override;
    bool modelIdle() const override;

  public:
    explicit MemoryDevice(const THLinkMemoryDeviceParams &p);
    void quiesceTransport() { Fabric::quiesceTransport(); }
    Port &getPort(const std::string &name,
                  PortID idx = InvalidPortID) override;
    void init() override;
    std::string result() const override;
};

} // namespace simbricks::THLink
} // namespace gem5

#endif // __SIMBRICKS_THLink_MODELS_HH__
