/* SPDX-License-Identifier: BSD-3-Clause */
#include "simbricks/cxl_pbr_device.hh"

#include <algorithm>
#include <cstring>
#include <limits>
#include <sstream>
#include <stdexcept>

#include "base/logging.hh"
#include "sim/system.hh"
#include "simbricks/cxl_pbr_wire.hh"

namespace gem5::simbricks::cxl
{
namespace
{

constexpr Addr DecoderGranularity = Addr(1) << 28;

bool
contains(Addr address, uint64_t length, Addr base, Addr size)
{
    return length && address >= base && length <= size &&
        address - base <= size - length;
}

std::string
trim(const std::string &text)
{
    const auto first = text.find_first_not_of(" \t\r\n");
    if (first == std::string::npos)
        return {};
    return text.substr(first, text.find_last_not_of(" \t\r\n") - first + 1);
}

std::vector<uint64_t>
parseRow(const std::string &row)
{
    std::vector<uint64_t> fields;
    std::istringstream input(row);
    std::string field;
    while (std::getline(input, field, ',')) {
        field = trim(field);
        if (field.empty() || field.front() == '-' || field.front() == '+')
            throw std::invalid_argument("empty or signed LD decoder field");
        size_t consumed = 0;
        const auto value = std::stoull(field, &consumed, 0);
        if (consumed != field.size())
            throw std::invalid_argument("invalid LD decoder integer");
        fields.push_back(value);
    }
    if (fields.size() != 5 || (!row.empty() && row.back() == ','))
        throw std::invalid_argument(
            "LD decoder needs ld_id,hpa_base,size,dpa_skip,backing_base");
    return fields;
}

} // anonymous namespace

PooledMemoryDevice::BackendPort::BackendPort(
    const std::string &name, PooledMemoryDevice &owner_)
    : RequestPort(name), owner(owner_)
{}

bool
PooledMemoryDevice::BackendPort::recvTimingResp(PacketPtr packet)
{
    return owner.backendResponse(packet);
}

void
PooledMemoryDevice::BackendPort::recvReqRetry()
{
    owner.backendRetry();
}

PooledMemoryDevice::PooledMemoryDevice(
    const CXLPooledMemoryDeviceParams &p)
    : Fabric(p, p.link_latency, p.sync_interval, p.queue_depth,
             p.ring_entries, p.sync, p.trace_path, p.stop_file,
             p.wall_timeout_ms, 2),
      memSide(name() + ".mem_side", *this), backendBase(p.backend_base),
      capacity(p.capacity), depth(p.queue_depth),
      requestLatency(p.request_latency), responseLatency(p.response_latency),
      sendLatency(p.send_latency), requireCxlResponse(p.require_cxl_response),
      requestorId(p.system->getRequestorId(this)),
      issueEvent([this] { issueRequests(); }, name() + ".backend_issue"),
      txEvent([this] { processTx(); }, name() + ".tx")
{
    fatal_if(!capacity || backendBase > MaxAddr - capacity,
             "%s: invalid or overflowing backend capacity", name());
    fatal_if(!depth || !sendLatency,
             "%s: require a positive queue depth and Flit serialization time",
             name());
    configure(p.ld_decoders);
    addLink(p.socket, p.shm_path, p.listen, Device, SwitchDown);
}

void
PooledMemoryDevice::configure(const std::vector<std::string> &rows)
{
    fatal_if(rows.empty(), "%s: no static LD decoders", name());
    for (const auto &row : rows) {
        std::vector<uint64_t> fields;
        try {
            fields = parseRow(row);
        } catch (const std::exception &error) {
            fatal("%s: invalid LD decoder '%s': %s", name(), row, error.what());
        }
        const auto ldId = fields[0];
        const Addr base = fields[1], size = fields[2];
        const Addr skip = fields[3], backing = fields[4];
        fatal_if(ldId >= 16, "%s: LD-ID must be in [0,15]", name());
        fatal_if(!pbr::validWindow(base, size) ||
                 ((base | size | skip | backing) &
                  (DecoderGranularity - 1)),
                 "%s: LD %u decoder must use non-overflowing 256MiB-aligned "
                 "base, size, skip, and backing allocation", name(),
                 static_cast<unsigned>(ldId));
        auto [it, inserted] = logicalDevices.try_emplace(ldId);
        auto &ld = it->second;
        if (inserted)
            ld.backingBase = backing;
        fatal_if(ld.backingBase != backing,
                 "%s: LD %u has inconsistent backing bases", name(),
                 static_cast<unsigned>(ldId));
        ld.decoders.push_back({base, size, skip, 0});
    }

    for (auto &[ldId, ld] : logicalDevices) {
        fatal_if(ld.decoders.size() > 10,
                 "%s: LD %u exceeds the Type-3 limit of ten HDM decoders",
                 name(), static_cast<unsigned>(ldId));
        std::sort(ld.decoders.begin(), ld.decoders.end(),
                  [](const auto &left, const auto &right) {
                      return left.hpaBase < right.hpaBase;
                  });
        Addr previousBase = 0, previousSize = 0, dpaEnd = 0;
        bool first = true;
        for (auto &decoder : ld.decoders) {
            fatal_if(!first &&
                     (decoder.hpaBase < previousBase ||
                      decoder.hpaBase - previousBase < previousSize),
                     "%s: overlapping HPA decoders in LD %u", name(),
                     static_cast<unsigned>(ldId));
            fatal_if(decoder.dpaSkip > capacity ||
                     dpaEnd > capacity - decoder.dpaSkip,
                     "%s: LD %u DPA skip exceeds device capacity", name(),
                     static_cast<unsigned>(ldId));
            decoder.dpaBase = dpaEnd + decoder.dpaSkip;
            fatal_if(decoder.size > capacity - decoder.dpaBase,
                     "%s: LD %u DPA decoder exceeds device capacity", name(),
                     static_cast<unsigned>(ldId));
            dpaEnd = decoder.dpaBase + decoder.size;
            previousBase = decoder.hpaBase;
            previousSize = decoder.size;
            first = false;
        }
        ld.dpaLimit = dpaEnd;
        fatal_if(ld.backingBase > capacity ||
                 ld.dpaLimit > capacity - ld.backingBase,
                 "%s: LD %u backing allocation exceeds device capacity",
                 name(), static_cast<unsigned>(ldId));
    }

    // Reserving the complete LD span, including skipped holes, is a deliberate
    // private-pooling policy.  Shared backing requires a later coherence model.
    for (auto left = logicalDevices.begin(); left != logicalDevices.end(); ++left) {
        auto right = left;
        for (++right; right != logicalDevices.end(); ++right) {
            const auto &a = left->second;
            const auto &b = right->second;
            fatal_if(a.backingBase < b.backingBase + b.dpaLimit &&
                     b.backingBase < a.backingBase + a.dpaLimit,
                     "%s: private LD %u and LD %u backing allocations overlap",
                     name(), static_cast<unsigned>(left->first),
                     static_cast<unsigned>(right->first));
        }
    }
}

Port &
PooledMemoryDevice::getPort(const std::string &portName, PortID index)
{
    if (portName == "mem_side")
        return memSide;
    return Fabric::getPort(portName, index);
}

void
PooledMemoryDevice::init()
{
    fatal_if(!memSide.isConnected(), "%s: native backend is unconnected", name());
    Fabric::init();
}

const PooledMemoryDevice::Decoder *
PooledMemoryDevice::decodeAddress(
    const LogicalDevice &ld, const pbr::Transaction &request) const
{
    for (const auto &decoder : ld.decoders) {
        if (contains(request.hpa, request.length, decoder.hpaBase, decoder.size))
            return &decoder;
    }
    return nullptr;
}

void
PooledMemoryDevice::prepareResponse(Operation &op, pbr::Status status)
{
    op.response = pbr::responseFor(op.request, status);
    // Responses do not gain an HPA, origin PID, or media offset merely because
    // the simulator retained those values in its private operation state.
}

void
PooledMemoryDevice::queueResponse(uint64_t operation)
{
    auto &op = operations.at(operation);
    const unsigned queue = pbr::isRead(op.request) ? 0 : 1;
    responseQueues[queue].push_back(operation);
    wakeTx();
}

void
PooledMemoryDevice::onMessage(unsigned link, const Message &message)
{
    pbr::Transaction request{};
    try {
        request = pbr::decode(message);
        pbr::validate(request);
    } catch (const std::exception &error) {
        panic("%s: malformed CXL request: %s", name(), error.what());
    }
    panic_if(link || !pbr::isRequest(request) ||
             request.format != pbr::Format::MLD || request.spid || request.dpid,
             "%s: endpoint requires a PID-free MLD request", name());
    const SourceKey key{request.ldid, request.tag};
    panic_if(sourceOperations.count(key),
             "%s: duplicate outstanding LD-ID/tag (%u,%llu)", name(),
             static_cast<unsigned>(request.ldid),
             static_cast<unsigned long long>(request.tag));
    panic_if(operations.size() >= 2ULL * depth,
             "%s: request-channel receive reservations exceeded", name());
    panic_if(!nextOperation, "%s: local backend operation IDs exhausted", name());
    const uint64_t id = nextOperation++;
    Operation operation;
    operation.request = request;
    operation.requestChannel = pbr::creditChannel(request);
    operation.ready = curTick() + requestLatency;
    const auto [it, inserted] = operations.emplace(id, std::move(operation));
    panic_if(!inserted, "%s: reused local operation ID", name());
    sourceOperations.emplace(key, id);
    ++accepted;
    maxInflight = std::max(maxInflight, static_cast<uint64_t>(operations.size()));
    auto &op = it->second;

    auto ldIt = logicalDevices.find(request.ldid);
    if (ldIt == logicalDevices.end()) {
        ++accessErrors;
        prepareResponse(op, pbr::Status::AccessDenied);
        op.returned = true;
        op.ready += responseLatency;
        trace("device_access_error", 0, message);
        queueResponse(id);
        return;
    }
    auto &ld = ldIt->second;
    if (pbr::isRead(request))
        ++ld.reads;
    else
        ++ld.writes;
    const auto *decoder = decodeAddress(ld, request);
    if (!decoder) {
        ++decodeErrors;
        ++ld.decodeErrors;
        prepareResponse(op, pbr::Status::DecodeError);
        op.returned = true;
        op.ready += responseLatency;
        trace("device_decode_error", 0, message);
        queueResponse(id);
        return;
    }

    op.dpa = decoder->dpaBase + (request.hpa - decoder->hpaBase);
    op.backendAddress = backendBase + ld.backingBase + op.dpa;
    auto backendRequest = std::make_shared<Request>(
        op.backendAddress, request.length, 0, requestorId);
    op.packet = new Packet(backendRequest, pbr::isRead(request) ?
                          MemCmd::ReadReq : MemCmd::WriteReq);
    op.packet->cxl_cmd = pbr::isRead(request) ?
        MemCmd::M2SReq : MemCmd::M2SRwD;
    op.packet->allocate();
    if (!pbr::isRead(request)) {
        // The protocol validator permits only a contiguous partial write.
        // Its cacheline-relative byte enables describe exactly this packet's
        // HPA/length, so the local backend can issue one ordinary byte-range
        // WriteReq without a read/modify/write operation or a masked packet.
        op.packet->setData(request.data.data());
    }
    op.packet->pushSenderState(new BackendState(id));
    requestQueue.push_back(id);
    trace("device_request_recv", link, message, op.dpa);
    trace("device_hpa_to_dpa", link, message, op.dpa);
    if (!backendBlocked && !issueEvent.scheduled())
        schedule(issueEvent, std::max(curTick(),
                 operations.at(requestQueue.front()).ready));
}

void
PooledMemoryDevice::issueRequests()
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
        trace("device_backend_send", 0, pbr::encode(op.request),
              op.backendAddress);
    }
}

