#include "simbricks/THLink_models.hh"

#include <algorithm>
#include <cstring>
#include <limits>
#include <sstream>

#include "base/logging.hh"
#include "sim/system.hh"

namespace gem5::simbricks::THLink
{

namespace
{

bool
inside(Addr address, unsigned length, Addr base, Addr size)
{
    return length && address >= base && length <= size &&
        address - base <= size - length;
}

void
validateWindow(Addr base, Addr size, const std::string &name)
{
    fatal_if(!size || base > MaxAddr - (size - 1),
             "%s: invalid or overflowing address window", name);
}

} // anonymous namespace

HostAdapter::HostPort::HostPort(const std::string &name, HostAdapter &owner_)
    : ResponsePort(name), owner(owner_)
{}

AddrRangeList
HostAdapter::HostPort::getAddrRanges() const
{
    return {RangeSize(owner.baseAddress, owner.windowSize)};
}

bool
HostAdapter::HostPort::recvTimingReq(PacketPtr pkt)
{
    return owner.timingRequest(pkt);
}

void
HostAdapter::HostPort::recvRespRetry()
{
    panic_if(!owner.responseBlocked,
             "%s: unexpected timing-response retry", owner.name());
    owner.responseBlocked = false;
    if (!owner.responseEvent.scheduled())
        owner.schedule(owner.responseEvent, curTick());
}

Tick
HostAdapter::HostPort::recvAtomic(PacketPtr pkt)
{
    return owner.functionalRequest(pkt);
}

void
HostAdapter::HostPort::recvFunctional(PacketPtr pkt)
{
    owner.functionalRequest(pkt);
}

HostAdapter::HostAdapter(const THLinkHostAdapterParams &p)
    : Fabric(p, p.link_latency, p.sync_interval, p.queue_depth,
             p.ring_entries, p.sync, p.trace_path, p.stop_file,
             p.wall_timeout_ms),
      port(name() + ".port", *this), hostId(p.host_id),
      baseAddress(p.base_address), windowSize(p.size),
      sendLatency(p.send_latency), depth(p.queue_depth), synchronized(p.sync),
      txEvent([this] { processTx(); }, name() + ".tx"),
      responseEvent([this] { processResponses(); }, name() + ".response")
{
    validateWindow(baseAddress, windowSize, name());
    fatal_if(!depth, "%s: queue_depth must be positive", name());
    addLink(p.socket, p.shm_path, p.listen, Host, SwitchUp);
}

Port &
HostAdapter::getPort(const std::string &if_name, PortID idx)
{
    if (if_name == "port")
        return port;
    return Fabric::getPort(if_name, idx);
}

void
HostAdapter::init()
{
    fatal_if(!port.isConnected(), "%s: host port is unconnected", name());
    Fabric::init();
    port.sendRangeChange();
}

void
HostAdapter::validate(PacketPtr pkt) const
{
    panic_if(pkt->cacheResponding(),
             "%s: remote memory received cache-responding packet", name());
    panic_if(!pkt->isRequest() || (!pkt->isRead() && !pkt->isWrite()),
             "%s: unsupported host command %s", name(), pkt->cmdString());
    panic_if(pkt->getSize() > sizeof(Message::data) ||
             !inside(pkt->getAddr(), pkt->getSize(), baseAddress, windowSize),
             "%s: request %#llx+%u outside THLink window or larger than 64B",
             name(), pkt->getAddr(), pkt->getSize());
    panic_if(pkt->req->isMasked(),
             "%s: masked writes are not supported by the THLink wire protocol",
             name());
    // Cache misses reuse the CPU Request, including its historical atomic
    // flags. A cacheable ReadExReq merely fetches the exclusive line: the
    // original cache/MSHR performs the locked operation after this response.
    // Keep that Request intact, while rejecting actual memory-side atomics.
    const bool exclusiveFill = pkt->cmd == MemCmd::ReadExReq &&
        pkt->fromCache() && !pkt->req->isUncacheable() &&
        !(pkt->getSize() & (pkt->getSize() - 1)) &&
        !(pkt->getAddr() & (pkt->getSize() - 1));
    panic_if(pkt->isLLSC() || pkt->isLockedRMW() ||
             (pkt->isRead() && pkt->isWrite()) ||
             ((pkt->isAtomicOp() || pkt->req->isLockedRMW()) && !exclusiveFill),
             "%s: THLink atomics/LLSC/locked RMW are not implemented", name());
}

Message
HostAdapter::encode(PacketPtr pkt, uint64_t transaction) const
{
    Message message{};
    message.transaction = transaction;
    message.address = pkt->getAddr();
    message.host = hostId;
    message.length = pkt->getSize();
    message.context = pkt->req->hasContextId() ? pkt->req->contextId() : 0;
    setType(message, pkt->isRead() ? ReadReq : WriteReq);
    if (pkt->isWrite())
        std::memcpy(message.data, pkt->getConstPtr<uint8_t>(), message.length);
    return message;
}

bool
HostAdapter::timingRequest(PacketPtr pkt)
{
    // A clean cache eviction has no memory-side effect and no response.
    if (pkt->isCleanEviction()) {
        pendingDelete.reset(pkt);
        return true;
    }
    validate(pkt);
    if (frozen || pending.size() >= depth) {
        retryRequest = true;
        return false;
    }
    panic_if(!nextTransaction, "%s: transaction ID exhausted", name());
    const uint64_t id = nextTransaction++;
    const Tick ready = curTick() + pkt->headerDelay + pkt->payloadDelay;
    pkt->headerDelay = pkt->payloadDelay = 0;
    Pending item{pkt, encode(pkt, id), ready, pkt->needsResponse(), false};
    pending.emplace(id, item);
    txQueue.push_back(id);
    ++accepted;
    pkt->isRead() ? ++reads : ++writes;
    trace("host_accept", 0, item.message);
    wakeTx();
    return true;
}

Tick
HostAdapter::functionalRequest(PacketPtr pkt)
{
    panic_if(synchronized,
             "%s: atomic/functional accesses require sync=False; they are "
             "a functional transport path, not a timing result", name());
    if (pkt->isCleanEviction())
        return 1;
    validate(pkt);
    panic_if(frozen, "%s: functional request after freeze", name());
    while (pending.size() >= depth)
        pollFunctional();
    panic_if(!nextTransaction, "%s: transaction ID exhausted", name());
    const uint64_t id = nextTransaction++;
    Pending item{pkt, encode(pkt, id), curTick(), pkt->needsResponse(), true};
    pending.emplace(id, item);
    ++accepted;
    pkt->isRead() ? ++reads : ++writes;
    trace("host_accept", 0, item.message);
    while (!reserveTx(0))
        pollFunctional();
    pending.at(id).sent = true;
    // No future local Event is awaited while recvAtomic blocks the event loop.
    sendReserved(0, item.message);
    trace("host_request_send", 0, item.message);
    while (!pending.at(id).completed)
        pollFunctional();
    pending.erase(id);
    maybeRetry();
    return 1;
}

void
HostAdapter::wakeTx()
{
    if (!txEvent.scheduled() && !txBusy && !txQueue.empty())
        schedule(txEvent, std::max(curTick(), pending.at(txQueue.front()).ready));
}

void
HostAdapter::processTx()
{
    if (txBusy) {
        auto &item = pending.at(activeTransaction);
        item.sent = true;
        sendReserved(0, item.message);
        trace("host_request_send", 0, item.message);
        txBusy = false;
    }
    if (txQueue.empty())
        return;
    auto &item = pending.at(txQueue.front());
    if (item.ready > curTick()) {
        schedule(txEvent, item.ready);
        return;
    }
    if (!reserveTx(0))
        return; // The next Credit message wakes this output.
    activeTransaction = txQueue.front();
    txQueue.pop_front();
    txBusy = true;
    trace("host_tx_start", 0, item.message);
    schedule(txEvent, curTick() + sendLatency);
}

void
HostAdapter::onCredit(unsigned link)
{
    panic_if(link, "%s: invalid host credit link", name());
    wakeTx();
}

void
HostAdapter::onMessage(unsigned link, const Message &message)
{
    panic_if(link || message.host != hostId,
             "%s: response delivered to incorrect host/link", name());
    auto it = pending.find(message.transaction);
    panic_if(it == pending.end(), "%s: unknown/duplicate response txn=%llu",
             name(), message.transaction);
    auto &item = it->second;
    const auto expected = type(item.message) == ReadReq ? ReadResp : WriteResp;
    panic_if(!item.sent || item.completed || type(message) != expected ||
             message.address != item.message.address ||
             message.length != item.message.length || message.status,
             "%s: malformed response txn=%llu", name(), message.transaction);
    trace("host_response_recv", link, message);
    if (type(message) == ReadResp)
        item.packet->setData(message.data);
    if (item.needResponse) {
        item.packet->makeResponse();
        if (item.packet->THLink_cmd == MemCmd::M2SReq)
            item.packet->THLink_cmd = MemCmd::S2MDRS;
        else if (item.packet->THLink_cmd == MemCmd::M2SRwD)
            item.packet->THLink_cmd = MemCmd::S2MNDR;
    }
    item.completed = true;
    ++completed;
    trace("host_complete", link, message);
    releaseRx(link);
    if (item.functional)
        return;
    if (item.needResponse) {
        responseQueue.push_back(message.transaction);
        if (!responseBlocked && !responseEvent.scheduled())
            schedule(responseEvent, curTick());
    } else {
        // Writebacks have a wire completion for credit/resource retirement,
        // but must not gain a response that the gem5 requester never expected.
        delete item.packet;
        pending.erase(it);
        maybeRetry();
    }
}

void
HostAdapter::processResponses()
{
    while (!responseQueue.empty() && !responseBlocked) {
        const uint64_t id = responseQueue.front();
        PacketPtr pkt = pending.at(id).packet;
        if (!port.sendTimingResp(pkt)) {
            responseBlocked = true;
            return;
        }
        responseQueue.pop_front();
        pending.erase(id);
        maybeRetry();
    }
}

void
HostAdapter::maybeRetry()
{
    if (retryRequest && !frozen && pending.size() < depth) {
        retryRequest = false;
        port.sendRetryReq();
    }
}

void
HostAdapter::freeze()
{
    frozen = true;
}

bool
HostAdapter::modelIdle() const
{
    return pending.empty() && txQueue.empty() && responseQueue.empty() &&
        !txBusy && !txEvent.scheduled() && !responseEvent.scheduled();
}

std::string
HostAdapter::result() const
{
    std::ostringstream out;
    out << "{\"host_id\":" << hostId << ",\"accepted\":" << accepted
        << ",\"completed\":" << completed << ",\"reads\":" << reads
        << ",\"writes\":" << writes << ",\"inflight\":" << pending.size()
        << ",\"tx_queue\":" << txQueue.size()
        << ",\"response_queue\":" << responseQueue.size()
        << ",\"frozen\":" << (frozen ? "true" : "false")
        << ",\"idle\":" << (modelIdle() && transportIdle() ? "true" : "false")
        << ",\"transport\":" << transportJson() << "}";
    return out.str();
}

Switch::Output::Output(Switch &owner, unsigned index, unsigned inputs_)
    : inputs(inputs_),
      event([&owner, index] { owner.processOutput(index); },
            owner.name() + ".output" + std::to_string(index))
{}

Switch::Switch(const THLinkSwitchParams &p)
    : Fabric(p, p.link_latency, p.sync_interval, p.queue_depth,
             p.ring_entries, p.sync, p.trace_path, p.stop_file,
             p.wall_timeout_ms),
      hostCount(p.host_count), downstream(p.host_count),
      maxTransactions(static_cast<size_t>(p.host_count) * p.queue_depth),
      windowBase(p.window_base), windowSize(p.window_size),
      routeLatency(p.route_latency), sendLatency(p.send_latency)
{
    validateWindow(windowBase, windowSize, name());
    fatal_if(!hostCount || p.upstream_sockets.size() != hostCount ||
             !p.queue_depth || !maxTransactions,
             "%s: host_count/upstream_sockets/queue_depth mismatch", name());
    for (unsigned i = 0; i < hostCount; ++i)
        addLink(p.upstream_sockets[i], p.upstream_sockets[i] + ".shm", true,
                SwitchUp, Host);
    addLink(p.downstream_socket, "", false, SwitchDown, Device);
    for (unsigned i = 0; i <= hostCount; ++i)
        outputs.emplace_back(std::make_unique<Output>(*this, i, hostCount + 1));
}

void
Switch::queue(unsigned output, unsigned input, const Message &message)
{
    outputs.at(output)->inputs.at(input).push_back(
        {message, input, curTick() + routeLatency});
    wakeOutput(output);
}

void
Switch::wakeOutput(unsigned output)
{
    auto &port = *outputs.at(output);
    if (port.event.scheduled() || port.busy)
        return;
    Tick earliest = MaxTick;
    for (const auto &input : port.inputs)
        if (!input.empty())
            earliest = std::min(earliest, input.front().ready);
    if (earliest != MaxTick)
        schedule(port.event, std::max(curTick(), earliest));
}

void
Switch::onMessage(unsigned link, const Message &message)
{
    if (link < hostCount) {
        panic_if(message.host != link ||
                 (type(message) != ReadReq && type(message) != WriteReq) ||
                 message.length > sizeof(Message::data) ||
                 !inside(message.address, message.length, windowBase, windowSize),
                 "%s: invalid request on upstream port %u", name(), link);
        const auto key = std::make_pair(message.host, message.transaction);
        panic_if(!message.transaction || sourceTransactions.count(key) ||
                 transactions.size() >= maxTransactions || !nextTransaction,
                 "%s: duplicate transaction or transaction table overflow", name());
        const uint64_t id = nextTransaction++;
        transactions.emplace(id, Transaction{link, message.transaction,
            message.host, message.address, message.length, type(message)});
        sourceTransactions.emplace(key, id);
        Message forwarded = message;
        forwarded.transaction = id;
        ++requests;
        type(message) == ReadReq ? ++reads : ++writes;
        trace("switch_request_recv", link, forwarded);
        queue(downstream, link, forwarded);
    } else {
        panic_if(link != downstream,
                 "%s: response on an unknown link", name());
        auto it = transactions.find(message.transaction);
        panic_if(it == transactions.end(),
                 "%s: unknown downstream transaction %llu", name(),
                 message.transaction);
        auto &txn = it->second;
        const auto expected = txn.opcode == ReadReq ? ReadResp : WriteResp;
        panic_if(!txn.sent || txn.responseQueued || type(message) != expected ||
                 message.host != txn.host || message.address != txn.address ||
                 message.length != txn.length || message.status,
                 "%s: malformed or duplicate downstream response", name());
        txn.responseQueued = true;
        Message forwarded = message;
        // Keep the global ID in queued messages; restore the host ID only at
        // publication, where it is no longer needed to find the table entry.
        trace("switch_response_recv", link, forwarded);
        queue(txn.ingress, link, forwarded);
        ++responses;
    }
}

void
Switch::processOutput(unsigned output)
{
    auto &port = *outputs.at(output);
    if (port.busy) {
        auto &candidate = port.active;
        const uint64_t global = candidate.message.transaction;
        auto it = transactions.find(global);
        panic_if(it == transactions.end(), "%s: lost switch transaction", name());
        Message message = candidate.message;
        if (output == downstream) {
            it->second.sent = true;
            sendReserved(output, message);
            trace("switch_request_send", output, message, candidate.ingress);
        } else {
            const auto key = std::make_pair(it->second.host, it->second.original);
            message.transaction = it->second.original;
            sendReserved(output, message);
            trace("switch_response_send", output, message, global);
            sourceTransactions.erase(key);
            transactions.erase(it);
        }
        releaseRx(candidate.ingress);
        port.busy = false;
    }
    Tick earliest = MaxTick;
    unsigned winner = hostCount + 1;
    for (unsigned offset = 0; offset <= hostCount; ++offset) {
        const unsigned input = (port.nextInput + offset) % (hostCount + 1);
        const auto &queue = port.inputs[input];
        if (queue.empty())
            continue;
        earliest = std::min(earliest, queue.front().ready);
        if (winner > hostCount && queue.front().ready <= curTick())
            winner = input;
    }
    if (winner > hostCount) {
        if (earliest != MaxTick)
            schedule(port.event, std::max(curTick(), earliest));
        return;
    }
    if (!reserveTx(output))
        return;
    port.active = port.inputs[winner].front();
    port.inputs[winner].pop_front();
    port.nextInput = (winner + 1) % (hostCount + 1);
    port.busy = true;
    ++arbitrations;
    trace("switch_tx_start", output, port.active.message, winner);
    schedule(port.event, curTick() + sendLatency);
}

void
Switch::onCredit(unsigned link)
{
    wakeOutput(link);
}

bool
Switch::modelIdle() const
{
    if (!transactions.empty())
        return false;
    for (const auto &port : outputs) {
        if (port->busy || port->event.scheduled())
            return false;
        for (const auto &input : port->inputs)
            if (!input.empty())
                return false;
    }
    return true;
}

std::string
Switch::result() const
{
    size_t queued = 0;
    for (const auto &port : outputs)
        for (const auto &input : port->inputs)
            queued += input.size();
    std::ostringstream out;
    out << "{\"host_count\":" << hostCount << ",\"requests\":" << requests
        << ",\"responses\":" << responses << ",\"reads\":" << reads
        << ",\"writes\":" << writes << ",\"outstanding\":" << transactions.size()
        << ",\"queued\":" << queued << ",\"arbitrations\":" << arbitrations
        << ",\"idle\":" << (modelIdle() && transportIdle() ? "true" : "false")
        << ",\"transport\":" << transportJson() << "}";
    return out.str();
}

MemoryDevice::BackendPort::BackendPort(const std::string &name,
                                      MemoryDevice &owner_)
    : RequestPort(name), owner(owner_)
{}

bool
MemoryDevice::BackendPort::recvTimingResp(PacketPtr pkt)
{
    return owner.backendResponse(pkt);
}

void
MemoryDevice::BackendPort::recvReqRetry()
{
    owner.backendRetry();
}

MemoryDevice::MemoryDevice(const THLinkMemoryDeviceParams &p)
    : Fabric(p, p.link_latency, p.sync_interval, p.queue_depth,
             p.ring_entries, p.sync, p.trace_path, p.stop_file,
             p.wall_timeout_ms),
      memSide(name() + ".mem_side", *this), backendBase(p.backend_base),
      windowBase(p.window_base), partitionSize(p.size_per_host),
      hostCount(p.host_count), depth(p.queue_depth),
      requestLatency(p.request_latency), responseLatency(p.response_latency),
      requireTHLinkResponse(p.require_THLink_response),
      sendLatency(p.send_latency), requestorId(p.system->getRequestorId(this)),
      partitionReads(hostCount, 0), partitionWrites(hostCount, 0),
      issueEvent([this] { issueRequests(); }, name() + ".backend_issue"),
      txEvent([this] { processTx(); }, name() + ".tx")
{
    validateWindow(windowBase, partitionSize, name());
    fatal_if(!hostCount || !depth ||
             partitionSize > MaxAddr / hostCount,
             "%s: invalid device partition dimensions", name());
    validateWindow(backendBase, partitionSize * hostCount, name());
    addLink(p.socket, p.shm_path, p.listen, Device, SwitchDown);
}

Port &
MemoryDevice::getPort(const std::string &if_name, PortID idx)
{
    if (if_name == "mem_side")
        return memSide;
    return Fabric::getPort(if_name, idx);
}

void
MemoryDevice::init()
{
    fatal_if(!memSide.isConnected(), "%s: memory backend is unconnected", name());
    Fabric::init();
}

void
MemoryDevice::onMessage(unsigned link, const Message &message)
{
    panic_if(link || (type(message) != ReadReq && type(message) != WriteReq) ||
             !message.transaction || message.host >= hostCount ||
             message.length > sizeof(Message::data) ||
             !inside(message.address, message.length, windowBase, partitionSize) ||
             operations.count(message.transaction) || operations.size() >= depth,
             "%s: malformed/duplicate request or full device", name());
    const Addr address = backendBase + message.host * partitionSize +
                         (message.address - windowBase);
    Operation op;
    op.request = message;
    op.backendAddress = address;
    op.ready = curTick() + requestLatency;
    auto request = std::make_shared<Request>(address, message.length, 0,
                                             requestorId);
    op.packet = new Packet(request, type(message) == ReadReq ?
                           MemCmd::ReadReq : MemCmd::WriteReq);
    op.packet->THLink_cmd = type(message) == ReadReq ? MemCmd::M2SReq : MemCmd::M2SRwD;
    op.packet->allocate();
    if (type(message) == WriteReq)
        op.packet->setData(message.data);
    op.packet->pushSenderState(new BackendState(message.transaction));
    operations.emplace(message.transaction, op);
    requestQueue.push_back(message.transaction);
    ++accepted;
    if (type(message) == ReadReq)
        ++partitionReads[message.host];
    else
        ++partitionWrites[message.host];
    trace("device_request_recv", link, message, address);
    if (!backendBlocked && !issueEvent.scheduled())
        schedule(issueEvent, operations.at(requestQueue.front()).ready);
}

void
MemoryDevice::issueRequests()
{
    while (!backendBlocked && !requestQueue.empty()) {
        auto &op = operations.at(requestQueue.front());
        if (op.ready > curTick()) {
            schedule(issueEvent, op.ready);
            return;
        }
        if (!memSide.sendTimingReq(op.packet)) {
            ++backendRequestRejects;
            backendBlocked = true;
            return;
        }
        op.issued = true;
        requestQueue.pop_front();
        ++backendRequests;
        trace("device_backend_send", 0, op.request, op.backendAddress);
    }
}

void
MemoryDevice::backendRetry()
{
    panic_if(!backendBlocked || requestQueue.empty(),
             "%s: unexpected backend request retry", name());
    ++backendRetryCallbacks;
    backendBlocked = false;
    if (!issueEvent.scheduled())
        schedule(issueEvent, std::max(curTick(),
                 operations.at(requestQueue.front()).ready));
}

bool
MemoryDevice::backendResponse(PacketPtr pkt)
{
    auto *state = dynamic_cast<BackendState *>(pkt->senderState);
    panic_if(!state, "%s: response has no device sender state", name());
    auto it = operations.find(state->transaction);
    panic_if(it == operations.end(), "%s: unknown backend response", name());
    auto &op = it->second;
    panic_if(!op.issued || op.returned || pkt != op.packet ||
             !pkt->isResponse() || pkt->isError() ||
             pkt->getAddr() != op.backendAddress ||
             pkt->getSize() != op.request.length,
             "%s: malformed/duplicate backend response", name());
    const MemCmd expectedTHLinkResponse = type(op.request) == ReadReq ?
        MemCmd::S2MDRS : MemCmd::S2MNDR;
    panic_if(requireTHLinkResponse && pkt->THLink_cmd != expectedTHLinkResponse,
             "%s: backend returned THLink marker %s for %s; expected %s",
             name(), pkt->THLink_cmd.toString(), pkt->cmdString(),
             expectedTHLinkResponse.toString());
    // SimpleMemory and other ordinary gem5 backends do not convert the
    // separate THLink marker. Strict native mode must observe that conversion
    // from the actual Type-3 controller rather than synthesizing it here.
    if (!requireTHLinkResponse)
        pkt->THLink_cmd = expectedTHLinkResponse;
    pkt->popSenderState();
    delete state;
    op.returned = true;
    op.response = op.request;
    op.response.status = 0;
    if (type(op.request) == ReadReq) {
        setType(op.response, ReadResp);
        std::memcpy(op.response.data, pkt->getConstPtr<uint8_t>(),
                    op.response.length);
    } else {
        setType(op.response, WriteResp);
        std::memset(op.response.data, 0, sizeof(op.response.data));
    }
    delete pkt;
    op.packet = nullptr;
    op.ready = curTick() + responseLatency;
    responseQueue.push_back(it->first);
    ++backendResponses;
    trace("device_backend_response", 0, op.response, op.backendAddress);
    wakeTx();
    return true;
}

void
MemoryDevice::wakeTx()
{
    if (!txBusy && !txEvent.scheduled() && !responseQueue.empty())
        schedule(txEvent, std::max(curTick(),
                 operations.at(responseQueue.front()).ready));
}

void
MemoryDevice::processTx()
{
    if (txBusy) {
        auto it = operations.find(activeTransaction);
        panic_if(it == operations.end(), "%s: lost response operation", name());
        sendReserved(0, it->second.response);
        trace("device_response_send", 0, it->second.response,
              it->second.backendAddress);
        // End-to-end input occupancy includes backend and response delays.
        releaseRx(0);
        operations.erase(it);
        ++completed;
        txBusy = false;
    }
    if (responseQueue.empty())
        return;
    auto &op = operations.at(responseQueue.front());
    if (op.ready > curTick()) {
        schedule(txEvent, op.ready);
        return;
    }
    if (!reserveTx(0))
        return;
    activeTransaction = responseQueue.front();
    responseQueue.pop_front();
    txBusy = true;
    trace("device_tx_start", 0, op.response, op.backendAddress);
    schedule(txEvent, curTick() + sendLatency);
}

void
MemoryDevice::onCredit(unsigned link)
{
    panic_if(link, "%s: invalid device credit link", name());
    wakeTx();
}

bool
MemoryDevice::modelIdle() const
{
    return operations.empty() && requestQueue.empty() && responseQueue.empty() &&
        !backendBlocked && !txBusy && !issueEvent.scheduled() && !txEvent.scheduled();
}

std::string
MemoryDevice::result() const
{
    std::ostringstream out;
    out << "{\"host_count\":" << hostCount << ",\"accepted\":" << accepted
        << ",\"completed\":" << completed << ",\"inflight\":" << operations.size()
        << ",\"request_queue\":" << requestQueue.size()
        << ",\"response_queue\":" << responseQueue.size()
        << ",\"backend_requests\":" << backendRequests
        << ",\"backend_responses\":" << backendResponses
        << ",\"backend_request_rejects\":" << backendRequestRejects
        << ",\"backend_retry_callbacks\":" << backendRetryCallbacks
        << ",\"require_THLink_response\":" <<
           (requireTHLinkResponse ? "true" : "false")
        << ",\"partition_reads\":[";
    for (unsigned i = 0; i < hostCount; ++i)
        out << (i ? "," : "") << partitionReads[i];
    out << "],\"partition_writes\":[";
    for (unsigned i = 0; i < hostCount; ++i)
        out << (i ? "," : "") << partitionWrites[i];
    out << "],\"idle\":" << (modelIdle() && transportIdle() ? "true" : "false")
        << ",\"transport\":" << transportJson() << "}";
    return out.str();
}

} // namespace gem5::simbricks::THLink
