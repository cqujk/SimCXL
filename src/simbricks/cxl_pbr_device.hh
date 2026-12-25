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
#include <set>
#include <optional>
#include <string>
#include <utility>
#include <vector>

#include "mem/port.hh"
#include "simbricks/cxl_dc_control.hh"
#include "simbricks/cxl_group_directory.hh"
#include "params/CXLPooledMemoryDevice.hh"
#include "sim/eventq.hh"
#include "simbricks/cxl_pbr_protocol.hh"
#include "simbricks/cxl_transport.hh"

namespace gem5::simbricks::cxl
{

/** Fixed HDM decoders; optional dynamic grants map LD DPA to media.
 * Directory identity is always the underlying physical media cache line. */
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
        bool coherent = false;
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
        bool coherent = false, started = false, lineOwner = false;
        Addr line = 0;
        unsigned replies = 0;
        std::set<uint16_t> waitingBI;
        std::map<uint16_t, unsigned> remoteAcks;
        bool retainGroupX = false;
    };

    struct DirectoryEntry
    {
        GroupDirectoryLine permissions;
        uint64_t active = 0;
        std::deque<uint64_t> waiting;
    };
    struct BIContext
    {
        uint16_t ld;
        Addr line;
        uint64_t operation;
    };
    struct TxItem
    {
        pbr::Transaction message;
        uint64_t operation = 0;
        Tick ready = 0;
        int releaseChannel = -1;
    };

    using SourceKey = std::pair<uint16_t, uint64_t>;

    const Addr backendBase;
    const Addr capacity;
    const unsigned depth;
    const Tick requestLatency;
    const Tick responseLatency;
    const Tick sendLatency;
    const bool requireCxlResponse, sharedBacking;
    const RequestorID requestorId;
    const bool grouped;
    const Tick rootLookupLatency;
    std::array<uint16_t, 16> groupOf{};
    uint64_t localHits = 0, localXHits = 0, rootLookups = 0;
    uint64_t groupRevokes = 0, groupAcks = 0, localBIs = 0, remoteBIs = 0;

    std::map<uint16_t, LogicalDevice> logicalDevices;
    std::map<uint64_t, Operation> operations;
    std::map<SourceKey, uint64_t> sourceOperations;
    std::deque<uint64_t> requestQueue;
    // DRS and NDR must not head-of-line block one another on missing credits.
    std::array<std::deque<TxItem>, 6> responseQueues;
    std::optional<TxItem> activeTx;
    std::map<Addr, DirectoryEntry> directory;
    std::map<uint16_t, BIContext> biTracker;
    uint16_t nextBiTag = 0;
    uint64_t biSent = 0, biCompleted = 0, conflicts = 0;
    uint64_t coherentRequests = 0, grantsExclusive = 0, grantsShared = 0;
    uint64_t lineWaits = 0, writebacksDuringBI = 0;
    unsigned nextResponse = 0;
    bool backendBlocked = false;
    bool txBusy = false;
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

    struct Extent {
        uint64_t lease;
        uint16_t ld;
        Addr dpa, bytes, backing;
        bool shared;
    };
    DcControl fm;
    EventFunctionWrapper dcEvent;
    std::optional<DcControl::Frame> dcCommand;
    std::map<uint64_t, Extent> extents;
    // A logical zero-on-reuse bitmap for bytes written in this incarnation.
    std::map<Addr, uint64_t> validBytes;
    uint64_t dcAdds = 0, dcReleases = 0, dcReclaims = 0, dcHits = 0;
    void pollManagement();
    int updateExtent(const DcControl::Frame &cmd);
    std::optional<Addr> translate(uint16_t ld, Addr dpa, unsigned len) const;
    void configure(const std::vector<std::string> &rows,
                   const std::vector<std::string> &coherentRows);
    void startOperation(uint64_t id);
    void dispatchCoherence(uint64_t id);
    void startBackend(uint64_t id);
    void advanceCoherence(uint64_t id);
    void finishOperation(uint64_t id);
    void queueMessage(const pbr::Transaction &, uint64_t operation = 0,
                      int releaseChannel = -1);
    void receiveBIRsp(const pbr::Transaction &);
    void receiveConflict(const pbr::Transaction &);
    void issueBI(uint64_t operation, uint16_t ld);
    Addr hpaForLine(uint16_t ld, Addr line) const;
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
    void quiesceTransport() {
        if (dcEvent.scheduled()) deschedule(dcEvent);
        Fabric::quiesceTransport();
    }
    std::string result() const override;
};

} // namespace gem5::simbricks::cxl

#endif // __SIMBRICKS_CXL_PBR_DEVICE_HH__
