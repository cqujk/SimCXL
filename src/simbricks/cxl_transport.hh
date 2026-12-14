#ifndef __SIMBRICKS_CXL_TRANSPORT_HH__
#define __SIMBRICKS_CXL_TRANSPORT_HH__

#include <array>
#include <cstddef>
#include <cstdint>
#include <deque>
#include <fstream>
#include <memory>
#include <string>
#include <vector>

#include <simbricks/base/cxxatomicfix.h>
extern "C" {
#include <simbricks/base/if.h>
}

#include "sim/eventq.hh"
#include "sim/sim_object.hh"
#include "simbricks/cxl_transport_message.hh"
#include "simbricks/cxl_flit_engine.hh"

namespace gem5::simbricks::cxl
{

class Fabric : public SimObject
{
  private:
    struct Intro
    {
        uint64_t magic;
        uint32_t version, role, messageSize, rxDepth;
        uint64_t latency, interval;
        uint32_t sync, endian;
        uint64_t reserved[2];
    };
    struct Link
    {
        std::string socket, shmPath;
        bool listener;
        uint32_t role, peerRole;
        SimbricksBaseIf interface{};
        SimbricksBaseIfSHMPool pool{};
        Intro outgoing{}, incoming{};
        // Version 1 has one aggregate pool. Version 2 keeps Req, RwD, DRS
        // and NDR independent; version 3 also separates BISnp and BIRsp.
        std::array<unsigned, 6> credits{}, rxUsed{}, reserved{};
        std::array<uint64_t, 6> creditBlockedAttempts{}, peakRxUsed{};
        uint64_t peakPackQueue = 0;
        unsigned peerDepth = 0;
        Tick nextSync = 0;
        uint64_t sent = 0, received = 0, syncSent = 0, syncReceived = 0;
        uint64_t creditSent = 0, creditReceived = 0, arrival = 0;
        std::deque<Message> pending;
        struct Queued { Message message; Tick enqueued; };
        std::deque<Queued> packQueue;
        pbr::slot::Packer packer;
        pbr::slot::Decoder decoder;
        pbr::slot::Flit activeFlit;
        std::vector<Message> activeMessages;
        bool serializing = false;
        Tick finish = 0;
        uint64_t flitsSent = 0, flitsReceived = 0, occupiedSlots = 0;
        uint64_t headerSlots = 0, dataSlots = 0, trailerSlots = 0;
        uint64_t packedMessages = 0, carryFlits = 0, packingWait = 0;
        bool initialized = false;
    };
    struct Staged { unsigned link; uint64_t order; Message message; };
    const Tick latency, interval;
    const unsigned depth, ringEntries;
    const bool sync, parallelStart;
    const unsigned wireVersion, creditPools;
    const std::string stopFile;
    const uint64_t wallTimeoutMs;
    Tick origin = 0;
    bool started = false, dispatching = false, stopScheduled = false;
    bool quiesced = false;
    bool packedMode = false;
    Tick flitLatency = 0, packTimeout = 0;
    std::string packPolicy = "fifo";
    std::string rxDispatch = "slot-order";
    uint64_t gateCount = 0;
    std::vector<std::unique_ptr<Link>> links;
    std::vector<Staged> staged;
    std::ofstream traceStream;
    EventFunctionWrapper syncEvent, gateEvent, stopEvent, flitEvent;

    bool pump();
    bool flush();
    bool publishSync();
    void flushBlocking();
    void dispatch();
    void processGate();
    void processSync();
    void checkStop();
    void scheduleSync();
    unsigned messagePool(uint8_t type) const;
    void processFlits();
    void wakeFlits();
    void receiveFlit(unsigned, volatile const void *);
    bool sendFlit(unsigned);
    void traceFlit(const std::string &, unsigned, const pbr::slot::Flit &);

  protected:
    Fabric(const SimObjectParams &, Tick link_latency, Tick sync_interval,
           unsigned queue_depth, unsigned ring_entries, bool sync,
           const std::string &trace_path, const std::string &stop_file,
           Tick wall_timeout_ms, unsigned protocol_version = 1,
           bool parallel_start = false);
    unsigned addLink(const std::string &socket, const std::string &shm,
                     bool listen, uint32_t localRole, uint32_t peerRole);
    void configureFlits(const std::string &mode, Tick duration,
                        Tick timeout, const std::string &policy,
                        const std::string &dispatch = "slot-order");
    virtual void onMessage(unsigned link, const Message &) = 0;
    virtual void onCredit(unsigned link) {}
    virtual bool modelIdle() const = 0;
    bool reserveTx(unsigned link, unsigned channel = 0);
    void sendReserved(unsigned link, const Message &);
    void releaseRx(unsigned link, unsigned channel = 0);
    Tick now() const;
    void trace(const std::string &event, unsigned link, const Message &,
               Tick aux = 0);
    bool transportIdle() const;
    std::string transportJson() const;
    bool synchronized() const { return sync; }

  public:
    ~Fabric() override;
    void init() override;
    void startup() override;
    void pollFunctional();
    /** Link time is relative to activation, allowing independent OS fast-forward. */
    Tick relativeTick() const { return started || quiesced ? now() : 0; }
    /** Terminal, idle-only teardown before draining local backend events. */
    void quiesceTransport();
    virtual std::string result() const = 0;
};

} // namespace gem5::simbricks::cxl
#endif