void
PooledMemoryDevice::backendRetry()
{
    panic_if(!backendBlocked || requestQueue.empty(),
             "%s: unexpected native backend retry", name());
    backendBlocked = false;
    ++backendRetryCallbacks;
    if (!issueEvent.scheduled())
        schedule(issueEvent, std::max(curTick(),
                 operations.at(requestQueue.front()).ready));
}

bool
PooledMemoryDevice::backendResponse(PacketPtr packet)
{
    auto *state = dynamic_cast<BackendState *>(packet->senderState);
    panic_if(!state, "%s: native response has no operation state", name());
    const auto it = operations.find(state->operation);
    panic_if(it == operations.end(), "%s: unknown native backend response", name());
    auto &op = it->second;
    panic_if(!op.issued || op.returned || op.packet != packet ||
             !packet->isResponse() || packet->isError() ||
             packet->getAddr() != op.backendAddress ||
             packet->getSize() != op.request.length,
             "%s: malformed or duplicate native backend response", name());
    const MemCmd expected = pbr::isRead(op.request) ?
        MemCmd::S2MDRS : MemCmd::S2MNDR;
    panic_if(requireCxlResponse && packet->cxl_cmd != expected,
             "%s: backend returned CXL marker %s, expected %s", name(),
             packet->cxl_cmd.toString(), expected.toString());
    packet->popSenderState();
    delete state;
    prepareResponse(op, pbr::Status::Success);
    if (pbr::isRead(op.request))
        std::memcpy(op.response.data.data(), packet->getConstPtr<uint8_t>(),
                    op.request.length);
    delete packet;
    op.packet = nullptr;
    op.returned = true;
    op.ready = curTick() + responseLatency;
    ++backendResponses;
    trace("device_backend_response", 0, pbr::encode(op.response),
          op.backendAddress);
    queueResponse(it->first);
    return true;
}

