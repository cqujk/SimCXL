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
        // and NDR independent, so responses cannot be trapped behind requests.
        std::array<unsigned, 4> credits{}, rxUsed{}, reserved{};
        unsigned peerDepth = 0;
        Tick nextSync = 0;
        uint64_t sent = 0, received = 0, syncSent = 0, syncReceived = 0;
        uint64_t creditSent = 0, creditReceived = 0, arrival = 0;
        std::deque<Message> pending;
        bool initialized = false;
    };
    struct Staged { unsigned link; uint64_t order; Message message; };
    const Tick latency, interval;
    const unsigned depth, ringEntries;
    const bool sync;
    const unsigned wireVersion, creditPools;
    const std::string stopFile;
    const uint64_t wallTimeoutMs;
    Tick origin = 0;
    bool started = false, dispatching = false, stopScheduled = false;
    bool quiesced = false;
    uint64_t gateCount = 0;
    std::vector<std::unique_ptr<Link>> links;
    std::vector<Staged> staged;
    std::ofstream traceStream;
    EventFunctionWrapper syncEvent, gateEvent, stopEvent;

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

  protected:
    Fabric(const SimObjectParams &, Tick link_latency, Tick sync_interval,
           unsigned queue_depth, unsigned ring_entries, bool sync,
           const std::string &trace_path, const std::string &stop_file,
           Tick wall_timeout_ms, unsigned protocol_version = 1);
    unsigned addLink(const std::string &socket, const std::string &shm,
                     bool listen, uint32_t localRole, uint32_t peerRole);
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
    /** Terminal, idle-only teardown before draining local backend events. */
    void quiesceTransport();
    virtual std::string result() const = 0;
};

} // namespace gem5::simbricks::cxl
#endif
