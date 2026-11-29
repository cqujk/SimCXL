/* SPDX-License-Identifier: BSD-3-Clause */
#include "simbricks/cxl_pbr_host.hh"

#include <algorithm>
#include <cstring>
#include <sstream>
#include <stdexcept>
#include "base/logging.hh"

namespace gem5::simbricks::cxl
{

PbrHostAdapter::HostPort::HostPort(const std::string &n, PbrHostAdapter &o)
    : ResponsePort(n), owner(o) {}
AddrRangeList PbrHostAdapter::HostPort::getAddrRanges() const
{ return owner.addressRanges; }
bool PbrHostAdapter::HostPort::recvTimingReq(PacketPtr p)
{ return owner.timingRequest(p); }
void PbrHostAdapter::HostPort::recvRespRetry()
{
    panic_if(!owner.responseBlocked, "unsolicited PBR host response retry");
    owner.responseBlocked = false;
    owner.processResponses();
}
Tick PbrHostAdapter::HostPort::recvAtomic(PacketPtr p)
{ return owner.functionalRequest(p); }
void PbrHostAdapter::HostPort::recvFunctional(PacketPtr p)
{ owner.functionalRequest(p); }

PbrHostAdapter::PbrHostAdapter(const CXLPbrHostAdapterParams &p)
    : Fabric(p, p.link_latency, p.sync_interval, p.queue_depth,
             p.ring_entries, p.sync, p.trace_path, p.stop_file,
             p.wall_timeout_ms, pbr::WireVersion),
      port(name() + ".port", *this), hostId(p.host_id), hostPid(p.host_pid),
      depth(p.queue_depth), sendLatency(p.send_latency), syncMode(p.sync),
      txEvent([this] { processTx(); }, name() + ".tx"),
      responseEvent([this] { processResponses(); }, name() + ".response")
{
    fatal_if(p.host_pid >= pbr::LocalPid || !depth || !sendLatency,
             "%s: invalid PID, depth or flit serialization latency", name());
    if (p.ranges.empty()) {
        fatal_if(!pbr::validWindow(p.base_address, p.size),
                 "%s: HPA window must use nonzero 256MiB-aligned Base/Size", name());
        addressRanges.push_back(RangeSize(p.base_address, p.size));
    } else {
        try {
            for (const auto &line : p.ranges) {
                const auto comma = line.find(',');
                if (comma == std::string::npos ||
                    line.find(',', comma + 1) != std::string::npos)
                    throw std::invalid_argument("expected HPA base,size");
                auto number = [](const std::string &s) {
                    if (s.empty() || s.find_first_not_of(" \t\r\n") ==
                        std::string::npos || s.find('-') != std::string::npos)
                        throw std::invalid_argument("invalid unsigned address");
                    size_t used;
                    const auto n = std::stoull(s, &used, 0);
                    if (s.find_first_not_of(" \t\r\n", used) != std::string::npos)
                        throw std::invalid_argument("invalid address suffix");
                    return n;
                };
                const auto base = number(line.substr(0, comma));
                const auto size = number(line.substr(comma + 1));
                if (!pbr::validWindow(base, size))
                    throw std::invalid_argument("unaligned/overflowing HPA window");
                addressRanges.push_back(RangeSize(base, size));
            }
        } catch (const std::exception &e) {
            fatal("%s: invalid host ranges: %s", name(), e.what());
        }
        addressRanges.sort([](const auto &a, const auto &b) {
            return a.start() < b.start();
        });
        const AddrRange *previous = nullptr;
        for (const auto &range : addressRanges) {
            fatal_if(previous && range.start() < previous->end(),
                     "%s: overlapping host windows", name());
            previous = &range;
        }
    }
    addLink(p.socket, p.shm_path, p.listen, Host, SwitchUp);
}

Port &PbrHostAdapter::getPort(const std::string &n, PortID index)
{
    if (n == "port") return port;
    return Fabric::getPort(n, index);
}

void PbrHostAdapter::init()
{
    fatal_if(!port.isConnected(), "%s: host port is not connected", name());
    Fabric::init();
    port.sendRangeChange();
}

void PbrHostAdapter::validatePacket(PacketPtr packet) const
{
    panic_if(packet->cacheResponding() || !packet->isRequest() ||
             (!packet->isRead() && !packet->isWrite()) || packet->req->isMasked(),
             "%s: unsupported CXL host packet", name());
    const auto address = packet->getAddr();
    const auto length = packet->getSize();
    const bool decoded = std::any_of(addressRanges.begin(), addressRanges.end(),
        [=](const auto &r) { return pbr::contains(address, length, r.start(), r.size()); });
    panic_if(!decoded || !length || length > 64 || (address & 63) + length > 64,
             "%s: CXL host access outside declared ranges or crosses cacheline", name());
    const bool exclusiveFill = packet->cmd == MemCmd::ReadExReq &&
        packet->fromCache() && !packet->req->isUncacheable() &&
        !(length & (length - 1)) && !(address & (length - 1));
    panic_if(packet->isLLSC() || packet->isLockedRMW() ||
             (packet->isRead() && packet->isWrite()) ||
             ((packet->isAtomicOp() || packet->req->isLockedRMW()) && !exclusiveFill),
             "%s: device-side atomics/locked operations are not modeled", name());
}

pbr::Transaction
PbrHostAdapter::encodePacket(PacketPtr packet, uint64_t tag) const
{
    pbr::Transaction t;
    t.tag = tag;
    t.hpa = packet->getAddr();
    t.length = packet->getSize();
    if (packet->isWrite()) {
        t.opcode = t.length == 64 ? pbr::Opcode::MemWr : pbr::Opcode::MemWrPtl;
        t.byteEnable = pbr::byteMask(t.hpa, t.length);
        std::copy_n(packet->getConstPtr<uint8_t>(), t.length, t.data.begin());
    }
    pbr::validate(t);
    return t;
}

bool PbrHostAdapter::timingRequest(PacketPtr packet)
{
    if (packet->isCleanEviction()) {
        pendingDelete.reset(packet);
        return true;
    }
    validatePacket(packet);
    if (frozen || pending.size() >= depth) {
        retryRequest = true;
        return false;
    }
    panic_if(!nextTag, "%s: CXL host tag space exhausted", name());
    const auto id = nextTag++;
    const Tick ready = curTick() + packet->headerDelay + packet->payloadDelay;
    packet->headerDelay = packet->payloadDelay = 0;
    Pending item{packet, encodePacket(packet, id), ready,
                 packet->needsResponse(), false};
    pending.emplace(id, item); // Includes reserved receive/completion storage.
    txQueues[pbr::creditChannel(item.request)].push_back(id);
    ++accepted;
    packet->isRead() ? ++reads : ++writes;
    trace("host_accept", 0, pbr::encode(item.request));
    wakeTx();
    return true;
}

Tick PbrHostAdapter::functionalRequest(PacketPtr packet)
{
    panic_if(syncMode, "%s: functional/atomic path requires sync=False", name());
    if (packet->isCleanEviction()) return 1;
    validatePacket(packet);
    panic_if(frozen, "%s: functional request after freeze", name());
    // pollFunctional cannot execute local gem5 timing events while blocked.
    // Functional transport is an exclusive mode, never an interleaving with
    // pending timing traffic whose tx/response events still need to execute.
    panic_if(!pending.empty() || txBusy || !txQueues[0].empty() ||
             !txQueues[1].empty() || !responseQueue.empty(),
             "%s: cannot mix functional accesses with pending timing traffic", name());
    while (pending.size() >= depth) pollFunctional();
    panic_if(!nextTag, "%s: CXL host tag space exhausted", name());
    const auto id = nextTag++;
    Pending item{packet, encodePacket(packet, id), curTick(),
                 packet->needsResponse(), true};
    pending.emplace(id, item);
    ++accepted;
    packet->isRead() ? ++reads : ++writes;
    while (!reserveTx(0, pbr::creditChannel(item.request))) pollFunctional();
    pending.at(id).sent = true;
    sendReserved(0, pbr::encode(item.request));
    ++sentFlits;
    trace("host_request_send", 0, pbr::encode(item.request));
    while (!pending.at(id).completed) pollFunctional();
    pending.erase(id);
    maybeRetry();
    return 1;
}

void PbrHostAdapter::wakeTx()
{
    if (txBusy) return;
    Tick ready = MaxTick;
    for (const auto &q : txQueues)
        if (!q.empty()) ready = std::min(ready, pending.at(q.front()).ready);
    if (ready == MaxTick) return;
    ready = std::max(curTick(), ready);
    if (!txEvent.scheduled()) schedule(txEvent, ready);
    else if (ready < txEvent.when()) reschedule(txEvent, ready);
}

void PbrHostAdapter::processTx()
{
    if (txBusy) {
        auto &item = pending.at(activeTag);
        item.sent = true;
        sendReserved(0, pbr::encode(item.request));
        ++sentFlits;
        trace("host_request_send", 0, pbr::encode(item.request));
        txBusy = false;
    }
    Tick future = MaxTick;
    for (unsigned n = 0; n < txQueues.size(); ++n) {
        const unsigned c = (nextChannel + n) % txQueues.size();
        auto &q = txQueues[c];
        if (q.empty()) continue;
        auto &item = pending.at(q.front());
        if (item.ready > curTick()) {
            future = std::min(future, item.ready);
            continue;
        }
        if (!reserveTx(0, c)) continue;
        activeTag = q.front();
        q.pop_front();
        nextChannel = (c + 1) % txQueues.size();
        txBusy = true;
        trace("host_tx_start", 0, pbr::encode(item.request));
        schedule(txEvent, curTick() + sendLatency);
        return;
    }
    if (future != MaxTick) schedule(txEvent, future);
}

void PbrHostAdapter::onCredit(unsigned link)
{
    panic_if(link, "%s: invalid host credit link", name());
    wakeTx();
}

void PbrHostAdapter::onMessage(unsigned link, const Message &message)
{
    const auto response = pbr::decode(message);
    panic_if(link || response.format != pbr::Format::Host ||
             pbr::isRequest(response), "%s: invalid host response format", name());
    auto it = pending.find(response.tag);
    panic_if(it == pending.end(), "%s: unknown/duplicate host response", name());
    auto &item = it->second;
    panic_if(!item.sent || item.completed ||
             pbr::isRead(item.request) != pbr::isRead(response) ||
             item.request.length != response.length,
             "%s: mismatched host response", name());
    trace("host_response_recv", link, message);
    if (pbr::isRead(response) && response.status == pbr::Status::Success)
        item.packet->setData(response.data.data());
    if (item.needResponse) {
        item.packet->makeResponse();
        item.packet->cxl_cmd = pbr::isRead(response) ? MemCmd::S2MDRS : MemCmd::S2MNDR;
        if (response.status != pbr::Status::Success) item.packet->setBadAddress();
    }
    if (response.status != pbr::Status::Success) ++errors;
    item.completed = true;
    ++completed;
    trace("host_complete", link, message);
    releaseRx(link, pbr::creditChannel(response));
    if (item.functional) return;
    if (item.needResponse) {
        responseQueue.push_back(response.tag);
        if (!responseBlocked && !responseEvent.scheduled())
            schedule(responseEvent, curTick());
    } else {
        delete item.packet;
        pending.erase(it);
        maybeRetry();
    }
}

void PbrHostAdapter::processResponses()
{
    while (!responseQueue.empty() && !responseBlocked) {
        const auto id = responseQueue.front();
        if (!port.sendTimingResp(pending.at(id).packet)) {
            responseBlocked = true;
            return;
        }
        responseQueue.pop_front();
        pending.erase(id);
        maybeRetry();
    }
}

void PbrHostAdapter::maybeRetry()
{
    if (retryRequest && !frozen && pending.size() < depth) {
        retryRequest = false;
        port.sendRetryReq();
    }
}

bool PbrHostAdapter::modelIdle() const
{
    return pending.empty() && txQueues[0].empty() && txQueues[1].empty() &&
        responseQueue.empty() && !txBusy && !txEvent.scheduled() &&
        !responseEvent.scheduled();
}

std::string PbrHostAdapter::result() const
{
    std::ostringstream out;
    out << "{\"host_id\":" << hostId << ",\"host_pid\":" << hostPid
        << ",\"accepted\":" << accepted << ",\"completed\":" << completed
        << ",\"reads\":" << reads << ",\"writes\":" << writes
        << ",\"errors\":" << errors << ",\"pending\":" << pending.size()
        << ",\"inflight\":" << pending.size()
        << ",\"flits_sent\":" << sentFlits
        << ",\"flit_bytes\":" << pbr::Flit::WireBytes
        << ",\"idle\":" << (modelIdle() && transportIdle() ? "true" : "false")
        << ",\"transport\":" << transportJson() << '}';
    return out.str();
}

} // namespace gem5::simbricks::cxl