void
PooledMemoryDevice::wakeTx()
{
    if (txBusy)
        return;
    Tick earliest = MaxTick;
    for (const auto &queue : responseQueues) {
        if (!queue.empty())
            earliest = std::min(earliest, operations.at(queue.front()).ready);
    }
    if (earliest != MaxTick) {
        const Tick ready = std::max(curTick(), earliest);
        if (!txEvent.scheduled())
            schedule(txEvent, ready);
        else if (ready < txEvent.when())
            reschedule(txEvent, ready);
    }
}

void
PooledMemoryDevice::processTx()
{
    if (txBusy) {
        const auto it = operations.find(activeOperation);
        panic_if(it == operations.end() || !it->second.returned,
                 "%s: missing or incomplete response operation", name());
        const auto &op = it->second;
        sendReserved(0, pbr::encode(op.response));
        trace("device_response_send", 0, pbr::encode(op.response),
              op.backendAddress);
        releaseRx(0, op.requestChannel);
        const auto erased = sourceOperations.erase(
            {op.request.ldid, op.request.tag});
        panic_if(erased != 1, "%s: lost LD/tag operation association", name());
        auto ld = logicalDevices.find(op.request.ldid);
        if (ld != logicalDevices.end())
            ++ld->second.completed;
        operations.erase(it);
        ++completed;
        txBusy = false;
    }

    Tick earliest = MaxTick;
    for (unsigned offset = 0; offset < responseQueues.size(); ++offset) {
        const unsigned index = (nextResponse + offset) % responseQueues.size();
        auto &queue = responseQueues[index];
        if (queue.empty())
            continue;
        const auto &op = operations.at(queue.front());
        if (op.ready > curTick()) {
            earliest = std::min(earliest, op.ready);
            continue;
        }
        if (!reserveTx(0, pbr::creditChannel(op.response)))
            continue;
        activeOperation = queue.front();
        queue.pop_front();
        nextResponse = (index + 1) % responseQueues.size();
        txBusy = true;
        trace("device_tx_start", 0, pbr::encode(op.response),
              op.backendAddress);
        schedule(txEvent, curTick() + sendLatency);
        return;
    }
    if (earliest != MaxTick)
        schedule(txEvent, earliest);
    // Otherwise a missing DRS/NDR credit will wake this output independently.
}

