#include "simbricks/cxl_pbr_switch.hh"

#include <algorithm>
#include <limits>
#include <sstream>
#include <stdexcept>

#include "base/logging.hh"

namespace gem5::simbricks::cxl
{

namespace
{

bool
validPid(uint64_t pid)
{
    // FFFh is reserved for local processing and is not assigned to targets.
    return pid < pbr::LocalPid;
}

bool
inside(uint64_t address, unsigned length, uint64_t base, uint64_t size)
{
    return length && length <= size && address >= base &&
        address - base <= size - length;
}

std::vector<uint64_t>
numbers(const std::string &line, size_t fields)
{
    std::vector<uint64_t> result;
    std::istringstream input(line);
    std::string token;
    while (std::getline(input, token, ',')) {
        const auto first = token.find_first_not_of(" \t\r\n");
        if (first == std::string::npos)
            throw std::invalid_argument("empty table field");
        const auto last = token.find_last_not_of(" \t\r\n");
        token = token.substr(first, last - first + 1);
        if (token.front() == '-' || token.front() == '+')
            throw std::invalid_argument("table fields must be unsigned");
        size_t consumed = 0;
        const uint64_t value = std::stoull(token, &consumed, 0);
        if (consumed != token.size())
            throw std::invalid_argument("non-numeric table field");
        result.push_back(value);
    }
    if (line.empty() || line.back() == ',' || result.size() != fields)
        throw std::invalid_argument("wrong number of table fields");
    return result;
}

} // anonymous namespace

StaticPbrSwitch::Output::Output(StaticPbrSwitch &owner, unsigned index,
                               unsigned inputCount)
    : inputs(inputCount),
      event([&owner, index] { owner.processOutput(index); },
            owner.name() + ".output" + std::to_string(index))
{}

StaticPbrSwitch::StaticPbrSwitch(const CXLStaticPbrSwitchParams &p)
    : Fabric(p, p.link_latency, p.sync_interval, p.queue_depth,
             p.ring_entries, p.sync, p.trace_path, p.stop_file,
             p.wall_timeout_ms, pbr::WireVersion, p.parallel_start,
             p.profile_transport, p.fast_transport, p.partition_member),
      routeLatency(p.route_latency),
      sendLatency(p.flit_mode == "packed" ? 0 : p.send_latency),
      xbarMode(p.xbar_mode), xbarExecution(p.xbar_execution),
      xbarCycle(p.xbar_cycle),
      xbarEvent([this] { processCrossbar(); }, name() + ".xbar", false, -10)
{
    const size_t count = p.sockets.size();
    fatal_if(!count || p.listen.size() != count ||
             p.port_kinds.size() != count || p.port_pids.size() != count,
             "%s: sockets/listen/port_kinds/port_pids must have equal, "
             "nonzero lengths", name());
    configureFlits(p.flit_mode, p.flit_latency, p.pack_timeout, p.pack_policy, p.rx_dispatch);
    fatal_if(!p.send_latency, "%s: Flit serialization latency must be positive", name());
    fatal_if(count > std::numeric_limits<unsigned>::max() / CreditClasses,
             "%s: too many ports", name());

    if (xbarMode == "cell-voq") {
        fatal_if(p.flit_mode != "packed" || p.xbar_bytes != 16 || !xbarCycle ||
                 !p.xbar_depth || xbarExecution != "cycle",
                 "%s: cell-voq requires packed, 16B, positive cycle/depth and cycle engine", name());
        cells = std::make_unique<pbr::CellCrossbar>(count, p.xbar_depth, p.queue_depth);
    } else if (xbarMode != "off") {
        fatal_if((xbarMode != "fifo" && xbarMode != "voq") || !xbarCycle ||
                 !p.xbar_depth || !p.xbar_bytes || p.xbar_bytes > 256,
                 "%s: invalid crossbar configuration", name());
        using Engine = pbr::Crossbar::Execution;
        fatal_if(xbarExecution != "cycle" && xbarExecution != "event" &&
                 xbarExecution != "sparse", "%s: invalid xbar engine", name());
        const auto engine = xbarExecution == "sparse" ? Engine::Sparse :
            xbarExecution == "event" ? Engine::Event : Engine::CycleStep;
        xbar = std::make_unique<pbr::Crossbar>(count, xbarMode == "voq",
                                               p.xbar_bytes, p.xbar_depth, engine);
    }
    std::set<uint16_t> localPids;
    for (unsigned i = 0; i < count; ++i) {
        const auto &kind = p.port_kinds[i];
        fatal_if(!validPid(p.port_pids[i]),
                 "%s: invalid port PID at index %u", name(), i);
        const uint16_t pid = p.port_pids[i];
        fatal_if(!localPids.insert(pid).second,
                 "%s: duplicate local port PID %#x", name(), pid);
        PortKind portKind;
        uint32_t role, peer;
        if (kind == "host") {
            portKind = PortKind::Host;
            role = SwitchUp;
            peer = Host;
        } else if (kind == "fabric") {
            portKind = PortKind::Fabric;
            role = peer = SwitchFabric;
        } else if (kind == "mld") {
            portKind = PortKind::MLD;
            role = SwitchDown;
            peer = Device;
        } else {
            fatal("%s: unknown port kind '%s' at index %u", name(), kind, i);
        }
        ports.push_back({portKind, pid});
        addLink(p.sockets[i], "", p.listen[i], role, peer);
    }

    try {
        for (const auto &line : p.decoders) {
            const auto v = numbers(line, 4);
            fatal_if(!validPid(v[0]) || !validPid(v[3]) ||
                     !pbr::validWindow(v[1], v[2]),
                     "%s: HDM decoder must have valid PIDs and aligned, "
                     "non-overflowing 256MiB Base/Size: %s", name(), line);
            Decoder decoder{uint16_t(v[0]), v[1], v[2], uint16_t(v[3])};
            for (const auto &old : decoders) {
                if (old.hostPid != decoder.hostPid)
                    continue;
                const bool overlap = old.base <= decoder.base ?
                    decoder.base - old.base < old.size :
                    old.base - decoder.base < decoder.size;
                fatal_if(overlap, "%s: overlapping HDM windows for PID %#x",
                         name(), decoder.hostPid);
            }
            decoders.push_back(decoder);
        }
        for (const auto &line : p.bindings) {
            const auto v = numbers(line, 2);
            fatal_if(!validPid(v[0]) || !validPid(v[1]),
                     "%s: invalid binding PID: %s", name(), line);
            const bool localFabric = std::any_of(ports.begin(), ports.end(),
                [&v](const auto &port) {
                    return port.kind == PortKind::Fabric && port.pid == v[1];
                });
            fatal_if(!localFabric ||
                     !bindings.emplace(uint16_t(v[0]), uint16_t(v[1])).second,
                     "%s: duplicate binding or binding to a nonlocal FPort: %s",
                     name(), line);
        }
        for (const auto &line : p.ld_mappings) {
            const auto v = numbers(line, 3);
            fatal_if(v[0] >= count || ports[v[0]].kind != PortKind::MLD ||
                     !validPid(v[1]) || v[2] > 15,
                     "%s: invalid MLD mapping: %s", name(), line);
            const auto forwardKey = std::make_pair(unsigned(v[0]), uint16_t(v[1]));
            const auto reverseKey = std::make_pair(unsigned(v[0]), uint16_t(v[2]));
            fatal_if(!hostToLd.emplace(forwardKey, uint16_t(v[2])).second ||
                     !ldToHost.emplace(reverseKey, uint16_t(v[1])).second,
                     "%s: MLD mappings must be one-to-one on each port: %s",
                     name(), line);
        }
        for (const auto &line : p.routes) {
            const auto v = numbers(line, 3);
            fatal_if(v[0] >= count || v[2] >= count || !validPid(v[1]),
                     "%s: invalid ingress/DPID/egress route: %s", name(), line);
            fatal_if(!routes.emplace(std::make_pair(unsigned(v[0]), uint16_t(v[1])),
                                     unsigned(v[2])).second,
                     "%s: duplicate DRT entry: %s", name(), line);
            const auto &egress = ports[v[2]];
            fatal_if(egress.kind != PortKind::Fabric && egress.pid != v[1],
                     "%s: edge route DPID differs from its edge port PID: %s",
                     name(), line);
        }
    } catch (const std::exception &error) {
        fatal("%s: invalid static PBR table: %s", name(), error.what());
    }
    // A statically attached switch may have no selected traffic paths (for
    // example, an unused part of a cyclic fabric). Its links must still
    // handshake and synchronize. Unknown requests use the normal reject path.
    std::map<uint16_t, unsigned> decoderCounts;
    for (const auto &decoder : decoders)
        fatal_if(++decoderCounts[decoder.hostPid] > 32,
                 "%s: more than 32 HDM decoders in host PID %#x context",
                 name(), decoder.hostPid);
    for (unsigned i = 0; i < count; ++i)
        outputs.emplace_back(std::make_unique<Output>(
            *this, i, count * CreditClasses));
}

const StaticPbrSwitch::Decoder *
StaticPbrSwitch::decodeAddress(uint16_t hostPid, uint64_t hpa,
                                unsigned length) const
{
    for (const auto &decoder : decoders)
        if (decoder.hostPid == hostPid &&
            inside(hpa, length, decoder.base, decoder.size))
            return &decoder;
    return nullptr;
}

void
StaticPbrSwitch::rejectRequest(unsigned ingress, unsigned inputChannel,
                                const pbr::Transaction &request,
                                pbr::Status status)
{
    panic_if(!pbr::isRequest(request),
             "%s: attempted to reject a response", name());
    pbr::Transaction response = pbr::responseFor(request, status);
    ++errorResponses;
    trace("switch_request_error", ingress, pbr::encode(response));
    if (ports[ingress].kind == PortKind::Host) {
        // Locally rejected host accesses need no fabricated self-route in
        // the fabric DRT. The ingress itself supplies the return context.
        panic_if(response.dpid != ports[ingress].pid,
                 "%s: local rejection lost its host context", name());
        response.format = pbr::Format::Host;
        response.spid = response.dpid = response.ldid = 0;
        queue(ingress, ingress, inputChannel, response);
        return;
    }
    if (ports[ingress].kind == PortKind::Fabric) {
        // This is a locally generated response, not a transit hairpin.
        // Return it over the incoming hop with the original source as DPID;
        // the peer resumes ordinary destination-based response forwarding.
        // Normal DRT entries therefore remain free of ingress==egress turns.
        queue(ingress, ingress, inputChannel, response);
        return;
    }
    panic("%s: request rejection on a nonrequesting MLD ingress", name());
}

void
StaticPbrSwitch::forward(unsigned ingress, unsigned inputChannel,
                          pbr::Transaction message)
{
    const auto route = routes.find({ingress, message.dpid});
    if (route == routes.end()) {
        if (pbr::isRequest(message)) {
            rejectRequest(ingress, inputChannel, message,
                          pbr::Status::DecodeError);
            return;
        }
        panic("%s: no DRT response route at ingress %u for DPID %#x", name(),
              ingress, message.dpid);
    }
    const unsigned output = route->second;
    panic_if(output == ingress,
             "%s: static route reflects traffic onto its ingress %u", name(),
             ingress);
    const auto &destination = ports.at(output);
    if (destination.kind == PortKind::Host) {
        panic_if((pbr::isRequest(message) || pbr::isBIRsp(message)) ||
                 message.dpid != destination.pid,
                 "%s: downstream message or incorrect DPID routed to host edge", name());
        if (pbr::isBISnp(message))
            message.biId = message.spid;
        message.format = pbr::Format::Host;
        message.spid = message.dpid = message.ldid = 0;
    } else if (destination.kind == PortKind::MLD) {
        panic_if((!pbr::isRequest(message) && !pbr::isBIRsp(message)) ||
                 message.dpid != destination.pid,
                 "%s: upstream message or incorrect DPID routed to MLD edge", name());
        const auto ld = hostToLd.find({output, message.spid});
        if (ld == hostToLd.end()) {
            rejectRequest(ingress, inputChannel, message,
                          pbr::Status::AccessDenied);
            return;
        }
        message.format = pbr::Format::MLD;
        if (pbr::isBIRsp(message)) {
            // BISnp/BIRsp carry the link-local LD in BI-ID, not LD-ID.
            message.biId = ld->second;
            message.ldid = 0;
        } else {
            message.ldid = ld->second;
        }
        message.spid = message.dpid = 0;
    }
    queue(output, ingress, inputChannel, message);
}

void
StaticPbrSwitch::queue(unsigned output, unsigned ingress,
                        unsigned inputChannel, const pbr::Transaction &message)
{
    const unsigned channel = pbr::creditChannel(message);
    panic_if(channel >= CreditClasses || inputChannel >= CreditClasses,
             "%s: unsupported PBR credit class", name());
    if (cells) {
        const Tick ready = curTick() + routeLatency;
        const auto cycle = std::max<uint64_t>(earliestCellCycle,
            ready / xbarCycle + (ready % xbarCycle != 0));
        cells->header(ingress, output, inputChannel, routingContext, message,
                      routingSlots, cycle);
        wakeCrossbar(cycle * xbarCycle);
        return;
    }
    if (xbar) {
        const Tick ready = curTick() + routeLatency;
        const Tick cycle = ready / xbarCycle + (ready % xbarCycle != 0);
        xbar->enqueue(ingress, output, inputChannel, message, cycle);
        wakeCrossbar(cycle * xbarCycle);
        return;
    }
    enqueueOutput(output, channel, {pbr::encode(message), ingress, inputChannel,
                                   curTick() + routeLatency, pbr::isRequest(message)});
}

void
StaticPbrSwitch::wakeCrossbar(Tick when)
{
    if (!xbarEvent.scheduled())
        schedule(xbarEvent, when);
    else if (when < xbarEvent.when())
        reschedule(xbarEvent, when);
}

void
StaticPbrSwitch::processCrossbar()
{
    if (cells) {
        const auto cycle = curTick() / xbarCycle;
        earliestCellCycle = cycle + 1;
        const auto next = cells->step(cycle,
            [this](const auto &t, unsigned index) {
                trace("cell_move", t.output, pbr::encode(t.message),
                      (uint64_t(t.input) << 48) | (t.context << 3) | index);
            },
            [this](const auto &t) {
                const auto m = pbr::encode(t.message);
                trace("xbar_finish", t.output, m, t.input);
                releaseRx(t.input, t.rxClass);
                enqueueOutput(t.output, t.txClass, {m, t.input, t.rxClass,
                              curTick(), pbr::isRequest(t.message)});
            });
        if (next != pbr::CellCrossbar::Never) wakeCrossbar(next * xbarCycle);
        return;
    }
    using Transfer = pbr::Crossbar::Transfer;
    const auto next = xbar->step(curTick() / xbarCycle,
        [this](const Transfer &t) {
            trace("xbar_start", t.output, t.message, t.input);
        },
        [this](const Transfer &t) {
            trace("xbar_finish", t.output, t.message, t.input);
            // A failed request may have become a response. Return its original
            // input credit, but occupy the translated class at the output.
            releaseRx(t.input, t.rxClass);
            enqueueOutput(t.output, t.txClass,
                {t.message, t.input, t.rxClass, curTick(),
                 pbr::isRequest(pbr::decode(t.message))});
        });
    if (next != pbr::Crossbar::Never)
        wakeCrossbar(next * xbarCycle);
}

void
StaticPbrSwitch::enqueueOutput(unsigned output, unsigned channel,
                               const Candidate &candidate)
{
    auto &port = *outputs.at(output);
    port.inputs.at(candidate.ingress * CreditClasses + channel).push_back(candidate);
    uint64_t queued = port.busy ? 1 : 0;
    for (const auto &input : port.inputs)
        queued += input.size();
    ports[output].peakQueued = std::max(ports[output].peakQueued, queued);
    wakeOutput(output);
}

void
StaticPbrSwitch::onCell(unsigned link, uint64_t context, unsigned index,
                        const Message &wire)
{
    if (!index) {
        routingContext = context;
        routingSlots = 1 + pbr::slot::payloadSlots(pbr::decode(wire));
        onMessage(link, wire); // one routing decision, even across FLITs
        routingContext = 0;
    } else {
        const auto cycle = std::max<uint64_t>(earliestCellCycle,
            curTick() / xbarCycle + (curTick() % xbarCycle != 0));
        cells->data(link, context, index, wire.data, cycle);
        wakeCrossbar(cycle * xbarCycle);
    }
}

void
StaticPbrSwitch::onMessage(unsigned link, const Message &wire)
{
    panic_if(link >= ports.size(), "%s: receive on unknown port", name());
    pbr::Transaction message;
    try {
        message = pbr::decode(wire);
        pbr::validate(message);
    } catch (const std::exception &error) {
        panic("%s: malformed PBR message on port %u: %s", name(), link,
              error.what());
    }
    const unsigned inputChannel = pbr::creditChannel(message);
    const bool request = pbr::isRequest(message);
    if (pbr::isBISnp(message)) ++biSnoops;
    if (pbr::isBIRsp(message)) ++biResponses;
    ++ports[link].received;
    ++inflight;
    if (request) {
        ++requests;
        pbr::isRead(message) ? ++reads : ++writes;
    } else {
        ++responses;
    }
    trace(request ? "switch_request_recv" : "switch_response_recv", link, wire);

    const auto &source = ports[link];
    if (source.kind == PortKind::Host) {
        panic_if((!request && !pbr::isBIRsp(message)) ||
                 message.format != pbr::Format::Host,
                 "%s: host edge requires a host-format downstream message", name());
        message.format = pbr::Format::PBR;
        message.spid = source.pid;
        message.ldid = 0;
        if (pbr::isBIRsp(message)) {
            // Host-side BI-ID identifies the originating device edge PID.
            // No HPA is present in BIRsp, so never use the address table here.
            message.dpid = message.biId;
            message.biId = 0;
        } else {
            const auto *decoder = decodeAddress(source.pid, message.hpa,
                                                 message.length);
            if (!decoder) {
                rejectRequest(link, inputChannel, message, pbr::Status::DecodeError);
                return;
            }
            message.dpid = decoder->targetPid;
        }
    } else if (source.kind == PortKind::MLD) {
        panic_if(request || pbr::isBIRsp(message) ||
                 message.format != pbr::Format::MLD,
                 "%s: MLD edge requires an MLD-format upstream message", name());
        const uint16_t sourceLd = pbr::isBISnp(message) ?
            message.biId : message.ldid;
        panic_if(sourceLd > 15,
                 "%s: MLD BI-ID must contain only the low four LD bits", name());
        const auto owner = ldToHost.find({link, sourceLd});
        panic_if(owner == ldToHost.end(),
                 "%s: message from unbound LD %u on port %u", name(),
                 sourceLd, link);
        message.format = pbr::Format::PBR;
        message.dpid = owner->second;
        message.spid = pbr::isBISnp(message) ? source.pid : 0;
        message.ldid = message.biId = 0;
    } else {
        panic_if(message.format != pbr::Format::PBR,
                 "%s: FPort requires PBR format", name());
    }

    if (source.kind == PortKind::Fabric && request) {
        // An FPort PID is a local termination target, not an egress that can
        // be sent back to the peer.  The pair selects the downstream vUSP.
        const bool targetsLocalFPort = std::any_of(ports.begin(), ports.end(),
            [&message](const auto &port) {
                return port.kind == PortKind::Fabric &&
                    port.pid == message.dpid;
            });
        if (targetsLocalFPort) {
            if (!bindings.count({message.spid, message.dpid})) {
                rejectRequest(link, inputChannel, message,
                              pbr::Status::AccessDenied);
                return;
            }
            const auto *decoder = decodeAddress(message.spid, message.hpa,
                                                 message.length);
            if (!decoder) {
                rejectRequest(link, inputChannel, message,
                              pbr::Status::DecodeError);
                return;
            }
            const Message bound = pbr::encode(message);
            message.dpid = decoder->targetPid;
            ++localBindings;
            trace("switch_local_binding", link, bound, message.dpid);
        }
    }
    forward(link, inputChannel, message);
}

void
StaticPbrSwitch::wakeOutput(unsigned output)
{
    auto &port = *outputs.at(output);
    if (port.busy)
        return;
    Tick earliest = MaxTick;
    for (const auto &input : port.inputs)
        if (!input.empty())
            earliest = std::min(earliest, input.front().ready);
    if (earliest != MaxTick) {
        const Tick ready = std::max(curTick(), earliest);
        if (!port.event.scheduled())
            schedule(port.event, ready);
        else if (ready < port.event.when())
            reschedule(port.event, ready);
    }
}

void
StaticPbrSwitch::processOutput(unsigned output)
{
    auto &port = *outputs.at(output);
    if (port.busy) {
        const auto &candidate = port.active;
        sendReserved(output, candidate.message);
        trace(candidate.request ? "switch_request_send" : "switch_response_send",
              output, candidate.message, candidate.ingress);
        if (!xbar && !cells)
            releaseRx(candidate.ingress, candidate.inputChannel);
        ++ports[output].sent;
        candidate.request ? ++ports[output].requestFlits :
                            ++ports[output].responseFlits;
        panic_if(!inflight, "%s: switch receive accounting underflow", name());
        --inflight;
        port.busy = false;
    }

    const unsigned count = port.inputs.size();
    unsigned winner = count;
    Tick nextReady = MaxTick;
    for (unsigned offset = 0; offset < count; ++offset) {
        const unsigned index = (port.nextQueue + offset) % count;
        const auto &input = port.inputs[index];
        if (input.empty())
            continue;
        const auto &candidate = input.front();
        if (candidate.ready > curTick()) {
            nextReady = std::min(nextReady, candidate.ready);
            continue;
        }
        const unsigned channel = pbr::creditChannel(pbr::decode(candidate.message));
        if (reserveTx(output, channel)) {
            winner = index;
            break;
        }
    }
    if (winner == count) {
        // A ready but credit-blocked queue wakes on a credit, not by polling
        // at this same virtual Tick. Future-ready queues still get an event.
        if (nextReady != MaxTick)
            schedule(port.event, nextReady);
        return;
    }
    port.active = port.inputs[winner].front();
    port.inputs[winner].pop_front();
    if (cells) {
        cells->release(output, winner % CreditClasses);
        if (cells->pending()) wakeCrossbar((curTick() / xbarCycle + 1) * xbarCycle);
    } else if (xbar) {
        // Egress admission follows the clock edge; freed slots can be
        // reallocated on the next edge, not a second grant this cycle.
        xbar->release(output, winner % CreditClasses);
        if (xbar->pending())
            wakeCrossbar((curTick() / xbarCycle + 1) * xbarCycle);
    }
    port.nextQueue = (winner + 1) % count;
    port.busy = true;
    ++arbitrations;
    trace("switch_tx_start", output, port.active.message, port.active.ingress);
    schedule(port.event, curTick() + sendLatency);
}

void
StaticPbrSwitch::onCredit(unsigned link)
{
    panic_if(link >= outputs.size(), "%s: credit on unknown output", name());
    wakeOutput(link);
}

bool
StaticPbrSwitch::modelIdle() const
{
    if (inflight || xbarEvent.scheduled() || (xbar && !xbar->idle()) ||
        (cells && !cells->idle()))
        return false;
    for (const auto &output : outputs) {
        if (output->busy || output->event.scheduled())
            return false;
        for (const auto &input : output->inputs)
            if (!input.empty())
                return false;
    }
    return true;
}

std::string
StaticPbrSwitch::result() const
{
    uint64_t queued = 0;
    for (const auto &output : outputs)
        for (const auto &input : output->inputs)
            queued += input.size();
    std::ostringstream out;
    out << "{";
    if (cells) {
        const auto &s = cells->stats;
        out << "\"crossbar\":{\"mode\":\"cell-voq\",\"execution\":\"cycle\""
            << ",\"cycle_ticks\":" << xbarCycle << ",\"cell_bytes\":16"
            << ",\"events\":" << s.events << ",\"grants\":" << s.beats
            << ",\"beats\":" << s.beats << ",\"completions\":" << s.completions
            << ",\"early_headers\":" << s.earlyHeaders
            << ",\"capacity_cells\":" << cells->capacityCells()
            << ",\"peak_cells\":" << s.peakCells << ",\"peak_contexts\":" << s.peakContexts
            << ",\"peak_voq\":" << s.peakVoq << ",\"peak_parallel\":" << s.peakParallel
            << ",\"peak_buffered_per_class\":" << s.peakEgress
            << ",\"input_conflicts\":" << s.conflicts << ",\"buffer_blocks\":" << s.blocked << "},";
    } else if (xbar) {
        const auto &s = xbar->stats;
        out << "\"crossbar\":{\"mode\":\"" << xbarMode << "\""
            << ",\"execution\":\"" << xbarExecution << "\""
            << ",\"cycle_ticks\":" << xbarCycle
            << ",\"events\":" << s.events << ",\"grants\":" << s.grants
            << ",\"beats\":" << s.beats << ",\"completions\":" << s.completions
            << ",\"wait_cycles\":" << s.waitCycles
            << ",\"peak_parallel\":" << s.peakParallel
            << ",\"peak_buffered_per_class\":" << s.peakBuffered
            << ",\"input_conflicts\":" << s.inputConflicts
            << ",\"output_conflicts\":" << s.outputConflicts
            << ",\"buffer_blocks\":" << s.bufferBlocks << "},";
    }
    out << "\"model\":\"static-pbr\",\"requests\":" << requests
        << ",\"responses\":" << responses << ",\"reads\":" << reads
        << ",\"writes\":" << writes << ",\"inflight\":" << inflight
        << ",\"queued\":" << queued << ",\"arbitrations\":" << arbitrations
        << ",\"error_responses\":" << errorResponses
        << ",\"bi_snoops\":" << biSnoops
        << ",\"bi_responses\":" << biResponses
        << ",\"local_bindings\":" << localBindings
        << ",\"decoder_count\":" << decoders.size()
        << ",\"binding_count\":" << bindings.size()
        << ",\"route_count\":" << routes.size()
        << ",\"idle\":" << (modelIdle() && transportIdle() ? "true" : "false")
        << ",\"ports\":[";
    for (unsigned i = 0; i < ports.size(); ++i) {
        const auto &port = ports[i];
        if (i)
            out << ',';
        const char *kind = port.kind == PortKind::Host ? "host" :
            port.kind == PortKind::MLD ? "mld" : "fabric";
        out << "{\"index\":" << i << ",\"kind\":\"" << kind
            << "\",\"pid\":" << port.pid << ",\"received\":" << port.received
            << ",\"sent\":" << port.sent
            << ",\"request_flits\":" << port.requestFlits
            << ",\"response_flits\":" << port.responseFlits
            << ",\"wire_bytes\":" << port.sent * pbr::Flit::WireBytes
            << ",\"peak_queued\":" << port.peakQueued << '}';
    }
    out << "],\"transport\":" << transportJson() << '}';
    return out.str();
}

} // namespace gem5::simbricks::cxl
