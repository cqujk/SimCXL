/* SPDX-License-Identifier: BSD-3-Clause */
#include "simbricks/cxl_pbr_host.hh"

#include <algorithm>
#include <cstring>
#include <sstream>
#include <stdexcept>
#include "base/logging.hh"
#include "mem/packet_access.hh"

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
bool PbrHostAdapter::HostPort::recvTimingSnoopResp(PacketPtr p)
{ return owner.receiveSnoopResponse(p); }

PbrHostAdapter::PbrHostAdapter(const CXLPbrHostAdapterParams &p)
    : Fabric(p, p.link_latency, p.sync_interval, p.queue_depth,
             p.ring_entries, p.sync, p.trace_path, p.stop_file,
             p.wall_timeout_ms, pbr::WireVersion, p.parallel_start,
             p.profile_transport, p.fast_transport),
      OuterPermission(p.system), port(name() + ".port", *this), hostId(p.host_id), hostPid(p.host_pid),
      depth(p.queue_depth), pendingLimit(p.pending_limit ? p.pending_limit : p.queue_depth),
      sendLatency(p.flit_mode == "packed" ? 0 : p.send_latency), syncMode(p.sync),
      deferStart(p.defer_start), sharedFirst(p.permission_policy == "shared-first"),
      txEvent([this] { processTx(); }, name() + ".tx"),
      responseEvent([this] { processResponses(); }, name() + ".response"),
      biEvent([this] { processBIs(); }, name() + ".bi"),
      fm(p.fm_socket), mailbox(p.dc_mailbox)
{
    fatal_if(!sharedFirst && p.permission_policy != "eager-x",
             "%s: invalid permission policy", name());
    configureFlits(p.flit_mode, p.flit_latency, p.pack_timeout, p.pack_policy, p.rx_dispatch);
    fatal_if(p.host_pid >= pbr::LocalPid || !depth || !p.send_latency,
             "%s: invalid PID, depth or flit serialization latency", name());
    fatal_if(pendingLimit > 32767,
             "%s: pending limit plus write reserve must fit the tag space", name());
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
    for (const auto &row : p.coherent_ranges) {
        const auto comma = row.find(',');
        fatal_if(comma == std::string::npos, "%s: expected coherent base,size", name());
        const auto base = std::stoull(row.substr(0, comma), nullptr, 0);
        const auto bytes = std::stoull(row.substr(comma + 1), nullptr, 0);
        fatal_if(!bytes || (base & 63) || (bytes & 63),
                 "%s: invalid coherent range", name());
        const bool covered = std::any_of(addressRanges.begin(), addressRanges.end(),
            [=](const auto &r) { return pbr::contains(base, bytes, r.start(), r.size()); });
        fatal_if(!covered, "%s: coherent range is outside host windows", name());
        coherentRanges.push_back(RangeSize(base, bytes));
    }
    fatal_if(!coherentRanges.empty() && !syncMode,
             "%s: coherent memory requires timing synchronized transport", name());
    fatal_if(fm.enabled() && (!mailbox || (mailbox & 4095) ||
        !std::any_of(addressRanges.begin(), addressRanges.end(), [this](const auto &r) {
            return pbr::contains(mailbox, 4096, r.start(), r.size()); })),
        "%s: invalid DCD control page", name());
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

void PbrHostAdapter::startup()
{
    if (!deferStart) activateTransport();
}

void PbrHostAdapter::activateTransport()
{
    panic_if(activated, "%s: transport already activated", name());
    activated = true;
    Fabric::startup();
}

bool PbrHostAdapter::isCoherent(Addr address, unsigned length) const
{
    return std::any_of(coherentRanges.begin(), coherentRanges.end(),
        [=](const auto &r) { return pbr::contains(address, length, r.start(), r.size()); });
}

bool PbrHostAdapter::requiresGrant(Addr address) const
{
    if (!isCoherent(address)) return false;
    const auto it = bounds.find(address & ~Addr(63));
    return it == bounds.end() || it->second != Bound::Exclusive;
}

uint64_t PbrHostAdapter::allocateTag()
{
    for (unsigned n = 0; n < 65535; ++n) {
        const auto tag = nextTag;
        nextTag = nextTag == 65535 ? 1 : nextTag + 1;
        if (!pending.count(tag) && std::none_of(biContexts.begin(), biContexts.end(),
                [tag](const auto &e) { return e.second.conflictingTag == tag; }))
            return tag;
    }
    panic("%s: 16-bit Tag namespace exhausted", name());
}

void PbrHostAdapter::validatePacket(PacketPtr packet) const
{
    const bool ownership = isCoherent(packet->getAddr(), packet->getSize()) &&
        (packet->isUpgrade() || packet->cmd == MemCmd::InvalidateReq);
    panic_if(packet->cacheResponding() || !packet->isRequest() ||
             (!packet->isRead() && !packet->isWrite() && !ownership) || packet->req->isMasked(),
             "%s: unsupported CXL host packet", name());
    const auto address = packet->getAddr();
    const auto length = packet->getSize();
    const bool decoded = std::any_of(addressRanges.begin(), addressRanges.end(),
        [=](const auto &r) { return pbr::contains(address, length, r.start(), r.size()); });
    panic_if(!decoded || !length || length > 64 || (address & 63) + length > 64,
             "%s: CXL host access outside declared ranges or crosses cacheline", name());
    panic_if(isCoherent(address, length) && packet->isWrite() &&
             (packet->req->isUncacheable() ||
              (!packet->isEviction() && packet->cmd != MemCmd::WriteClean)),
             "%s: coherent shared stores require a WB cache and ownership; "
             "direct/UC writes are not supported (cmd=%s addr=%#llx bytes=%u "
             "uncacheable=%d from_cache=%d flags=%#llx)", name(),
             packet->cmdString(), (unsigned long long)address, length,
             packet->req->isUncacheable(), packet->fromCache(),
             (unsigned long long)packet->req->getFlags());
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
    t.coherent = isCoherent(t.hpa, t.length);
    if (t.coherent && (packet->isUpgrade() || packet->cmd == MemCmd::InvalidateReq)) {
        panic_if(packet->isUpgrade(),
                 "%s: outer upgrade must request data at the originating cache", name());
        t.opcode = pbr::Opcode::MemInv;
        t.needExclusive = true;
        t.metaValue = 2;
        t.snoopType = 3;
    }
    if (t.coherent && packet->isRead()) {
        const bool cacheable = !packet->req->isUncacheable();
        // Keep an existing X on a refetch. A clean eviction need not have
        // removed the holder, and downgrading it silently is unsafe.
        t.needExclusive = cacheable && (!sharedFirst || packet->needsWritable() ||
                                        !requiresGrant(t.hpa));
        t.metaValue = !cacheable ? 0 : (t.needExclusive ? 2 : 1);
        t.snoopType = !cacheable ? 2 : (t.needExclusive ? 3 : 1);
    }
    if (packet->isWrite()) {
        t.opcode = t.length == 64 ? pbr::Opcode::MemWr : pbr::Opcode::MemWrPtl;
        t.byteEnable = pbr::byteMask(t.hpa, t.length);
        // A local eviction does not prove that all upper copies are gone.
        // Keep X conservatively until BI; only BI writeback sends PutI.
        panic_if(t.coherent && requiresGrant(t.hpa),
                 "%s: dirty writeback without host X", name());
        t.metaValue = t.coherent ? 2 : 0;
        std::copy_n(packet->getConstPtr<uint8_t>(), t.length, t.data.begin());
    }
    pbr::validate(t);
    return t;
}

// A single outstanding doorbell per host. Polling always yields to the
// event loop; blocking on the FM here would deadlock SimBricks lookahead.
void PbrHostAdapter::pollManagement()
{
    if (!dcBusy) return;
    if (!dcSent) {
        // DC_RETURN must not overtake nonposted cache writebacks.
        if (regs[0] == 4 && (!pending.empty() || !biContexts.empty())) return;
        auto command = regs;
        command[7] = relativeTick();
        fm.send(command);
        dcSent = true;
        ++dcCommands;
    }
    if (!dcReplyReady) dcReplyReady = fm.receive(dcReply);
    if (dcReplyReady) {
        auto &result = dcReply;
        panic_if(result[0] != regs[0] || result[1] != regs[1] ||
                 result[2] != regs[2] || result[3] != regs[3] ||
                 (regs[0] != 1 && result[6] != regs[6]),
                 "%s: stale FM completion", name());
        // SimBricks permits bounded skew: don't expose a device ACK to
        // Linux at an earlier simulated time than the device commit.
        if (regs[0] == 2 || regs[0] == 4) {
            if (relativeTick() < result[5]) return;
            result[5] = regs[5];
        }
        regs = result;
        dcReplyReady = dcBusy = dcSent = false;
    }
}

bool PbrHostAdapter::management(PacketPtr packet)
{
    const auto offset = packet->getAddr() - mailbox;
    panic_if(!activated || offset >= 64 || (offset & 7) || packet->getSize() != 8 ||
             !packet->req->isUncacheable(), "%s: invalid FM MMIO access at %#x size %u",
             name(), packet->getAddr(), packet->getSize());
    const unsigned index = offset / 8;
    if (packet->isRead()) {
        if (index == 7) pollManagement();
        packet->setLE<uint64_t>(regs[index]);
    } else {
        panic_if(dcBusy || index == 7 || !packet->isWrite(), "invalid FM doorbell");
        regs[index] = packet->getLE<uint64_t>();
        if (index == 0) {
            dcBusy = true;
            regs[7] = UINT64_MAX;
            pollManagement();
        }
    }
    if (!packet->needsResponse()) {
        pendingDelete.reset(packet);
        return true;
    }
    const auto tag = allocateTag();
    packet->makeResponse();
    const Tick ready = curTick() + packet->headerDelay + packet->payloadDelay + 1;
    packet->headerDelay = packet->payloadDelay = 0;
    Pending item{packet, {}, ready, true, false};
    item.completed = true;
    pending.emplace(tag, item);
    responseQueue.push_back(tag);
    if (!responseBlocked && !responseEvent.scheduled()) schedule(responseEvent, ready);
    return true;
}

bool PbrHostAdapter::timingRequest(PacketPtr packet)
{
    if (packet->isCleanEviction()) {
        pendingDelete.reset(packet);
        return true;
    }
    if (fm.enabled() && packet->getAddr() - mailbox < 4096)
        return management(packet);
    validatePacket(packet);
    panic_if(!activated, "%s: CXL access before transport activation", name());
    const bool writeback = packet->isWrite();
    const bool biBlocked = !writeback && std::any_of(biContexts.begin(), biContexts.end(),
        [packet](const auto &entry) {
            return entry.second.request.hpa == (packet->getAddr() & ~Addr(63));
        });
    // Serialize normal coherent requests with older same-line traffic.
    // Writebacks must still be able to drain while BI blocks a request.
    const bool lineBusy = !writeback && isCoherent(packet->getAddr()) &&
        std::any_of(pending.begin(), pending.end(), [packet](const auto &e) {
            return e.second.request.coherent &&
                (e.second.request.hpa >> 6) == (packet->getAddr() >> 6);
        });
    if (lineBusy) ++lineRetries;
    if ((frozen && !writeback) || biBlocked || lineBusy ||
        pending.size() >= pendingLimit + (writeback ? pendingLimit : 0)) {
        retryRequest = true;
        retryWriteback = writeback;
        return false;
    }
    const auto id = allocateTag();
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
    while (pending.size() >= pendingLimit) pollFunctional();
    const auto id = allocateTag();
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
    if (txBusy || processingTx) return;
    Tick ready = MaxTick;
    for (const auto &q : txQueues)
        if (!q.empty()) ready = std::min(ready, pending.at(q.front()).ready);
    for (const auto &q : auxiliary)
        if (!q.empty()) ready = std::min(ready, q.front().ready);
    if (ready == MaxTick) return;
    ready = std::max(curTick(), ready);
    if (!txEvent.scheduled()) schedule(txEvent, ready);
    else if (ready < txEvent.when()) reschedule(txEvent, ready);
}

void PbrHostAdapter::queueAuxiliary(const pbr::Transaction &message, Tick ready)
{
    auxiliary[pbr::creditChannel(message)].push_back({message, ready});
    wakeTx();
}

void PbrHostAdapter::processTx()
{
    panic_if(processingTx, "%s: recursively entered TX scheduler", name());
    processingTx = true;
    if (txBusy) {
        if (!activeAuxiliary) pending.at(activeTag).sent = true;
        sendReserved(0, pbr::encode(activeMessage));
        ++sentFlits;
        trace("host_request_send", 0, pbr::encode(activeMessage));
        txBusy = false;
        if (pbr::isBIRsp(activeMessage)) {
            const uint32_t key = (uint32_t(activeMessage.biId) << 12) |
                activeMessage.biTag;
            snoopToBI.erase(biContexts.at(key).snoopRequest);
            biContexts.erase(key);
            ++biCompleted;
            releaseRx(0, unsigned(pbr::Channel::BISnp));
            maybeRetry();
        }
    }
    Tick future = MaxTick;
    for (unsigned n = 0; n < pbr::CreditChannels; ++n) {
        const unsigned c = (nextChannel + n) % pbr::CreditChannels;
        bool aux = !auxiliary[c].empty();
        if (!aux && (c >= txQueues.size() || txQueues[c].empty())) continue;
        const Tick ready = aux ? auxiliary[c].front().ready :
            pending.at(txQueues[c].front()).ready;
        if (ready > curTick()) { future = std::min(future, ready); continue; }
        if (!reserveTx(0, c)) continue;
        activeAuxiliary = aux;
        if (aux) {
            activeMessage = auxiliary[c].front().message;
            auxiliary[c].pop_front();
        } else {
            activeTag = txQueues[c].front();
            txQueues[c].pop_front();
            activeMessage = pending.at(activeTag).request;
        }
        nextChannel = (c + 1) % pbr::CreditChannels;
        txBusy = true;
        trace("host_tx_start", 0, pbr::encode(activeMessage));
        processingTx = false;
        panic_if(txEvent.scheduled(), "%s: duplicate TX wakeup", name());
        schedule(txEvent, curTick() + sendLatency);
        return;
    }
    processingTx = false;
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
             pbr::isRequest(response) || pbr::isBIRsp(response),
             "%s: invalid host response format", name());
    if (pbr::isBISnp(response)) { receiveBI(response); return; }
    if (response.opcode == pbr::Opcode::BIConflictAck) {
        bool found = false;
        for (auto &[key, bi] : biContexts) {
            if (!bi.conflictSent || bi.conflictingTag != response.tag || bi.ackReceived)
                continue;
            const auto it = pending.find(response.tag);
            bi.ackReceived = true;
            bi.early = it != pending.end() && !it->second.permissionReady;
            bi.early ? ++earlyConflicts : ++lateConflicts;
            trace(bi.early ? "host_bi_early" : "host_bi_late", 0, message);
            issueBISnoop(key);
            found = true;
        }
        panic_if(!found, "%s: unsolicited BIConflictAck", name());
        releaseRx(0, pbr::creditChannel(response));
        return;
    }
    auto it = pending.find(response.tag);
    panic_if(it == pending.end(), "%s: unknown/duplicate host response", name());
    auto &item = it->second;
    panic_if(!item.sent || item.completed || item.request.length != response.length,
             "%s: mismatched host response", name());
    trace("host_response_recv", link, message);
    if (response.status != pbr::Status::Success) item.status = response.status;
    if (response.opcode == pbr::Opcode::MemData) {
        panic_if(item.dataReady || !pbr::isRead(item.request),
                 "%s: duplicate/unexpected DRS", name());
        item.dataReady = true;
        if (item.packet && response.status == pbr::Status::Success)
            item.packet->setData(response.data.data());
    } else {
        panic_if(!pbr::isCompletion(response) || item.permissionReady,
                 "%s: duplicate/unexpected NDR", name());
        item.permissionReady = true;
        if (item.request.coherent && response.status == pbr::Status::Success) {
            const auto expected = item.request.needExclusive ? pbr::Opcode::CmpE :
                (pbr::isRead(item.request) && item.request.metaValue ?
                 pbr::Opcode::CmpS : pbr::Opcode::Cmp);
            panic_if(response.opcode != expected, "%s: wrong outer grant", name());
        }
    }
    releaseRx(link, pbr::creditChannel(response));
    tryComplete(response.tag);
    processBIs();
}

