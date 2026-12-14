#include <cstring>
#include <limits>
#include <random>

#include "base/amo.hh"
#include "base/trace.hh"
#include "dev/x86/THLink_type2_accel.hh"
#include "debug/THLinkMemCtrl.hh"
#include "debug/THLinkType1Accel.hh"
#include "sim/system.hh"

namespace gem5
{

THLinkType2Accel::AcceptanceDmaPort::AcceptanceDmaPort(
    THLinkType2Accel &device, uint32_t sid, uint32_t ssid)
    : DmaPort(&device, device.sys, sid, ssid), owner(device)
{}

bool
THLinkType2Accel::AcceptanceDmaPort::recvTimingResp(PacketPtr pkt)
{
    if (pkt->isError())
        owner.acceptanceDmaError = true;
    return DmaPort::recvTimingResp(pkt);
}

namespace
{

template <typename T>
std::unique_ptr<AtomicOpFunctor>
acceptanceAtomicOperation(uint32_t operation, uint64_t operand,
                          uint64_t compare)
{
    switch (operation) {
      case THLINK_OP_ADD:
        return std::make_unique<AtomicOpAdd<T>>(T(operand));
      case THLINK_OP_AND:
        return std::make_unique<AtomicOpAnd<T>>(T(operand));
      case THLINK_OP_OR:
        return std::make_unique<AtomicOpOr<T>>(T(operand));
      case THLINK_OP_XOR:
        return std::make_unique<AtomicOpXor<T>>(T(operand));
      case THLINK_OP_CSWAP:
        return std::make_unique<AtomicGeneric3Op<T>>(
            T(operand), T(compare), [](T *value, T replacement, T expected) {
                if (*value == expected)
                    *value = replacement;
            });
      default:
        return nullptr;
    }
}

} // anonymous namespace

uint32_t
THLinkType2Accel::acceptanceReadRegister(Addr offset) const
{
    switch (offset) {
      case THLINK_MAGIC: return THLINK_MAGIC_VALUE;
      case THLINK_VERSION: return THLINK_ABI_VERSION;
      case THLINK_STATUS: return acceptanceStatus;
      case THLINK_COMPLETED: return acceptanceCompleted;
      case THLINK_RESULT_LO: return uint32_t(acceptanceResult);
      case THLINK_RESULT_HI: return uint32_t(acceptanceResult >> 32);
      case THLINK_ERROR: return acceptanceError;
      case THLINK_START: return 0;
      case THLINK_DEV_BASE_LO:
        return uint32_t(acceptanceMemoryRange.start());
      case THLINK_DEV_BASE_HI:
        return uint32_t(acceptanceMemoryRange.start() >> 32);
      case THLINK_DEV_SIZE_LO:
        return uint32_t(acceptanceMemoryRange.size());
      case THLINK_DEV_SIZE_HI:
        return uint32_t(acceptanceMemoryRange.size() >> 32);
      default: return acceptanceRegisters[offset / sizeof(uint32_t)];
    }
}

bool
THLinkType2Accel::acceptanceAccess(PacketPtr pkt)
{
    int bar;
    Addr offset;
    if (!getBAR(pkt->getAddr(), bar, offset) || bar != THLINK_CONTROL_BAR ||
        offset < THLINK_CONTROL_BASE ||
        offset >= THLINK_CONTROL_BASE + THLINK_CONTROL_SIZE)
        return false;

    offset -= THLINK_CONTROL_BASE;
    bool valid = pkt->getSize() == sizeof(uint32_t) &&
                 offset % sizeof(uint32_t) == 0 &&
                 offset <= THLINK_DEV_SIZE_HI;
    if (valid && pkt->isRead()) {
        pkt->setLE<uint32_t>(acceptanceReadRegister(offset));
    } else if (valid && acceptanceStatus == THLINK_STATUS_BUSY) {
        // Reject reprogramming, but allow the in-flight command to finish.
        acceptanceError = THLINK_ERROR_BUSY;
    } else if (valid && offset == THLINK_START) {
        acceptanceStart(pkt->getLE<uint32_t>());
    } else if (valid) {
        switch (offset) {
          case THLINK_OP:
          case THLINK_WIDTH:
          case THLINK_COUNT:
          case THLINK_ADDR_LO:
          case THLINK_ADDR_HI:
          case THLINK_DST_LO:
          case THLINK_DST_HI:
          case THLINK_OPERAND_LO:
          case THLINK_OPERAND_HI:
          case THLINK_COMPARE_LO:
          case THLINK_COMPARE_HI:
          case THLINK_LENGTH:
            acceptanceRegisters[offset / sizeof(uint32_t)] =
                pkt->getLE<uint32_t>();
            break;
          default:
            valid = false;
        }
    }

    if (!valid) {
        acceptanceError = THLINK_ERROR_REGISTER;
        if (acceptanceStatus != THLINK_STATUS_BUSY)
            acceptanceStatus = THLINK_STATUS_ERROR;
        if (pkt->isRead())
            std::memset(pkt->getPtr<uint8_t>(), 0, pkt->getSize());
    }
    if (pkt->needsResponse()) {
        pkt->makeResponse();
        if (!valid)
            pkt->setBadAddress();
    }
    return true;
}

bool
THLinkType2Accel::acceptanceValidRange(Addr address, uint32_t length) const
{
    if (length == 0 || address >
        std::numeric_limits<Addr>::max() - (length - 1))
        return false;
    const Addr last = address + length - 1;
    if (acceptanceMemoryRange.contains(address) &&
        acceptanceMemoryRange.contains(last))
        return true;
    // Validate every cache line, including both ends, rather than accepting
    // a transfer crossing a hole merely because its endpoints are RAM.
    if (!sys->isMemAddr(address) || !sys->isMemAddr(last))
        return false;
    for (Addr delta = 0; delta < length; delta += cacheLineSize) {
        if (!sys->isMemAddr(address + delta))
            return false;
    }
    return true;
}

void
THLinkType2Accel::acceptanceStart(uint32_t value)
{
    acceptanceError = THLINK_ERROR_NONE;
    acceptanceCompleted = 0;
    acceptanceResult = 0;
    if (value != 1) {
        acceptanceFinish(THLINK_ERROR_REGISTER);
        return;
    }
    if (accelStatus == Initialized || accelStatus == ExecutingLoop ||
        runEvent.scheduled() || runStage2.scheduled() || dcache_pkt) {
        acceptanceFinish(THLINK_ERROR_LEGACY_BUSY);
        return;
    }
    if (!sys->isTimingMode()) {
        acceptanceFinish(THLINK_ERROR_MODE);
        return;
    }

    const auto word = [this](Addr offset) {
        return acceptanceRegisters[offset / sizeof(uint32_t)];
    };
    const auto wide = [&word](Addr offset) {
        return uint64_t(word(offset)) | (uint64_t(word(offset + 4)) << 32);
    };
    acceptanceCommand = {word(THLINK_OP), word(THLINK_WIDTH),
        word(THLINK_COUNT), wide(THLINK_ADDR_LO), wide(THLINK_DST_LO),
        wide(THLINK_OPERAND_LO), wide(THLINK_COMPARE_LO),
        word(THLINK_LENGTH)};
    const auto &command = acceptanceCommand;
    if (command.op < THLINK_OP_ADD || command.op > THLINK_OP_DMA_COPY) {
        acceptanceFinish(THLINK_ERROR_OPCODE);
        return;
    }
    if (command.op == THLINK_OP_DMA_COPY) {
        if (command.length == 0 || command.length > THLINK_DMA_MAX_BYTES) {
            acceptanceFinish(THLINK_ERROR_LENGTH);
            return;
        }
        if (!acceptanceDmaPort.isConnected() ||
            !acceptanceValidRange(command.address, command.length) ||
            !acceptanceValidRange(command.destination, command.length)) {
            acceptanceFinish(THLINK_ERROR_ADDRESS);
            return;
        }
    } else {
        if (command.width != 4 && command.width != 8) {
            acceptanceFinish(THLINK_ERROR_WIDTH);
            return;
        }
        if (command.count == 0 || command.count > THLINK_MAX_COUNT) {
            acceptanceFinish(THLINK_ERROR_COUNT);
            return;
        }
        if (command.address % command.width != 0 ||
            command.address % cacheLineSize + command.width > cacheLineSize ||
            !acceptanceValidRange(command.address, command.width)) {
            acceptanceFinish(THLINK_ERROR_ADDRESS);
            return;
        }
    }
    acceptanceDmaError = false;
    acceptanceStatus = THLINK_STATUS_BUSY;
    schedule(acceptanceIssueEvent, nextCycle());
}

void
THLinkType2Accel::acceptanceIssue()
{
    const auto &command = acceptanceCommand;
    if (command.op == THLINK_OP_DMA_COPY) {
        acceptanceDmaBuffer.assign(command.length, 0);
        acceptanceDmaPort.dmaAction(MemCmd::ReadReq, command.address,
            command.length, &acceptanceDmaReadEvent,
            acceptanceDmaBuffer.data(), 0);
        return;
    }

    auto req = std::make_shared<Request>(command.address, command.width,
        Request::ATOMIC_RETURN_OP, acceptanceRequestorId);
    auto operation = command.width == 4 ?
        acceptanceAtomicOperation<uint32_t>(command.op, command.operand,
                                             command.compare) :
        acceptanceAtomicOperation<uint64_t>(command.op, command.operand,
                                             command.compare);
    req->setAtomicOpFunctor(std::move(operation));
    auto pkt = Packet::createWrite(req);
    pkt->allocate();
    std::memset(pkt->getPtr<uint8_t>(), 0, command.width);
    if (!dcachePort.sendTimingReq(pkt))
        acceptanceRetryPacket = pkt;
}

void
THLinkType2Accel::acceptanceAtomicResponse(PacketPtr pkt)
{
    if (pkt->isError() || pkt->cmd != MemCmd::SwapResp) {
        acceptanceFinish(THLINK_ERROR_MEMORY);
        return;
    }
    acceptanceResult = acceptanceCommand.width == 4 ?
        uint64_t(pkt->getLE<uint32_t>()) : pkt->getLE<uint64_t>();
    ++acceptanceCompleted;
    if (acceptanceCompleted == acceptanceCommand.count)
        acceptanceFinish();
    else
        schedule(acceptanceIssueEvent, clockEdge(acceptanceAtomicGap));
}

void
THLinkType2Accel::acceptanceDmaReadDone()
{
    if (acceptanceDmaError) {
        acceptanceFinish(THLINK_ERROR_MEMORY);
        return;
    }
    acceptanceDmaPort.dmaAction(MemCmd::WriteReq,
        acceptanceCommand.destination, acceptanceCommand.length,
        &acceptanceDmaWriteEvent, acceptanceDmaBuffer.data(), 0);
}

void
THLinkType2Accel::acceptanceDmaWriteDone()
{
    if (acceptanceDmaError) {
        acceptanceFinish(THLINK_ERROR_MEMORY);
        return;
    }
    acceptanceCompleted = acceptanceCommand.length;
    acceptanceFinish();
}

void
THLinkType2Accel::acceptanceFinish(uint32_t error)
{
    if (error != THLINK_ERROR_NONE)
        acceptanceError = error;
    acceptanceStatus = error == THLINK_ERROR_NONE ?
        THLINK_STATUS_DONE : THLINK_STATUS_ERROR;
    signalDrainDone();
}

DrainState
THLinkType2Accel::drain()
{
    return acceptanceStatus == THLINK_STATUS_BUSY ?
        DrainState::Draining : DrainState::Drained;
}

THLinkType2Accel::THLinkResponsePort::THLinkResponsePort(const std::string& _name,
                                        THLinkType2Accel& _ctrl,
                                        THLinkRequestPort& _memReqPort,
                                        Cycles _protoProcLat, int _resp_limit,
                                        AddrRange _devMemRange)
    : ResponsePort(_name), ctrl(_ctrl),
    memReqPort(_memReqPort), protoProcLat(_protoProcLat),
    devMemRange(_devMemRange), outstandingResponses(0),
    retryReq(false), respQueueLimit(_resp_limit),
    sendEvent([this]{ trySendTiming(); }, _name)
{
}

THLinkType2Accel::THLinkRequestPort::THLinkRequestPort(const std::string& _name,
                                    THLinkType2Accel& _ctrl,
                                    THLinkResponsePort& _THLinkRspPort,
                                    Cycles _protoProcLat, int _req_limit)
    : RequestPort(_name), ctrl(_ctrl),
    THLinkRspPort(_THLinkRspPort),
    protoProcLat(_protoProcLat), reqQueueLimit(_req_limit),
    sendEvent([this]{ trySendTiming(); }, _name)
{
}

THLinkType2Accel::THLinkType2Accel(const Params &p)
    : PciDevice(p),
    acceptanceAtomicGap(p.acceptance_atomic_gap < Cycles(1) ?
                        Cycles(1) : p.acceptance_atomic_gap),
    acceptanceMemoryRange(p.THLink_mem_range),
    acceptanceRequestorId(sys->getRequestorId(this, "acceptance_atomic")),
    acceptanceDmaPort(*this, p.sid, p.ssid),
    acceptanceIssueEvent([this] { acceptanceIssue(); },
                         name() + ".acceptance_issue"),
    acceptanceDmaReadEvent([this] { acceptanceDmaReadDone(); },
                           name() + ".acceptance_dma_read"),
    acceptanceDmaWriteEvent([this] { acceptanceDmaWriteDone(); },
                            name() + ".acceptance_dma_write"),
    lsu_mode(p.lsu_mode),
    lsu_num(p.lsu_num),
    load_store(p.load_store),
    cur_num(0),
    recv_num(0),
    put_param_finished(0),
    LSU_finished(0),
    stage(3),
    remote_data(nullptr),
    cur_paddr(0),
    cacheLineSize(p.cacheline_size),
    dcachePort(this),
    icachePort(this),
    dcache_pkt(nullptr),
    status(Idle),
    accelStatus(Uninitialized),
    THLinkRspPort(p.name + ".THLink_rsp_port", *this, memReqPort,
            ticksToCycles(p.proto_proc_lat), p.rsp_size, p.THLink_mem_range),
    memReqPort(p.name + ".mem_req_port", *this, THLinkRspPort,
            ticksToCycles(p.proto_proc_lat), p.req_size),
    preRspTick(0),
    stats(*this),
    runEvent(*this),
    runStage2(*this)
    {
        fatal_if(cacheLineSize < sizeof(uint64_t) ||
                 cacheLineSize != sys->cacheLineSize(),
                 "THLink cacheline_size must match the system cache line");
        remote_data = new uint8_t[64]; // cacheline size is 64 bytes
        DPRINTF(THLinkMemCtrl, "BAR0_addr:0x%lx, BAR0_size:0x%lx\n",
            p.BAR0->addr(), p.BAR0->size());
    }

THLinkType2Accel::THLinkStats::THLinkStats(THLinkType2Accel &_ctrl)
    : statistics::Group(&_ctrl),

