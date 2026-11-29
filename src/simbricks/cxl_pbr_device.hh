/* SPDX-License-Identifier: BSD-3-Clause
 * Static, private-LD Type-3 data plane for SimBricks CXL co-simulation.
 *
 * Each LD owns a DPA address space.  The media offset is an implementation
 * detail and is deliberately never substituted for an HPA on a CXL link.
 */
#ifndef __SIMBRICKS_CXL_PBR_DEVICE_HH__
#define __SIMBRICKS_CXL_PBR_DEVICE_HH__

#include <array>
#include <cstddef>
#include <cstdint>
#include <deque>
#include <map>
#include <string>
#include <utility>
#include <vector>

#include "mem/port.hh"
#include "params/CXLPooledMemoryDevice.hh"
#include "sim/eventq.hh"
#include "simbricks/cxl_pbr_protocol.hh"
#include "simbricks/cxl_transport.hh"

namespace gem5::simbricks::cxl
{

/**
 * A statically allocated MLD endpoint, with one physical native memory port.
 *
 * The initial configuration is equivalent to already-committed HDM decoders
 * and LD allocations.  It does not implement enumeration, an FM command
 * interface, DCD, shared backing, device coherence, or BI channels.
 */
class PooledMemoryDevice : public Fabric
{
  private:
    class BackendPort : public RequestPort
    {
      private:
        PooledMemoryDevice &owner;

      public:
        BackendPort(const std::string &name, PooledMemoryDevice &owner_);
        bool recvTimingResp(PacketPtr packet) override;
        void recvReqRetry() override;
    } memSide;

    struct Decoder
    {
        Addr hpaBase;
        Addr size;
        Addr dpaSkip;
        Addr dpaBase;
    };

    struct LogicalDevice
    {
        Addr backingBase = 0;
        Addr dpaLimit = 0;
        std::vector<Decoder> decoders;
        uint64_t reads = 0;
        uint64_t writes = 0;
        uint64_t completed = 0;
        uint64_t decodeErrors = 0;
    };

    struct BackendState : public Packet::SenderState
    {
        const uint64_t operation;
        explicit BackendState(uint64_t id) : operation(id) {}
    };

    struct Operation
    {
        pbr::Transaction request{};
        pbr::Transaction response{};
        PacketPtr packet = nullptr;
        Addr dpa = 0;
        Addr backendAddress = 0;
        Tick ready = 0;
        unsigned requestChannel = 0;
        bool issued = false;
        bool returned = false;
    };

    using SourceKey = std::pair<uint16_t, uint64_t>;

    const Addr backendBase;
    const Addr capacity;
    const unsigned depth;
    const Tick requestLatency;
    const Tick responseLatency;
    const Tick sendLatency;
    const bool requireCxlResponse;
    const RequestorID requestorId;

    std::map<uint16_t, LogicalDevice> logicalDevices;
    std::map<uint64_t, Operation> operations;
    std::map<SourceKey, uint64_t> sourceOperations;
    std::deque<uint64_t> requestQueue;
    // DRS and NDR must not head-of-line block one another on missing credits.
    std::array<std::deque<uint64_t>, 2> responseQueues;
    unsigned nextResponse = 0;
    bool backendBlocked = false;
    bool txBusy = false;
    uint64_t activeOperation = 0;
    uint64_t nextOperation = 1;
    uint64_t accepted = 0;
    uint64_t completed = 0;
    uint64_t backendRequests = 0;
    uint64_t backendResponses = 0;
    uint64_t backendRequestRejects = 0;
    uint64_t backendRetryCallbacks = 0;
    uint64_t decodeErrors = 0;
    uint64_t accessErrors = 0;
    uint64_t maxInflight = 0;
    EventFunctionWrapper issueEvent;
    EventFunctionWrapper txEvent;

    void configure(const std::vector<std::string> &rows);
    const Decoder *decodeAddress(const LogicalDevice &ld,
                                 const pbr::Transaction &request) const;
    void prepareResponse(Operation &operation, pbr::Status status);
    void queueResponse(uint64_t operation);
    void issueRequests();
    bool backendResponse(PacketPtr packet);
    void backendRetry();
    void wakeTx();
    void processTx();
    size_t responseQueueSize() const;
    void onMessage(unsigned link, const Message &message) override;
    void onCredit(unsigned link) override;
    bool modelIdle() const override;

  public:
    explicit PooledMemoryDevice(const CXLPooledMemoryDeviceParams &parameters);
    Port &getPort(const std::string &name,
                  PortID index = InvalidPortID) override;
    void init() override;
    void quiesceTransport() { Fabric::quiesceTransport(); }
    std::string result() const override;
};

} // namespace gem5::simbricks::cxl

#endif // __SIMBRICKS_CXL_PBR_DEVICE_HH__