void
PooledMemoryDevice::onCredit(unsigned link)
{
    panic_if(link, "%s: unexpected endpoint credit link", name());
    wakeTx();
}

size_t
PooledMemoryDevice::responseQueueSize() const
{
    size_t total = 0;
    for (const auto &queue : responseQueues)
        total += queue.size();
    return total;
}

bool
PooledMemoryDevice::modelIdle() const
{
    return operations.empty() && sourceOperations.empty() &&
        requestQueue.empty() && !responseQueueSize() && !backendBlocked &&
        !txBusy && !issueEvent.scheduled() && !txEvent.scheduled();
}

std::string
PooledMemoryDevice::result() const
{
    std::ostringstream out;
    out << "{\"capacity\":" << capacity
        << ",\"backend_base\":" << backendBase
        << ",\"accepted\":" << accepted << ",\"completed\":" << completed
        << ",\"inflight\":" << operations.size()
        << ",\"max_inflight\":" << maxInflight
        << ",\"request_queue\":" << requestQueue.size()
        << ",\"response_queue\":" << responseQueueSize()
        << ",\"backend_requests\":" << backendRequests
        << ",\"backend_responses\":" << backendResponses
        << ",\"backend_request_rejects\":" << backendRequestRejects
        << ",\"backend_retry_callbacks\":" << backendRetryCallbacks
        << ",\"decode_errors\":" << decodeErrors
        << ",\"access_errors\":" << accessErrors
        << ",\"require_cxl_response\":" <<
           (requireCxlResponse ? "true" : "false")
        << ",\"logical_devices\":[";
    bool firstLd = true;
    for (const auto &[id, ld] : logicalDevices) {
        if (!firstLd)
            out << ',';
        firstLd = false;
        out << "{\"ld_id\":" << id << ",\"backing_base\":" << ld.backingBase
            << ",\"dpa_limit\":" << ld.dpaLimit << ",\"reads\":" << ld.reads
            << ",\"writes\":" << ld.writes << ",\"completed\":" << ld.completed
            << ",\"decode_errors\":" << ld.decodeErrors << ",\"decoders\":[";
        bool firstDecoder = true;
        for (const auto &decoder : ld.decoders) {
            if (!firstDecoder)
                out << ',';
            firstDecoder = false;
            out << "{\"hpa_base\":" << decoder.hpaBase
                << ",\"size\":" << decoder.size
                << ",\"dpa_skip\":" << decoder.dpaSkip
                << ",\"dpa_base\":" << decoder.dpaBase << '}';
        }
        out << "]}";
    }
    out << "],\"idle\":" <<
        (modelIdle() && transportIdle() ? "true" : "false")
        << ",\"transport\":" << transportJson() << '}';
    return out.str();
}

} // namespace gem5::simbricks::cxl
