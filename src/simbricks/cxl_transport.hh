#ifndef __SIMBRICKS_CXL_TRANSPORT_HH__
#define __SIMBRICKS_CXL_TRANSPORT_HH__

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

namespace gem5::simbricks::cxl
{

enum WireType : uint8_t {
    ReadReq = 0x40, WriteReq = 0x41, ReadResp = 0x42,
    WriteResp = 0x43, Credit = 0x44
};
enum Role : uint32_t { Host = 1, SwitchUp = 2, SwitchDown = 3, Device = 4 };

// Deliberately independent of Packet pointers and of the standard SimBricks
// memory protocol. The ownership byte and timestamp use the base ABI offsets.
struct Message
{
    uint64_t transaction;
    uint64_t address;
    uint64_t sequence;
    uint32_t host;
    uint16_t length;
    uint16_t flags;
    uint64_t context;
    uint32_t status;
    uint32_t reserved;
    uint64_t timestamp;
    uint8_t pad[7];
    uint8_t own_type;
    uint8_t data[64];
};
static_assert(sizeof(Message) == 128);
static_assert(offsetof(Message, timestamp) == 48);
static_assert(offsetof(Message, own_type) == 63);
inline uint8_t type(const Message &m) { return m.own_type & 0x7f; }
inline void setType(Message &m, WireType t) { m.own_type = t; }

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
        unsigned credits = 0, peerDepth = 0, rxUsed = 0, reserved = 0;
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

  protected:
    Fabric(const SimObjectParams &, Tick link_latency, Tick sync_interval,
           unsigned queue_depth, unsigned ring_entries, bool sync,
           const std::string &trace_path, const std::string &stop_file,
           Tick wall_timeout_ms);
    unsigned addLink(const std::string &socket, const std::string &shm,
                     bool listen, uint32_t localRole, uint32_t peerRole);
    virtual void onMessage(unsigned link, const Message &) = 0;
    virtual void onCredit(unsigned link) {}
    virtual bool modelIdle() const = 0;
    bool reserveTx(unsigned link);
    void sendReserved(unsigned link, const Message &);
    void releaseRx(unsigned link);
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