      ADD_STAT(totalLoadLatency, statistics::units::Tick::get(),
               "total lsu load latency"),
      ADD_STAT(reqQueFullEvents, statistics::units::Count::get(),
               "Number of times the request queue has become full"),
      ADD_STAT(reqRetryCounts, statistics::units::Count::get(),
               "Number of times the request was sent for retry"),
      ADD_STAT(rspQueFullEvents, statistics::units::Count::get(),
               "Number of times the response queue has become full"),
      ADD_STAT(reqSendFaild, statistics::units::Count::get(),
               "Number of times the request send failed"),
      ADD_STAT(rspSendFaild, statistics::units::Count::get(),
               "Number of times the response send failed"),
      ADD_STAT(reqSendSucceed, statistics::units::Count::get(),
               "Number of times the request send succeeded"),
      ADD_STAT(rspSendSucceed, statistics::units::Count::get(),
               "Number of times the response send succeeded"),
      ADD_STAT(reqQueueLenDist, "Request queue length distribution (Count)"),
      ADD_STAT(rspQueueLenDist, "Response queue length distribution (Count)"),
      ADD_STAT(rspOutStandDist, "outstandingResponses distribution (Count)"),
      ADD_STAT(reqQueueLatDist, "Response queue latency distribution (Tick)"),
      ADD_STAT(rspQueueLatDist, "Response queue latency distribution (Tick)"),
      ADD_STAT(memToTHLinkCtrlRsp, "Distribution of the time intervals between "
               "consecutive mem responses from the memory media to the THLinkCtrl (Cycle)")
{
    reqQueueLenDist
        .init(0, 49, 10)
        .flags(statistics::nozero);
    rspQueueLenDist
        .init(0, 49, 10)
        .flags(statistics::nozero);
    rspOutStandDist
        .init(0, 49, 10)
        .flags(statistics::nozero);
    reqQueueLatDist
        .init(12000, 41999, 1000)
        .flags(statistics::nozero);
    rspQueueLatDist
        .init(12000, 41999, 1000)
        .flags(statistics::nozero);
    memToTHLinkCtrlRsp
        .init(0, 299, 10)
        .flags(statistics::nozero);
}


void
THLinkType2Accel::TimingDevicePort::TickEvent::schedule(PacketPtr _pkt, Tick t)
{
    pkt = _pkt;
    device->schedule(this, t);
}

void
THLinkType2Accel::DcachePort::recvTimingSnoopReq(PacketPtr pkt)
{
    DPRINTF(THLinkType1Accel, "%s received atomic snoop pkt for addr:%#x %s\n",
            __func__, pkt->getAddr(), pkt->cmdString());
}

bool
THLinkType2Accel::DcachePort::recvTimingResp(PacketPtr pkt)
{
    if (pkt->req->requestorId() == device->acceptanceRequestorId) {
        device->acceptanceAtomicResponse(pkt);
        delete pkt;
        return true;
    }
    DPRINTF(THLinkType1Accel, "Received load/store response %#x\n", pkt->getAddr());

    if (device->accelStatus == ExecutingLoop) {
        device->recvData(pkt);
    } else if (device->accelStatus == Returning) {
        // No need to process
    } else {
        panic("Got a memory response at a bad time");
    }

    // delete pkt->req;
    delete pkt;
    return true;
}

void
THLinkType2Accel::recvData(PacketPtr pkt)
{
    if (pkt->isRead()) {
        pkt->writeData(remote_data);
        DPRINTF(THLinkType1Accel, "Received LOAD data for addr %#x, recv_num: %d\n",
                pkt->getAddr(), recv_num);
    } else if (pkt->isWrite()) {
        DPRINTF(THLinkType1Accel, "Confirmed STORE completion for addr %#x, recv_num: %d\n",
                pkt->getAddr(), recv_num);
    } else {
        panic("Unexpected packet type: %s", pkt->cmdString());
    }

    stage = 3;
    recv_num++;
    if (recv_num >= paddr.num) {
        DPRINTF(THLinkType1Accel, "All LSU responses have been received!\n");
        LSUFinish();
    }
}

void
THLinkType2Accel::LSUFinish()
{
    accelStatus = Returning;
    stats.totalLoadLatency = clockEdge() - first_issue_time;
    LSU_finished = 1;
}

bool
THLinkType2Accel::IcachePort::recvTimingResp(PacketPtr pkt)
{
    DPRINTF(THLinkType1Accel, "Received fetch response %#x\n", pkt->getAddr());
    return true;
}

void
THLinkType2Accel::IcachePort::recvReqRetry()
{
    DPRINTF(THLinkType1Accel, "Received retry req\n");
}

void
THLinkType2Accel::DcachePort::DTickEvent::process()
{
    device->completeDataAccess(pkt);
}

void
THLinkType2Accel::DcachePort::recvReqRetry()
{
    if (device->acceptanceRetryPacket) {
        if (sendTimingReq(device->acceptanceRetryPacket))
            device->acceptanceRetryPacket = nullptr;
        return;
    }
    // we shouldn't get a retry unless we have a packet that we're
    // waiting to transmit
    assert(device->dcache_pkt != NULL);
    assert(device->status == DcacheRetry);
    PacketPtr tmp = device->dcache_pkt;
    if (tmp->senderState) {
        // This is a packet from a split access.
        SplitFragmentSenderState * send_state =
            dynamic_cast<SplitFragmentSenderState *>(tmp->senderState);
        assert(send_state);
        PacketPtr big_pkt = send_state->bigPkt;

        SplitMainSenderState * main_send_state =
            dynamic_cast<SplitMainSenderState *>(big_pkt->senderState);
        assert(main_send_state);

        if (sendTimingReq(tmp)) {
            // If we were able to send without retrying, record that fact
            // and try sending the other fragment.
            send_state->clearFromParent();
            int other_index = main_send_state->getPendingFragment();
            if (other_index > 0) {
                tmp = main_send_state->fragments[other_index];
                device->dcache_pkt = tmp;
                if ((big_pkt->isRead() && device->handleReadPacket(tmp)) ||
                        (big_pkt->isWrite() && device->handleWritePacket())) {
                    main_send_state->fragments[other_index] = NULL;
                }
            } else {
                device->status = DcacheWaitResponse;
                // memory system takes ownership of packet
                device->dcache_pkt = NULL;
            }
        }
    } else if (sendTimingReq(tmp)) {
        DPRINTF(THLinkType1Accel, "request LOAD for addr %#x, cur_num: %d\n", device->cur_paddr, device->cur_num);
        device->status = DcacheWaitResponse;
        // memory system takes ownership of packet
        device->dcache_pkt = NULL;
        device->cur_num++;
        if (device->cur_num < device->paddr.num)
            device->stage1();
        else
            DPRINTF(THLinkType1Accel, "All LSU requests have been issued!\n");
    } else {
        DPRINTF(THLinkType1Accel, "Received retry req-3\n");
    }
}

Port &
THLinkType2Accel::getPort(const std::string &if_name, PortID idx)
{
    if (if_name == "dma") {
        return acceptanceDmaPort;
    } else if (if_name == "THLink_rsp_port") {
        return THLinkRspPort;
    } else if (if_name == "mem_req_port") {
        return memReqPort;
    } else if (if_name == "dcache_port") {
        return dcachePort;
    } else if (if_name == "icache_port") {
        return icachePort;
    }
    else {
        return PioDevice::getPort(if_name, idx);
        fatal("%s does not have any master port named %s\n", name(), if_name);
    }
}

void
THLinkType2Accel::init()
{
    if (!THLinkRspPort.isConnected() || !memReqPort.isConnected()
         || !pioPort.isConnected() || !dcachePort.isConnected() ||
         !acceptanceDmaPort.isConnected())
        panic("THLink port of %s not connected to anything!", name());

    // The derived DMA port owns the external connection. Calling
    // DmaDevice::init() would inspect the unused base-class DMA port.
    PioDevice::init();
    THLinkRspPort.sendRangeChange();
}

AddrRangeList
THLinkType2Accel::getAddrRanges() const
{
    DPRINTF(THLinkMemCtrl, "PIO base AddrRanges:\n");
    AddrRangeList ranges = PciDevice::getAddrRanges();
    for (const auto &r : ranges) {
        DPRINTF(THLinkMemCtrl,
                "  range [%#lx - %#lx) size %#lx\n",
                r.start(), r.end(), r.size());
    }
    return ranges;
}

Addr
THLinkType2Accel::getPhyAddr(int index)
{
    Addr phy_addr = 0;
    thread_local static std::mt19937 generator(std::random_device{}());
    std::uniform_int_distribution<size_t> distribution(0, 63);
    switch(lsu_mode) {
        case 1:
            // single-point access, return the next address
            phy_addr = paddr.phy + cacheLineSize;
            // phy_addr = 0xb6900000;
            break;
        case 2:
            // sequential access
            phy_addr = paddr.phy + index * cacheLineSize;
            break;
        case 3:
            // random access
            phy_addr = paddr.phy + distribution(generator) * cacheLineSize;
            break;
        default:
            phy_addr = paddr.phy;
    }
    return phy_addr;
}

Tick
THLinkType2Accel::read(PacketPtr pkt)
{
    if (acceptanceAccess(pkt))
        return pioDelay;
    DPRINTF(THLinkType1Accel, "read address : (%lx, %lx)\n", pkt->getAddr(),
            pkt->getSize());
    if(LSU_finished == 0){
        // haven't done
        pkt->setRaw(0);
    }else if(LSU_finished == 1){
        // done
        pkt->setRaw(12);
    }

    if (pkt->needsResponse()) {
        pkt->makeResponse();
    }
    return pioDelay;
}

Tick
THLinkType2Accel::write(PacketPtr pkt)
{
    if (acceptanceAccess(pkt))
        return pioDelay;
    if (acceptanceStatus == THLINK_STATUS_BUSY) {
        if (pkt->needsResponse()) {
            pkt->makeResponse();
            pkt->setBadAddress();
        }
        return pioDelay;
    }
    DPRINTF(THLinkType1Accel, "write address : (%lx, %lx)\n", pkt->getAddr(),
            pkt->getSize());
    if(paddr.phy == 0) {
        pkt->writeData((uint8_t*)&paddr.phy);
        paddr.phy = 0xb4900000;
        DPRINTF(THLinkType1Accel, "get paddr phy: %d\n", paddr.phy);
    } else if(paddr.num == 0) {
        pkt->writeData((uint8_t*)&paddr.num);
        paddr.num = lsu_num; // Manually control the number of tests
        DPRINTF(THLinkType1Accel, "get paddr num: %d\n", paddr.num);
    } else if(put_param_finished == 0){
        pkt->writeData((uint8_t*)&put_param_finished);
        if(put_param_finished == 1) {
            accelStatus = Initialized;
            schedule(runEvent, clockEdge(Cycles(1)));   // perform LSU
        }
    }

    if (pkt->needsResponse()) {
        pkt->makeResponse();
    }
    return pioDelay;
}

void
THLinkType2Accel::runLSU()
{
    assert(accelStatus == Initialized);
    accelStatus = ExecutingLoop;

    // start compute
    assert(stage == 3 && cur_num < paddr.num);
    if (first_issue_time == -1) {
        first_issue_time = clockEdge();
    }
    stage1();
}

void
THLinkType2Accel::stage1()
{
    stage = 1;
    cur_paddr = this->getPhyAddr(cur_num);
    this->schedule(runStage2, this->nextCycle());
}

void
THLinkType2Accel::stage2()
{
    stage = 2;
    if (load_store == 1) { // load
        uint8_t *temp = new uint8_t[64];
        this->accessMemory(cur_paddr, 64, 1, temp);
    } else if (load_store == 2) { // store
        uint8_t *temp = new uint8_t[64];
        std::memset(temp, 0, 64);
        this->accessMemory(cur_paddr, 64, 0, temp);
    } else {
        panic("Invalid load/store mode\n");
    }
}

void
THLinkType2Accel::accessMemory(Addr paddr, int size, bool read, uint8_t *data)
{
    RequestPtr req = std::make_shared<Request>(paddr, size, 0, 0);
    this->sendData(req, data, read);
}

void
THLinkType2Accel::sendData(const RequestPtr &req, uint8_t *data, bool read)
{
    PacketPtr pkt = buildPacket(req, read);
    pkt->dataDynamic<uint8_t>(data);

    if (req->getFlags().isSet(Request::NO_ACCESS)) {
        assert(!dcache_pkt);
        pkt->makeResponse();
    } else if (read) {
        handleReadPacket(pkt);
    } else {
        bool do_access = true;  // flag to suppress cache access
        if (do_access) {
            dcache_pkt = pkt;
            handleWritePacket();
            do_access = false;
        } else {
            status = DcacheWaitResponse;
        }
    }
}

PacketPtr
THLinkType2Accel::buildPacket(const RequestPtr &req, bool read)
{
    return read ? Packet::createRead(req) : Packet::createWrite(req);
}

bool
THLinkType2Accel::handleReadPacket(PacketPtr pkt)
{
    if (!dcachePort.sendTimingReq(pkt)) {
        DPRINTF(THLinkType1Accel, "Failed to send LOAD request, curr_num: %d\n", cur_num);
        status = DcacheRetry;
        dcache_pkt = pkt;
    } else {
        DPRINTF(THLinkType1Accel, "request LOAD for addr %#x, cur_num: %d\n", cur_paddr, cur_num);
        cur_num++;
        if (cur_num < paddr.num)
            stage1();
        else
            DPRINTF(THLinkType1Accel, "All LSU requests have been issued!\n");

        status = DcacheWaitResponse;
        // memory system takes ownership of packet
        dcache_pkt = NULL;
    }
    return dcache_pkt == NULL;
}

bool
THLinkType2Accel::handleWritePacket()
{
    if (!dcachePort.sendTimingReq(dcache_pkt)) {
        DPRINTF(THLinkType1Accel, "Failed to send STORE request, curr_num: %d\n", cur_num);
        status = DcacheRetry;
    } else {
        DPRINTF(THLinkType1Accel, "request STORE for addr %#x, cur_num: %d\n", cur_paddr, cur_num);
        cur_num++;
        if (cur_num < paddr.num)
            stage1();
        else
            DPRINTF(THLinkType1Accel, "All LSU requests have been issued!\n");

        status = DcacheWaitResponse;
        // memory system takes ownership of packet
        dcache_pkt = NULL;
    }
    return dcache_pkt == NULL;
}

void
THLinkType2Accel::completeDataAccess(PacketPtr pkt)
{
    DPRINTF(THLinkType1Accel, "completeDataAccess: %s\n", pkt->cmdString());
}


bool
THLinkType2Accel::THLinkResponsePort::respQueueFull() const
{
    if (outstandingResponses == respQueueLimit) {
        ctrl.stats.rspQueFullEvents++;
        return true;
    } else {
        return false;
    }
}

bool
THLinkType2Accel::THLinkRequestPort::reqQueueFull() const
{
    if (transmitList.size() == reqQueueLimit) {
        ctrl.stats.reqQueFullEvents++;
        return true;
    } else {
        return false;
    }
}

bool
THLinkType2Accel::THLinkRequestPort::recvTimingResp(PacketPtr pkt)
{
    // all checks are done when the request is accepted on the response
    // side, so we are guaranteed to have space for the response
    DPRINTF(THLinkMemCtrl, "recvTimingResp: %s addr 0x%x\n",
            pkt->cmdString(), pkt->getAddr());

    DPRINTF(THLinkMemCtrl, "Request queue size: %d\n", transmitList.size());

    if (ctrl.preRspTick == -1) {
        ctrl.preRspTick = ctrl.clockEdge();
    } else {
        ctrl.stats.memToTHLinkCtrlRsp.sample(
            ctrl.ticksToCycles(ctrl.clockEdge() - ctrl.preRspTick));
        ctrl.preRspTick = ctrl.clockEdge();
    }

    // technically the packet only reaches us after the header delay,
    // and typically we also need to deserialise any payload
    Tick receive_delay = pkt->headerDelay + pkt->payloadDelay;
    pkt->headerDelay = pkt->payloadDelay = 0;

    THLinkRspPort.schedTimingResp(pkt, ctrl.clockEdge(protoProcLat) +
                              receive_delay);

    return true;
}

bool
THLinkType2Accel::THLinkResponsePort::recvTimingReq(PacketPtr pkt)
{
    DPRINTF(THLinkMemCtrl, "recvTimingReq: %s addr 0x%x\n",
            pkt->cmdString(), pkt->getAddr());

    panic_if(pkt->cacheResponding(), "Should not see packets where cache "
             "is responding");

    if (retryReq)
        return false;

    DPRINTF(THLinkMemCtrl, "Response queue size: %d outresp: %d\n",
            transmitList.size(), outstandingResponses);

    // if the request queue is full then there is no hope
    if (memReqPort.reqQueueFull()) {
        DPRINTF(THLinkMemCtrl, "Request queue full\n");
        retryReq = true;
    } else {
        // look at the response queue if we expect to see a response
        bool expects_response = pkt->needsResponse();
        if (expects_response) {
            if (respQueueFull()) {
                DPRINTF(THLinkMemCtrl, "Response queue full\n");
                retryReq = true;
            } else {
                // ok to send the request with space for the response
                DPRINTF(THLinkMemCtrl, "Reserving space for response\n");
                assert(outstandingResponses != respQueueLimit);
                ++outstandingResponses;

                // no need to set retryReq to false as this is already the
                // case
                ctrl.stats.rspOutStandDist.sample(outstandingResponses);
            }
        }

        if (!retryReq) {
            Tick receive_delay = pkt->headerDelay + pkt->payloadDelay;
            pkt->headerDelay = pkt->payloadDelay = 0;

            memReqPort.schedTimingReq(pkt, ctrl.clockEdge(protoProcLat) +
                                      receive_delay);
        }
    }

    // remember that we are now stalling a packet and that we have to
    // tell the sending requestor to retry once space becomes available,
    // we make no distinction whether the stalling is due to the
    // request queue or response queue being full
    return !retryReq;
}

void
THLinkType2Accel::THLinkResponsePort::retryStalledReq()
{
    if (retryReq) {
        DPRINTF(THLinkMemCtrl, "Request waiting for retry, now retrying\n");
        retryReq = false;
        sendRetryReq();
        ctrl.stats.reqRetryCounts++;
    }
}

void
THLinkType2Accel::THLinkRequestPort::schedTimingReq(PacketPtr pkt, Tick when)
{
    // If we're about to put this packet at the head of the queue, we
    // need to schedule an event to do the transmit.  Otherwise there
    // should already be an event scheduled for sending the head
    // packet.
    if (transmitList.empty()) {
        ctrl.schedule(sendEvent, when);
    }

    assert(transmitList.size() != reqQueueLimit);

    transmitList.emplace_back(pkt, when);

    ctrl.stats.reqQueueLenDist.sample(transmitList.size());
}

void
THLinkType2Accel::THLinkResponsePort::schedTimingResp(PacketPtr pkt, Tick when)
{
    if (transmitList.empty()) {
        ctrl.schedule(sendEvent, when);
    }

    transmitList.emplace_back(pkt, when);

    ctrl.stats.rspQueueLenDist.sample(transmitList.size());
}

void
THLinkType2Accel::THLinkRequestPort::trySendTiming()
{
    assert(!transmitList.empty());

    DeferredPacket req = transmitList.front();

    assert(req.tick <= curTick());

    PacketPtr pkt = req.pkt;

    DPRINTF(THLinkMemCtrl, "trySend request addr 0x%x, queue size %d\n",
            pkt->getAddr(), transmitList.size());

    if (sendTimingReq(pkt)) {
        // send successful
        ctrl.stats.reqSendSucceed++;
        ctrl.stats.reqQueueLatDist.sample(curTick() - req.entryTime);

        transmitList.pop_front();

        ctrl.stats.reqQueueLenDist.sample(transmitList.size());
        DPRINTF(THLinkMemCtrl, "trySend request successful\n");

        // If there are more packets to send, schedule event to try again.
        if (!transmitList.empty()) {
            DeferredPacket next_req = transmitList.front();
            DPRINTF(THLinkMemCtrl, "Scheduling next send\n");
            ctrl.schedule(sendEvent, std::max(next_req.tick,
                                                ctrl.clockEdge()));
        }

        // if we have stalled a request due to a full request queue,
        // then send a retry at this point, also note that if the
        // request we stalled was waiting for the response queue
        // rather than the request queue we might stall it again
        THLinkRspPort.retryStalledReq();
    } else {
        ctrl.stats.reqSendFaild++;
    }

    // if the send failed, then we try again once we receive a retry,
    // and therefore there is no need to take any action
}

void
THLinkType2Accel::THLinkResponsePort::trySendTiming()
{
    assert(!transmitList.empty());

    DeferredPacket resp = transmitList.front();

    assert(resp.tick <= curTick());

    PacketPtr pkt = resp.pkt;

    DPRINTF(THLinkMemCtrl, "trySend response addr 0x%x, outstanding %d\n",
            pkt->getAddr(), outstandingResponses);

    if (sendTimingResp(pkt)) {
        // send successful
        ctrl.stats.rspSendSucceed++;
        ctrl.stats.rspQueueLatDist.sample(curTick() - resp.entryTime);

        transmitList.pop_front();

        ctrl.stats.rspQueueLenDist.sample(transmitList.size());
        DPRINTF(THLinkMemCtrl, "trySend response successful\n");

        assert(outstandingResponses != 0);
        --outstandingResponses;

        ctrl.stats.rspOutStandDist.sample(outstandingResponses);

        // If there are more packets to send, schedule event to try again.
        if (!transmitList.empty()) {
            DeferredPacket next_resp = transmitList.front();
            DPRINTF(THLinkMemCtrl, "Scheduling next send\n");
            ctrl.schedule(sendEvent, std::max(next_resp.tick,
                                                ctrl.clockEdge()));
        }

        // if there is space in the request queue and we were stalling
        // a request, it will definitely be possible to accept it now
        // since there is guaranteed space in the response queue
        if (!memReqPort.reqQueueFull() && retryReq) {
            DPRINTF(THLinkMemCtrl, "Request waiting for retry, now retrying\n");
            retryReq = false;
            sendRetryReq();
            ctrl.stats.reqRetryCounts++;
        }
    } else {
        ctrl.stats.rspSendFaild++;
    }

    // if the send failed, then we try again once we receive a retry,
    // and therefore there is no need to take any action
}

void
THLinkType2Accel::THLinkRequestPort::recvReqRetry()
{
    trySendTiming();
}

void
THLinkType2Accel::THLinkResponsePort::recvRespRetry()
{
    trySendTiming();
}

Tick
THLinkType2Accel::THLinkResponsePort::recvAtomic(PacketPtr pkt)
{
    DPRINTF(THLinkMemCtrl, "THLinkMemCtrl recvAtomic: %s AddrRange: %s\n",
            pkt->cmdString(), pkt->getAddrRange().to_string());
    panic_if(pkt->cacheResponding(), "Should not see packets where cache "
             "is responding");

    Cycles delay = processTHLinkMem(pkt);

    Tick access_delay = memReqPort.sendAtomic(pkt);

    DPRINTF(THLinkMemCtrl, "access_delay=%ld, proto_proc_lat=%ld, total=%ld\n",
            access_delay, delay, delay * ctrl.clockPeriod() + access_delay);
    return delay * ctrl.clockPeriod() + access_delay;
}

Tick
THLinkType2Accel::THLinkResponsePort::recvAtomicBackdoor(
    PacketPtr pkt, MemBackdoorPtr &backdoor)
{
    Cycles delay = processTHLinkMem(pkt);

    return delay * ctrl.clockPeriod() + memReqPort.sendAtomicBackdoor(
        pkt, backdoor);
}

Cycles
THLinkType2Accel::THLinkResponsePort::processTHLinkMem(PacketPtr pkt) {
    if (pkt->THLink_cmd == MemCmd::M2SReq) {
        assert(pkt->isRead());
    } else if (pkt->THLink_cmd == MemCmd::M2SRwD) {
        assert(pkt->isWrite());
    }
    return protoProcLat + protoProcLat;
}

AddrRangeList
THLinkType2Accel::THLinkResponsePort::getAddrRanges() const
{
    AddrRangeList ranges;
    ranges.push_back(devMemRange);
    DPRINTF(THLinkMemCtrl, "THLinkResponsePort base AddrRanges:\n");
    for (const auto &r : ranges) {
        DPRINTF(THLinkMemCtrl,
                "  range [%#lx - %#lx) size %#lx\n",
                r.start(), r.end(), r.size());
    }

    DPRINTF(THLinkMemCtrl,
            "THLinkResponsePort adds devMemRange [%#lx - %#lx) size %#lx\n",
            devMemRange.start(), devMemRange.end(), devMemRange.size());
    return ranges;
}

} // namespace gem5
