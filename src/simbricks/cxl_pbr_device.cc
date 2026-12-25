/* SPDX-License-Identifier: BSD-3-Clause */
#include "simbricks/cxl_pbr_device.hh"

#include <algorithm>
#include <cstring>
#include <limits>
#include <sstream>
#include <stdexcept>

#include "base/logging.hh"
#include "sim/core.hh"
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
parseRow(const std::string &row, unsigned count = 5)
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
    if (fields.size() != count || (!row.empty() && row.back() == ','))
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
             p.wall_timeout_ms, pbr::WireVersion, p.parallel_start,
             p.profile_transport, p.fast_transport),
      memSide(name() + ".mem_side", *this), backendBase(p.backend_base),
      capacity(p.capacity), depth(p.queue_depth),
      requestLatency(p.request_latency), responseLatency(p.response_latency),
      sendLatency(p.flit_mode == "packed" ? 0 : p.send_latency), requireCxlResponse(p.require_cxl_response),
      sharedBacking(p.shared_backing),
      requestorId(p.system->getRequestorId(this)),
      grouped(!p.coherence_groups.empty()), rootLookupLatency(p.root_lookup_latency),
      issueEvent([this] { issueRequests(); }, name() + ".backend_issue"),
      txEvent([this] { processTx(); }, name() + ".tx"),
      fm(p.fm_socket), dcEvent([this] { pollManagement(); }, name() + ".dc")
{
    fatal_if(!capacity || backendBase > MaxAddr - capacity || (backendBase & 63),
             "%s: invalid/overflowing capacity or non-64B-aligned backend base", name());
    configureFlits(p.flit_mode, p.flit_latency, p.pack_timeout, p.pack_policy, p.rx_dispatch);
    fatal_if(!depth || !p.send_latency,
             "%s: require a positive queue depth and Flit serialization time",
             name());
    configure(p.ld_decoders, p.coherent_ranges);
    unsigned covered = 0, coherent = 0;
    for (unsigned ld = 0; ld < groupOf.size(); ++ld) groupOf[ld] = ld;
    for (const auto &[ld, device] : logicalDevices)
        for (const auto &decoder : device.decoders)
            if (decoder.coherent) coherent |= 1u << ld;
    for (unsigned g = 0; g < p.coherence_groups.size(); ++g) {
        unsigned mask = p.coherence_groups[g];
        fatal_if(!mask || mask > 0xffff || (covered & mask),
                 "%s: invalid or overlapping LD group", name());
        covered |= mask;
        for (unsigned ld = 0; ld < groupOf.size(); ++ld)
            if (mask & (1u << ld)) groupOf[ld] = g;
    }
    fatal_if(grouped && covered != coherent,
             "%s: groups must partition coherent LDs", name());
    addLink(p.socket, p.shm_path, p.listen, Device, SwitchDown);
}