void PbrHostAdapter::tryComplete(uint64_t tag)
{
    auto it = pending.find(tag);
    if (it == pending.end() || it->second.completed) return;
    auto &item = it->second;
    const bool read = pbr::isRead(item.request);
    if (item.status == pbr::Status::Success &&
        ((read && !item.dataReady) ||
         ((!read || item.request.coherent) && !item.permissionReady))) return;
    if (item.status == pbr::Status::Success && item.request.coherent &&
        pbr::channel(item.request) == pbr::Channel::Req && item.request.metaValue) {
        const Addr line = item.request.hpa & ~Addr(63);
        if (item.request.needExclusive) {
            if (bounds.count(line) && bounds.at(line) == Bound::Shared) ++upgrades;
            bounds[line] = Bound::Exclusive;
            ++grantsX;
        } else {
            panic_if(!read || item.packet->needsWritable(), "%s: invalid S fill", name());
            item.packet->setHasSharers(); // propagate read-only through Classic fills
            bounds[line] = Bound::Shared;
            ++grantsS;
        }
    }
    item.completed = true;
    ++completed;
    if (item.status != pbr::Status::Success) ++errors;
    trace("host_complete", 0, pbr::encode(item.request));
    if (item.packet && item.needResponse) {
        item.packet->makeResponse();
        item.packet->cxl_cmd = read ? MemCmd::S2MDRS : MemCmd::S2MNDR;
        if (item.status != pbr::Status::Success) item.packet->setBadAddress();
    }
    if (item.functional) return;
    if (item.needResponse) {
        responseQueue.push_back(tag);
        if (!responseBlocked && !responseEvent.scheduled())
            schedule(responseEvent, curTick());
    } else {
        delete item.packet;
        pending.erase(it);
        maybeRetry();
    }
}

