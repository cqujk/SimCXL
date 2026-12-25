/* SPDX-License-Identifier: BSD-3-Clause */
#ifndef __SIMBRICKS_CXL_PBR_HOST_HH__
#define __SIMBRICKS_CXL_PBR_HOST_HH__

#include <array>
#include <deque>
#include <map>
#include <memory>
#include "mem/port.hh"
#include "mem/outer_permission.hh"
#include "simbricks/cxl_dc_control.hh"
#include "mem/cxl_snoop.hh"
#include "params/CXLPbrHostAdapter.hh"
#include "simbricks/cxl_pbr_wire.hh"
#include "simbricks/cxl_transport.hh"

namespace gem5::simbricks::cxl
{

/** Host-only Packet ownership and preallocated response tracking.
 * The connected switch, not an envelope host_id, supplies the source PID.
 */
class PbrHostAdapter : public Fabric, private OuterPermission
{
  private:
    class HostPort : public ResponsePort
    {
      private:
        PbrHostAdapter &owner;
      public:
        HostPort(const std::string &, PbrHostAdapter &);
        AddrRangeList getAddrRanges() const override;
        bool recvTimingReq(PacketPtr) override;
        void recvRespRetry() override;
        Tick recvAtomic(PacketPtr) override;
        void recvFunctional(PacketPtr) override;
        bool recvTimingSnoopResp(PacketPtr) override;
    } port;
    struct Pending
    {
        PacketPtr packet;
        pbr::Transaction request;
        Tick ready;
        bool needResponse, functional;
        bool sent = false, completed = false;
        bool dataReady = false, permissionReady = false;
        bool internalWriteback = false;
        pbr::Status status = pbr::Status::Success;
    };
    struct BIContext {
        pbr::Transaction request;
        RequestPtr snoopRequest;
        std::shared_ptr<CxlSnoopProgress> snoopProgress;
        uint64_t conflictingTag = 0;
        bool conflictSent = false, ackReceived = false;
        bool snoopIssued = false, snoopDone = false, responseQueued = false;
        bool early = false;
        Tick ready = 0;
    };
    struct AuxiliaryTx { pbr::Transaction message; Tick ready; };
    const unsigned hostId, hostPid, depth, pendingLimit;
    const Tick sendLatency;
    const bool syncMode, deferStart;
    bool activated = false;
    AddrRangeList coherentRanges;
    enum class Bound { Shared, Exclusive }; // absent = Invalid
    std::map<Addr, Bound> bounds;
    const bool sharedFirst;
    bool requiresGrant(Addr) const override;
    uint64_t grantsS = 0, grantsX = 0, upgrades = 0, revocations = 0;
    uint64_t lineRetries = 0, reprobes = 0;
    std::map<uint32_t, BIContext> biContexts;
    std::map<RequestPtr, uint32_t> snoopToBI;
    std::array<std::deque<AuxiliaryTx>, pbr::CreditChannels> auxiliary;
    pbr::Transaction activeMessage;
    bool activeAuxiliary = false;
    uint64_t biReceived = 0, biCompleted = 0, dirtyBIWritebacks = 0;
    uint64_t earlyConflicts = 0, lateConflicts = 0;
    AddrRangeList addressRanges;
    std::map<uint64_t, Pending> pending;
    std::array<std::deque<uint64_t>, 2> txQueues;
    std::deque<uint64_t> responseQueue;
    std::unique_ptr<Packet> pendingDelete;
    unsigned nextChannel = 0;
    uint64_t nextTag = 1, activeTag = 0;
    uint64_t accepted = 0, completed = 0, reads = 0, writes = 0, errors = 0;
    uint64_t sentFlits = 0;
    bool frozen = false, retryRequest = false, retryWriteback = false;
    bool responseBlocked = false;
    bool txBusy = false, processingTx = false;
    EventFunctionWrapper txEvent, responseEvent, biEvent;

    DcControl fm;
    const Addr mailbox;
    DcControl::Frame regs{}, dcReply{};
    bool dcReplyReady = false;
    bool dcBusy = false, dcSent = false;
    uint64_t dcCommands = 0;
    bool management(PacketPtr);
    void pollManagement();
    bool isCoherent(Addr, unsigned = 1) const;
    uint64_t allocateTag();
    void queueAuxiliary(const pbr::Transaction &, Tick);
    void receiveBI(const pbr::Transaction &);
    void issueBISnoop(uint32_t);
    bool receiveSnoopResponse(PacketPtr);
    void processBIs();
    void tryComplete(uint64_t);
    void validatePacket(PacketPtr) const;
    pbr::Transaction encodePacket(PacketPtr, uint64_t) const;
    bool timingRequest(PacketPtr);
    Tick functionalRequest(PacketPtr);
    void wakeTx();
    void processTx();
    void processResponses();
    void maybeRetry();
    void onMessage(unsigned, const Message &) override;
    void onCredit(unsigned) override;
    bool modelIdle() const override;

  public:
    explicit PbrHostAdapter(const CXLPbrHostAdapterParams &);
    Port &getPort(const std::string &, PortID = InvalidPortID) override;
    void init() override;
    void startup() override;
    void activateTransport();
    void freeze() { frozen = true; }
    std::string result() const override;
};

} // namespace gem5::simbricks::cxl
#endif