void
PooledMemoryDevice::configure(const std::vector<std::string> &rows,
                              const std::vector<std::string> &coherentRows)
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

    for (const auto &row : coherentRows) {
        std::vector<uint64_t> fields;
        try { fields = parseRow(row, 3); }
        catch (const std::exception &error) {
            fatal("%s: invalid coherent range: %s", name(), error.what());
        }
        fatal_if(fields[0] >= 16 || !logicalDevices.count(fields[0]),
                 "%s: coherent range selects unknown LD", name());
        auto &ld = logicalDevices.at(fields[0]);
        auto decoder = std::find_if(ld.decoders.begin(), ld.decoders.end(),
            [&](const auto &d) {
                return d.hpaBase == fields[1] && d.size == fields[2];
            });
        fatal_if(decoder == ld.decoders.end() || decoder->coherent,
                 "%s: coherent range must select one unique full decoder", name());
        decoder->coherent = true;
    }

    // Private spans must remain isolated. Only explicitly enabled, identical,
    // entirely coherent spans may alias in this static shared-memory profile.
    for (auto left = logicalDevices.begin(); left != logicalDevices.end(); ++left) {
        auto right = left;
        for (++right; right != logicalDevices.end(); ++right) {
            const auto &a = left->second;
            const auto &b = right->second;
            const bool alias = a.backingBase < b.backingBase + b.dpaLimit &&
                               b.backingBase < a.backingBase + a.dpaLimit;
            const auto allCoherent = [](const auto &ld) {
                return std::all_of(ld.decoders.begin(), ld.decoders.end(),
                                   [](const auto &d) { return d.coherent; });
            };
            const bool allowed = sharedBacking && a.backingBase == b.backingBase &&
                a.dpaLimit == b.dpaLimit && allCoherent(a) && allCoherent(b);
            fatal_if(alias && !allowed,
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
    if (fm.enabled()) schedule(dcEvent, curTick() + 1);
}

void
PooledMemoryDevice::pollManagement()
{
    DcControl::Frame frame;
    if (!dcCommand && fm.receive(frame)) dcCommand = frame;
    if (dcCommand && relativeTick() >= (*dcCommand)[7]) {
        const int rc = updateExtent(*dcCommand);
        if (rc != EAGAIN) {
            auto reply = *dcCommand;
            reply[6] = relativeTick();
            reply[7] = rc;
            fm.send(reply);
            dcCommand.reset();
        }
    }
    schedule(dcEvent, curTick() + 200 * sim_clock::as_int::ns);
}

int
PooledMemoryDevice::updateExtent(const DcControl::Frame &cmd)
{
    const auto [op, ld, dpa, bytes, backing, lease, kind, tick] = cmd;
    if (ld > 15 || !lease || !bytes || ((dpa | bytes | backing) & 4095) ||
        !logicalDevices.count(ld) || backing >= capacity || bytes > capacity - backing ||
        (kind != 1 && kind != 2)) return EINVAL;
    const bool shared = kind == 2;
    const auto &decoders = logicalDevices.at(ld).decoders;
    if (std::none_of(decoders.begin(), decoders.end(), [&](const Decoder &d) {
            return shared == d.coherent && contains(dpa, bytes, d.dpaBase, d.size);
        })) return ERANGE;
    if (op == 2) {
        if (extents.count(lease)) return EEXIST;
        for (const auto &[key, e] : extents) {
            if (ld == e.ld && dpa < e.dpa + e.bytes && e.dpa < dpa + bytes)
                return EEXIST;
            if (backing < e.backing + e.bytes && e.backing < backing + bytes &&
                !(shared && e.shared && ld != e.ld && e.backing == backing &&
                  e.bytes == bytes && sharedBacking)) return EACCES;
        }
        extents.emplace(lease, Extent{lease, uint16_t(ld), dpa, bytes, backing, shared});
        ++dcAdds;
        return 0;
    }
    if (op != 4 || !extents.count(lease)) return ESTALE;
    const auto &e = extents.at(lease);
    if (e.ld != ld || e.dpa != dpa || e.bytes != bytes || e.backing != backing ||
        e.shared != shared) return ESTALE;
    const Addr begin = backendBase + backing, end = begin + bytes;
    // Let unrelated traffic progress. A BI may still be fetching dirty data
    // on behalf of another member; retain its reverse mapping until it retires.
    for (const auto &[id, operation] : operations)
        if (operation.line >= begin && operation.line < end) return EAGAIN;
    for (const auto &[tag, bi] : biTracker)
        if (bi.line >= begin && bi.line < end) return EAGAIN;
    extents.erase(lease);
    const bool last = std::none_of(extents.begin(), extents.end(),
        [&](const auto &it) { return it.second.backing == backing; });
    for (auto it = directory.lower_bound(begin); it != directory.end() &&
         it->first < end;) {
        if (last) it = directory.erase(it);
        else {
            it->second.permissions.release(groupOf.at(ld), ld);
            ++it;
        }
    }
    if (last) {
        validBytes.erase(validBytes.lower_bound(begin), validBytes.lower_bound(end));
        ++dcReclaims;
    }
    ++dcReleases;
    return 0;
}

std::optional<Addr>
PooledMemoryDevice::translate(uint16_t ld, Addr dpa, unsigned len) const
{
    if (!fm.enabled()) return backendBase + logicalDevices.at(ld).backingBase + dpa;
    for (const auto &[key, e] : extents)
        if (e.ld == ld && contains(dpa, len, e.dpa, e.bytes))
            return backendBase + e.backing + (dpa - e.dpa);
    return std::nullopt;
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
PooledMemoryDevice::queueMessage(const pbr::Transaction &message,
                                  uint64_t operation, int releaseChannel)
{
    const auto channel = pbr::creditChannel(message);
    const Tick ready = operation ?
        std::max(curTick(), operations.at(operation).ready) : curTick();
    responseQueues.at(channel).push_back(
        {message, operation, ready + responseLatency, releaseChannel});
    if (operation)
        ++operations.at(operation).replies;
    wakeTx();
}

void
PooledMemoryDevice::queueResponse(uint64_t operation)
{
    auto &op = operations.at(operation);
    queueMessage(op.response, operation);
    if (op.coherent && op.request.opcode == pbr::Opcode::MemRd &&
        op.response.status == pbr::Status::Success) {
        auto permission = pbr::responseFor(op.request, pbr::Status::Success);
        permission.opcode = op.request.needExclusive ? pbr::Opcode::CmpE :
            (op.request.metaValue == 0 ? pbr::Opcode::Cmp : pbr::Opcode::CmpS);
        queueMessage(permission, operation);
    }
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
    panic_if(link || request.format != pbr::Format::MLD,
             "%s: expected one HBR MLD device link", name());
    if (request.opcode == pbr::Opcode::BIRsp) {
        receiveBIRsp(request);
        releaseRx(0, pbr::creditChannel(request));
        return;
    }
    if (request.opcode == pbr::Opcode::BIConflict) {
        receiveConflict(request);
        return;
    }
    panic_if(!pbr::isRequest(request) ||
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
        trace("device_access_error", 0, message);
        queueResponse(id);
        return;
    }
    auto &ld = ldIt->second;
    if (pbr::isRead(request)) ++ld.reads;
    else if (pbr::channel(request) == pbr::Channel::RwD) ++ld.writes;
    const auto *decoder = decodeAddress(ld, request);
    if (!decoder) {
        ++decodeErrors;
        ++ld.decodeErrors;
        prepareResponse(op, pbr::Status::DecodeError);
        op.returned = true;
        trace("device_decode_error", 0, message);
        queueResponse(id);
        return;
    }

    op.dpa = decoder->dpaBase + (request.hpa - decoder->hpaBase);
    const auto address = translate(request.ldid, op.dpa,
                                   std::max<unsigned>(1, request.length));
    if (!address) {
        ++accessErrors;
        prepareResponse(op, pbr::Status::AccessDenied);
        op.returned = true;
        trace("device_dc_denied", link, message, op.dpa);
        queueResponse(id);
        return;
    }
    if (fm.enabled()) ++dcHits;
    op.backendAddress = *address;
    op.line = op.backendAddress & ~Addr(63);
    op.coherent = decoder->coherent;
    if (op.coherent != request.coherent) {
        ++accessErrors;
        prepareResponse(op, pbr::Status::AccessDenied);
        op.returned = true;
        queueResponse(id);
        return;
    }
    if (!op.coherent && request.opcode == pbr::Opcode::MemInv) {
        prepareResponse(op, pbr::Status::Unsupported);
        op.returned = true;
        queueResponse(id);
        return;
    }
    trace("device_request_recv", link, message, op.dpa);
    trace("device_hpa_to_dpa", link, message, op.dpa);
    if (op.coherent && pbr::channel(request) == pbr::Channel::Req) {
        ++coherentRequests;
        auto &entry = directory[op.line];
        if (entry.active) {
            entry.waiting.push_back(id);
            ++lineWaits;
        } else {
            entry.active = id;
            op.lineOwner = true;
            startOperation(id);
        }
    } else {
        // RwD must drain independently of a blocked Req/BISnp. In particular,
        // the dirty writeback completing that very BI cannot queue behind it.
        if (op.coherent) {
            const auto entry = directory.find(op.line);
            panic_if(entry == directory.end() || !entry->second.permissions.owns(
                         groupOf.at(request.ldid), request.ldid),
                     "%s: shared writeback without a matching DCOH owner", name());
            if (std::any_of(biTracker.begin(), biTracker.end(), [&](const auto &b) {
                    return b.second.line == op.line && b.second.ld == request.ldid;
                })) ++writebacksDuringBI;
        }
        startBackend(id);
    }
}

Addr
PooledMemoryDevice::hpaForLine(uint16_t ldId, Addr line) const
{
    const auto &ld = logicalDevices.at(ldId);
    Addr dpa;
    if (fm.enabled()) {
        const auto it = std::find_if(extents.begin(), extents.end(), [&](const auto &pair) {
            const auto &e = pair.second;
            return e.ld == ldId && contains(line, 64, backendBase + e.backing, e.bytes);
        });
        panic_if(it == extents.end(), "%s: BI without active DC extent", name());
        dpa = it->second.dpa + (line - backendBase - it->second.backing);
    } else {
        panic_if(line < backendBase + ld.backingBase, "BI precedes LD backing");
        dpa = line - backendBase - ld.backingBase;
    }
    for (const auto &d : ld.decoders)
        if (d.coherent && contains(dpa, 64, d.dpaBase, d.size))
            return d.hpaBase + (dpa - d.dpaBase);
    panic("%s: cannot reverse-map BI address for LD %u", name(), ldId);
}

void
PooledMemoryDevice::issueBI(uint64_t operation, uint16_t ld)
{
    auto &op = operations.at(operation);
    unsigned attempts = 0;
    while (biTracker.count(nextBiTag) && attempts++ < 4096)
        nextBiTag = (nextBiTag + 1) & 0xfff;
    panic_if(attempts >= 4096, "%s: BI tracker exhausted", name());
    const auto tag = nextBiTag;
    nextBiTag = (nextBiTag + 1) & 0xfff;
    biTracker.emplace(tag, BIContext{ld, op.line, operation});
    op.waitingBI.insert(tag);
    pbr::Transaction bi;
    bi.opcode = pbr::Opcode::BISnp; // Conservative invalidate, including reads.
    bi.format = pbr::Format::MLD;
    bi.coherent = true;
    bi.biId = ld; // HBR MLD BI-ID[3:0], not an ordinary LD-ID field.
    bi.biTag = tag;
    bi.hpa = hpaForLine(ld, op.line);
    queueMessage(bi);
    ++biSent;
    trace("device_bisnp", 0, pbr::encode(bi), op.line);
}

void
PooledMemoryDevice::startOperation(uint64_t id)
{
    auto &op = operations.at(id);
    auto &entry = directory.at(op.line);
    // A non-caching current read also resolves any possible dirty owner.
    const auto ld = op.request.ldid;
    if (entry.permissions.localHit(groupOf.at(ld), op.request.needExclusive, grouped)) {
        ++localHits;
        if (op.request.needExclusive) ++localXHits;
        trace("device_group_hit", 0, pbr::encode(op.request), op.line);
    } else {
        ++rootLookups;
        trace("device_root_lookup", 0, pbr::encode(op.request), op.line);
        if (rootLookupLatency) {
            schedule(new EventFunctionWrapper([this, id] { dispatchCoherence(id); },
                     name() + ".root_lookup", true), curTick() + rootLookupLatency);
            return;
        }
    }
    dispatchCoherence(id);
}

void
PooledMemoryDevice::dispatchCoherence(uint64_t id)
{
    auto &op = operations.at(id);
    const auto ld = op.request.ldid;
    const auto plan = directory.at(op.line).permissions.plan(
        groupOf.at(ld), ld, op.request.needExclusive, grouped);
    op.retainGroupX = plan.retainX;
    for (auto member : plan.localBIs) {
        ++localBIs;
        issueBI(id, member);
    }
    for (const auto &[group, members] : plan.remoteBIs) {
        ++groupRevokes;
        op.remoteAcks.emplace(group, members.size());
        for (auto member : members) {
            ++remoteBIs;
            issueBI(id, member);
        }
    }
    advanceCoherence(id);
}

void
PooledMemoryDevice::advanceCoherence(uint64_t id)
{
    auto &op = operations.at(id);
    if (!op.waitingBI.empty() || !op.remoteAcks.empty() || op.started) return;
    auto &entry = directory.at(op.line);
    if (op.request.needExclusive || op.request.metaValue != 0) {
        const auto ld = op.request.ldid;
        entry.permissions.grant(groupOf.at(ld), ld, op.request.needExclusive,
                                op.retainGroupX);
        if (op.request.needExclusive) ++grantsExclusive;
        else ++grantsShared;
    }
    trace("device_dcoh_grant", 0, pbr::encode(op.request), op.line);
    if (op.request.opcode == pbr::Opcode::MemInv) {
        op.started = op.returned = true;
        prepareResponse(op, pbr::Status::Success);
        op.response.opcode = pbr::Opcode::CmpE;
        queueResponse(id);
    } else {
        startBackend(id);
    }
}

void
PooledMemoryDevice::receiveBIRsp(const pbr::Transaction &response)
{
    const auto it = biTracker.find(response.biTag);
    panic_if(it == biTracker.end() || it->second.ld != response.biId,
             "%s: unmatched BI response", name());
    const auto context = it->second;
    auto &op = operations.at(context.operation);
    auto &entry = directory.at(context.line);
    const auto group = groupOf.at(context.ld);
    entry.permissions.release(group, context.ld);
    if (group != groupOf.at(op.request.ldid)) {
        if (--op.remoteAcks.at(group) == 0) {
            op.remoteAcks.erase(group);
            ++groupAcks;
            trace("device_group_ack", 0, pbr::encode(response), op.line);
        }
    }
    panic_if(op.waitingBI.erase(response.biTag) != 1,
             "%s: duplicate BI completion", name());
    biTracker.erase(it);
    ++biCompleted;
    trace("device_birsp", 0, pbr::encode(response), context.line);
    advanceCoherence(context.operation);
}

void
PooledMemoryDevice::receiveConflict(const pbr::Transaction &request)
{
    const auto ld = logicalDevices.find(request.ldid);
    panic_if(!request.coherent || ld == logicalDevices.end(),
             "%s: BIConflict from invalid LD/interface", name());
    const auto *decoder = decodeAddress(ld->second, request);
    panic_if(!decoder || !decoder->coherent,
             "%s: BIConflict address outside coherent LD range", name());
    const auto address = translate(request.ldid,
        decoder->dpaBase + (request.hpa - decoder->hpaBase), 1);
    panic_if(!address, "%s: conflict outside assigned capacity", name());
    const Addr line = *address & ~Addr(63);
    panic_if(std::none_of(biTracker.begin(), biTracker.end(),
                 [&](const auto &entry) {
                     return entry.second.ld == request.ldid &&
                            entry.second.line == line;
                 }), "%s: BIConflict without matching active BI", name());
    // Preserve NDR FIFO order: this Ack may not pass a previously generated
    // completion with this interface/tag. The blocked original Req resumes
    // only once the independently progressing BI completes.
    auto ack = pbr::responseFor(request, pbr::Status::Success);
    ack.opcode = pbr::Opcode::BIConflictAck;
    queueMessage(ack, 0, pbr::creditChannel(request));
    ++conflicts;
    trace("device_biconflict", 0, pbr::encode(request));
}

void
PooledMemoryDevice::startBackend(uint64_t id)
{
    auto &op = operations.at(id);
    panic_if(op.started, "%s: backend started twice", name());
    op.started = true;
    auto backendRequest = std::make_shared<Request>(
        op.backendAddress, op.request.length, 0, requestorId);
    op.packet = new Packet(backendRequest, pbr::isRead(op.request) ?
                          MemCmd::ReadReq : MemCmd::WriteReq);
    op.packet->cxl_cmd = pbr::isRead(op.request) ?
        MemCmd::M2SReq : MemCmd::M2SRwD;
    op.packet->allocate();
    if (!pbr::isRead(op.request)) op.packet->setData(op.request.data.data());
    op.packet->pushSenderState(new BackendState(id));
    requestQueue.push_back(id);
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
    if (op.coherent && !pbr::isRead(op.request)) {
        auto &entry = directory[op.line];
        // A retaining writeback keeps the existing writer; it must not
        // resurrect an owner already removed by a completed revocation.
        if (op.request.metaValue == 0)
            entry.permissions.release(groupOf.at(op.request.ldid), op.request.ldid);
    }
    prepareResponse(op, pbr::Status::Success);
    if (pbr::isRead(op.request))
        std::memcpy(op.response.data.data(), packet->getConstPtr<uint8_t>(),
                    op.request.length);
    if (fm.enabled()) {
        // Reads always traverse native media, including zero-on-first-use.
        const auto valid = validBytes.find(op.line);
        const uint64_t mask = valid == validBytes.end() ? 0 : valid->second;
        if (pbr::isRead(op.request)) {
            for (unsigned i = 0; i < op.request.length; ++i)
                if (!(mask & (uint64_t(1) << ((op.backendAddress & 63) + i))))
                    op.response.data[i] = 0;
        } else {
            validBytes[op.line] |= op.request.byteEnable;
        }
    }
    delete packet;
    op.packet = nullptr;
    op.returned = true;
    op.ready = curTick();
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
            earliest = std::min(earliest, queue.front().ready);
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
PooledMemoryDevice::finishOperation(uint64_t id)
{
    const auto it = operations.find(id);
    auto &op = it->second;
    releaseRx(0, op.requestChannel);
    const auto erased = sourceOperations.erase({op.request.ldid, op.request.tag});
    panic_if(erased != 1, "%s: lost LD/tag operation association", name());
    auto ld = logicalDevices.find(op.request.ldid);
    if (ld != logicalDevices.end()) ++ld->second.completed;
    const Addr line = op.line;
    const bool lineOwner = op.lineOwner;
    operations.erase(it);
    ++completed;
    if (lineOwner) {
        auto &entry = directory.at(line);
        panic_if(entry.active != id, "%s: lost DCOH row owner", name());
        entry.active = 0;
        if (!entry.waiting.empty()) {
            const auto next = entry.waiting.front();
            entry.waiting.pop_front();
            entry.active = next;
            operations.at(next).lineOwner = true;
            startOperation(next);
        }
    }
}

void
PooledMemoryDevice::processTx()
{
    if (txBusy) {
        panic_if(!activeTx, "%s: missing TX descriptor", name());
        const auto item = *activeTx;
        sendReserved(0, pbr::encode(item.message));
        trace("device_response_send", 0, pbr::encode(item.message));
        if (item.releaseChannel >= 0) releaseRx(0, item.releaseChannel);
        if (item.operation) {
            auto &op = operations.at(item.operation);
            panic_if(!op.returned || !op.replies, "%s: invalid reply count", name());
            if (--op.replies == 0) finishOperation(item.operation);
        }
        activeTx.reset();
        txBusy = false;
    }

    Tick earliest = MaxTick;
    for (unsigned offset = 0; offset < responseQueues.size(); ++offset) {
        const unsigned index = (nextResponse + offset) % responseQueues.size();
        auto &queue = responseQueues[index];
        if (queue.empty()) continue;
        const auto &item = queue.front();
        if (item.ready > curTick()) {
            earliest = std::min(earliest, item.ready);
            continue;
        }
        if (!reserveTx(0, pbr::creditChannel(item.message))) continue;
        activeTx = item;
        queue.pop_front();
        nextResponse = (index + 1) % responseQueues.size();
        txBusy = true;
        trace("device_tx_start", 0, pbr::encode(item.message));
        // finishOperation may have woken TX while completing this callback.
        if (txEvent.scheduled()) deschedule(txEvent);
        schedule(txEvent, curTick() + sendLatency);
        return;
    }
    if (earliest != MaxTick) {
        if (txEvent.scheduled()) reschedule(txEvent, earliest);
        else schedule(txEvent, earliest);
    }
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
    return !dcCommand && operations.empty() && sourceOperations.empty() &&
        requestQueue.empty() && !responseQueueSize() && !backendBlocked &&
        !txBusy && biTracker.empty() &&
        !issueEvent.scheduled() && !txEvent.scheduled();
}

std::string
PooledMemoryDevice::result() const
{
    std::ostringstream out;
    out << "{\"shared_backing\":" << (sharedBacking ? "true" : "false")
        << ",\"dc_extents\":" << extents.size() << ",\"dc_adds\":" << dcAdds
        << ",\"dc_releases\":" << dcReleases << ",\"dc_reclaims\":" << dcReclaims
        << ",\"dc_hits\":" << dcHits << ",\"dc_valid_lines\":" << validBytes.size()
        << ",\"capacity\":" << capacity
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
        << ",\"dcoh\":{\"coherent_requests\":" << coherentRequests
        << ",\"grouped\":" << (grouped ? "true" : "false")
        << ",\"root_lookups\":" << rootLookups
        << ",\"group_hits\":" << localHits
        << ",\"group_x_hits\":" << localXHits
        << ",\"group_revokes\":" << groupRevokes
        << ",\"group_acks\":" << groupAcks
        << ",\"local_bis\":" << localBIs
        << ",\"remote_bis\":" << remoteBIs
        << ",\"shared_grants\":" << grantsShared
        << ",\"exclusive_grants\":" << grantsExclusive
        << ",\"bisnp_sent\":" << biSent
        << ",\"birsp_received\":" << biCompleted
        << ",\"bi_inflight\":" << biTracker.size()
        << ",\"conflicts\":" << conflicts
        << ",\"line_waits\":" << lineWaits
        << ",\"writebacks_during_bi\":" << writebacksDuringBI
        << ",\"directory_entries\":" << directory.size() << '}'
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
                << ",\"dpa_base\":" << decoder.dpaBase
                << ",\"coherent\":" << (decoder.coherent ? "true" : "false") << '}';
        }
        out << "]}";
    }
    out << "],\"idle\":" <<
        (modelIdle() && transportIdle() ? "true" : "false")
        << ",\"transport\":" << transportJson() << '}';
    return out.str();
}

} // namespace gem5::simbricks::cxl