void PbrHostAdapter::receiveBI(const pbr::Transaction &request)
{
    panic_if(!isCoherent(request.hpa, 64),
             "%s: BI outside a configured coherent range", name());
    const uint32_t key = (uint32_t(request.biId) << 12) | request.biTag;
    panic_if(biContexts.count(key), "%s: duplicate BI identifier", name());
    BIContext bi;
    bi.request = request;
    for (const auto &[tag, item] : pending) {
        if (item.completed || !item.request.coherent ||
            pbr::channel(item.request) != pbr::Channel::Req ||
            (item.request.hpa & ~Addr(63)) != request.hpa) continue;
        panic_if(bi.conflictSent, "%s: multiple same-line requests conflict with BI", name());
        bi.conflictSent = true;
        bi.conflictingTag = tag;
    }
    biContexts.emplace(key, bi);
    ++biReceived;
    trace("host_bi_recv", 0, pbr::encode(request));
    if (bi.conflictSent) {
        auto conflict = pending.at(bi.conflictingTag).request;
        conflict.opcode = pbr::Opcode::BIConflict;
        conflict.needExclusive = false;
        conflict.metaValue = conflict.snoopType = 0;
        conflict.byteEnable = 0;
        conflict.data.fill(0);
        queueAuxiliary(conflict, curTick());
    } else issueBISnoop(key);
}

