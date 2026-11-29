/* SPDX-License-Identifier: BSD-3-Clause */
#ifndef __SIMBRICKS_CXL_PBR_HOST_HH__
#define __SIMBRICKS_CXL_PBR_HOST_HH__

#include <array>
#include <deque>
#include <map>
#include <memory>
#include "mem/port.hh"
#include "params/CXLPbrHostAdapter.hh"
#include "simbricks/cxl_pbr_wire.hh"
#include "simbricks/cxl_transport.hh"

namespace gem5::simbricks::cxl
{

/** Host-only Packet ownership and preallocated response tracking.
 * The connected switch, not an envelope host_id, supplies the source PID.
 */
class PbrHostAdapter : public Fabric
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
    } port;
    struct Pending
    {
        PacketPtr packet;
        pbr::Transaction request;
        Tick ready;
        bool needResponse, functional;
        bool sent = false, completed = false;
    };
    const unsigned hostId, hostPid, depth;
    const Tick sendLatency;
    const bool syncMode;
    AddrRangeList addressRanges;
    std::map<uint64_t, Pending> pending;
    std::array<std::deque<uint64_t>, 2> txQueues;
    std::deque<uint64_t> responseQueue;
    std::unique_ptr<Packet> pendingDelete;
    unsigned nextChannel = 0;
    uint64_t nextTag = 1, activeTag = 0;
    uint64_t accepted = 0, completed = 0, reads = 0, writes = 0, errors = 0;
    uint64_t sentFlits = 0;
    bool frozen = false, retryRequest = false, responseBlocked = false;
    bool txBusy = false;
    EventFunctionWrapper txEvent, responseEvent;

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
    void freeze() { frozen = true; }
    std::string result() const override;
};

} // namespace gem5::simbricks::cxl
#endif
