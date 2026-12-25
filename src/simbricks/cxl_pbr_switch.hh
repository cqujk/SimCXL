#ifndef __SIMBRICKS_CXL_PBR_SWITCH_HH__
#define __SIMBRICKS_CXL_PBR_SWITCH_HH__

#include <cstdint>
#include <deque>
#include <map>
#include <memory>
#include <set>
#include <string>
#include <utility>
#include <vector>

#include "params/CXLStaticPbrSwitch.hh"
#include "sim/eventq.hh"
#include "simbricks/cxl_crossbar.hh"
#include "simbricks/cxl_cell_crossbar.hh"
#include "simbricks/cxl_transport.hh"

namespace gem5::simbricks::cxl
{

/**
 * Statically configured PBR data plane with independently shared physical
 * outputs.  Source/HPA decoding and MLD conversion live at the edges; transit
 * forwarding uses only the destination PID.  Tags are never rewritten.
 *
 * This is a transaction/semantic-Flit model, not a PCIe configuration-space
 * implementation.  The four direct lookup relations describe the state after control-plane setup.
 * No VCS/vPPB objects are instantiated; legacy binding rows are optional.
 */
class StaticPbrSwitch : public Fabric
{
  private:
    static constexpr unsigned CreditClasses = pbr::CreditChannels;

    enum class PortKind { Host, Fabric, MLD };

    struct PortInfo
    {
        PortKind kind;
        uint16_t pid;
        uint64_t received = 0;
        uint64_t sent = 0;
        uint64_t requestFlits = 0;
        uint64_t responseFlits = 0;
        uint64_t peakQueued = 0;
    };

    struct Decoder
    {
        uint16_t hostPid;
        uint64_t base;
        uint64_t size;
        uint16_t targetPid;
    };

    struct Candidate
    {
        Message message{};
        unsigned ingress = 0;
        unsigned inputChannel = 0;
        Tick ready = 0;
        bool request = false;
    };

    struct Output
    {
        // Separate logical inputs avoid a blocked class preventing other
        // independent message classes from making progress.
        std::vector<std::deque<Candidate>> inputs;
        unsigned nextQueue = 0;
        bool busy = false;
        Candidate active;
        EventFunctionWrapper event;

        Output(StaticPbrSwitch &, unsigned index, unsigned inputCount);
    };

    const Tick routeLatency;
    const Tick sendLatency;
    const std::string xbarMode, xbarExecution;
    const Tick xbarCycle;
    std::unique_ptr<pbr::Crossbar> xbar;
    std::unique_ptr<pbr::CellCrossbar> cells;
    uint64_t routingContext = 0, earliestCellCycle = 0;
    unsigned routingSlots = 0;
    bool streamCells() const override { return bool(cells); }
    void onCell(unsigned, uint64_t, unsigned, const Message &) override;
    EventFunctionWrapper xbarEvent;
    std::vector<PortInfo> ports;
    std::vector<Decoder> decoders;
    std::set<std::pair<uint16_t, uint16_t>> bindings;
    std::map<std::pair<unsigned, uint16_t>, unsigned> routes;
    std::map<std::pair<unsigned, uint16_t>, uint16_t> hostToLd;
    std::map<std::pair<unsigned, uint16_t>, uint16_t> ldToHost;
    std::vector<std::unique_ptr<Output>> outputs;

    uint64_t requests = 0;
    uint64_t responses = 0;
    uint64_t reads = 0;
    uint64_t writes = 0;
    uint64_t errorResponses = 0;
    uint64_t biSnoops = 0, biResponses = 0;
    uint64_t arbitrations = 0;
    uint64_t localBindings = 0;
    uint64_t inflight = 0;

    const Decoder *decodeAddress(uint16_t hostPid, uint64_t hpa,
                                 unsigned length) const;
    void rejectRequest(unsigned ingress, unsigned inputChannel,
                       const pbr::Transaction &, pbr::Status);
    void forward(unsigned ingress, unsigned inputChannel,
                 pbr::Transaction);
    void queue(unsigned output, unsigned ingress, unsigned inputChannel,
               const pbr::Transaction &);
    void enqueueOutput(unsigned output, unsigned channel, const Candidate &);
    void wakeCrossbar(Tick when);
    void processCrossbar();
    void processOutput(unsigned output);
    void wakeOutput(unsigned output);
    void onMessage(unsigned link, const Message &) override;
    void onCredit(unsigned link) override;
    bool modelIdle() const override;

  public:
    explicit StaticPbrSwitch(const CXLStaticPbrSwitchParams &);
    std::string result() const override;
};

} // namespace gem5::simbricks::cxl

#endif // __SIMBRICKS_CXL_PBR_SWITCH_HH__