void PbrHostAdapter::issueBISnoop(uint32_t key)
{
    auto &bi = biContexts.at(key);
    if (bi.snoopIssued) return;
    bi.snoopIssued = true;
    Request::Flags flags = 0;
    if (bi.early) flags.set(Request::CXL_BI_EARLY);
    bi.snoopRequest = std::make_shared<Request>(bi.request.hpa, 64, flags,
                                               Request::funcRequestorId);
    bi.snoopProgress = std::make_shared<CxlSnoopProgress>();
    bi.snoopProgress->changed = [this] {
        if (!biEvent.scheduled()) schedule(biEvent, curTick() + 1);
    };
    bi.snoopRequest->setExtension(
        std::make_shared<CxlSnoopTracking>(bi.snoopProgress));
    snoopToBI.emplace(bi.snoopRequest, key);
    Packet probe(bi.snoopRequest, MemCmd::ReadExReq);
    probe.allocate();
    probe.setExpressSnoop();
    port.sendTimingSnoopReq(&probe);
    if (!probe.cacheResponding()) {
        // Retain request association until the BI retires. A deferred clean
        // snoop can outlive the stack packet and all shared tracking clones.
        bi.snoopDone = true;
        bi.ready = curTick() + std::max<Tick>(1, probe.headerDelay);
    }
    processBIs();
}

bool PbrHostAdapter::receiveSnoopResponse(PacketPtr packet)
{
    auto it = snoopToBI.find(packet->req);
    panic_if(it == snoopToBI.end() || !packet->hasData(),
             "%s: unrecognized/data-less BI snoop response", name());
    auto &bi = biContexts.at(it->second);
    bi.snoopDone = true;
    bi.ready = curTick() + packet->headerDelay + packet->payloadDelay;
    const auto tag = allocateTag();
    pbr::Transaction write;
    write.tag = tag;
    write.hpa = bi.request.hpa;
    write.opcode = pbr::Opcode::MemWr;
    write.byteEnable = ~uint64_t(0);
    write.coherent = true;
    write.metaValue = 0;
    std::copy_n(packet->getConstPtr<uint8_t>(), 64, write.data.begin());
    Pending item{nullptr, write, bi.ready, false, false};
    item.internalWriteback = true;
    pending.emplace(tag, item);
    txQueues[1].push_back(tag);
    ++accepted; ++writes; ++dirtyBIWritebacks;
    trace("host_bi_dirty_writeback", 0, pbr::encode(write));
    snoopToBI.erase(it);
    delete packet;
    wakeTx();
    processBIs();
    return true;
}

void PbrHostAdapter::processBIs()
{
    Tick next = MaxTick;
    std::vector<uint32_t> reprobe;
    for (auto &[key, bi] : biContexts) {
        if (!bi.snoopDone || bi.responseQueued ||
            (bi.snoopProgress && bi.snoopProgress->deferred)) continue;
        if (bi.ready > curTick()) { next = std::min(next, bi.ready); continue; }
        bool writebackPending = false;
        for (const auto &[tag, item] : pending)
            if (!item.completed && item.request.coherent &&
                pbr::channel(item.request) == pbr::Channel::RwD &&
                (item.request.hpa & ~Addr(63)) == bi.request.hpa)
                writebackPending = true;
        if (writebackPending) continue;
        if (bi.snoopProgress && bi.snoopProgress->needsReprobe) {
            snoopToBI.erase(bi.snoopRequest);
            bi.snoopIssued = bi.snoopDone = false;
            bi.snoopProgress->needsReprobe = false;
            ++reprobes;
            reprobe.push_back(key);
            trace("host_bi_reprobe", 0, pbr::encode(bi.request));
            continue;
        }
        auto response = bi.request;
        response.opcode = pbr::Opcode::BIRsp;
        response.hpa = 0;
        response.snoopType = response.metaValue = 0;
        response.needExclusive = false;
        revocations += bounds.erase(bi.request.hpa);
        bi.responseQueued = true;
        queueAuxiliary(response, curTick());
        trace("host_bi_complete", 0, pbr::encode(response));
    }
    for (const auto key : reprobe) issueBISnoop(key);
    if (next != MaxTick) {
        if (!biEvent.scheduled()) schedule(biEvent, next);
        else if (next < biEvent.when()) reschedule(biEvent, next);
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
    if (retryRequest && (!frozen || retryWriteback) &&
        (biContexts.empty() || retryWriteback) &&
        pending.size() < pendingLimit + (retryWriteback ? pendingLimit : 0)) {
        retryRequest = false;
        retryWriteback = false;
        port.sendRetryReq();
    }
}

bool PbrHostAdapter::modelIdle() const
{
    const bool auxEmpty = std::all_of(auxiliary.begin(), auxiliary.end(),
        [](const auto &q) { return q.empty(); });
    return !dcBusy && auxEmpty && biContexts.empty() && snoopToBI.empty() &&
        !biEvent.scheduled() && pending.empty() && txQueues[0].empty() && txQueues[1].empty() &&
        responseQueue.empty() && !txBusy && !processingTx && !txEvent.scheduled() &&
        !responseEvent.scheduled();
}

std::string PbrHostAdapter::result() const
{
    std::ostringstream out;
    out << "{\"host_id\":" << hostId << ",\"host_pid\":" << hostPid
        << ",\"dc_commands\":" << dcCommands
        << ",\"pending_limit\":" << pendingLimit
        << ",\"write_pending_limit\":" << 2ULL * pendingLimit
        << ",\"accepted\":" << accepted << ",\"completed\":" << completed
        << ",\"reads\":" << reads << ",\"writes\":" << writes
        << ",\"permission_policy\":\"" << (sharedFirst ? "shared-first" : "eager-x") << '"'
        << ",\"hpb_entries\":" << bounds.size() << ",\"grants_s\":" << grantsS
        << ",\"grants_x\":" << grantsX << ",\"s_to_x\":" << upgrades
        << ",\"revocations\":" << revocations << ",\"line_retries\":" << lineRetries
        << ",\"bi_reprobes\":" << reprobes
        << ",\"bi_received\":" << biReceived
        << ",\"bi_completed\":" << biCompleted
        << ",\"bi_dirty_writebacks\":" << dirtyBIWritebacks
        << ",\"early_conflicts\":" << earlyConflicts
        << ",\"late_conflicts\":" << lateConflicts
        << ",\"errors\":" << errors << ",\"pending\":" << pending.size()
        << ",\"inflight\":" << pending.size()
        << ",\"flits_sent\":" << sentFlits
        << ",\"flit_bytes\":" << pbr::Flit::WireBytes
        << ",\"idle\":" << (modelIdle() && transportIdle() ? "true" : "false")
        << ",\"transport\":" << transportJson() << '}';
    return out.str();
}

} // namespace gem5::simbricks::cxl
