#ifndef __DEV_X86_THLink_TYPE2_ACCEL_HH__
#define __DEV_X86_THLink_TYPE2_ACCEL_HH__

#include <array>
#include <deque>
#include <vector>

#include "base/addr_range.hh"
#include "base/trace.hh"
#include "base/types.hh"
#include "base/statistics.hh"
#include "mem/packet.hh"
#include "mem/packet_access.hh"
#include "mem/port.hh"
#include "params/THLinkType2Accel.hh"
#include "dev/pci/device.hh"
#include "dev/x86/THLink_acceptance_abi.h"


namespace gem5
{

class THLinkType2Accel : public PciDevice
{
    private:
        // Reuse the board's DMA connection while retaining response errors.
        class AcceptanceDmaPort : public DmaPort
        {
          private:
            THLinkType2Accel &owner;

          protected:
            bool recvTimingResp(PacketPtr pkt) override;

          public:
            AcceptanceDmaPort(THLinkType2Accel &device,
                              uint32_t sid, uint32_t ssid);
        };

        struct AcceptanceCommand
        {
            uint32_t op = 0;
            uint32_t width = 0;
            uint32_t count = 0;
            Addr address = 0;
            Addr destination = 0;
            uint64_t operand = 0;
            uint64_t compare = 0;
            uint32_t length = 0;
        };

        std::array<uint32_t, 24> acceptanceRegisters{};
        AcceptanceCommand acceptanceCommand;
        uint32_t acceptanceStatus = THLINK_STATUS_IDLE;
        uint32_t acceptanceError = THLINK_ERROR_NONE;
        uint32_t acceptanceCompleted = 0;
        uint64_t acceptanceResult = 0;
        const Cycles acceptanceAtomicGap;
        const AddrRange acceptanceMemoryRange;
        const RequestorID acceptanceRequestorId;
        AcceptanceDmaPort acceptanceDmaPort;
        std::vector<uint8_t> acceptanceDmaBuffer;
        bool acceptanceDmaError = false;
        PacketPtr acceptanceRetryPacket = nullptr;
        EventFunctionWrapper acceptanceIssueEvent;
        EventFunctionWrapper acceptanceDmaReadEvent;
        EventFunctionWrapper acceptanceDmaWriteEvent;

        bool acceptanceAccess(PacketPtr pkt);
        uint32_t acceptanceReadRegister(Addr offset) const;
        void acceptanceStart(uint32_t value);
        void acceptanceIssue();
        void acceptanceAtomicResponse(PacketPtr pkt);
        void acceptanceDmaReadDone();
        void acceptanceDmaWriteDone();
        void acceptanceFinish(uint32_t error = THLINK_ERROR_NONE);
        bool acceptanceValidRange(Addr address, uint32_t length) const;

        struct item {
            unsigned long phy;
            int num;
            item() : phy(0), num(0) {}
        };

        class TimingDevicePort : public RequestPort {
            public:
                TimingDevicePort(const std::string& _name, THLinkType2Accel* _device)
                    : RequestPort(_name), device(_device),
                    retryRespEvent([this]{ sendRetryResp(); }, name())
                { }
            protected:
            THLinkType2Accel* device;

            struct TickEvent : public Event
            {
                PacketPtr pkt;
                THLinkType2Accel *device;

                TickEvent(THLinkType2Accel *_device) : pkt(NULL), device(_device) {}
                const char *description() const { return "Timing THLink tick"; }
                void schedule(PacketPtr _pkt, Tick t);
            };
            EventFunctionWrapper retryRespEvent;
        };

        class DcachePort : public TimingDevicePort {
            public:

                DcachePort(THLinkType2Accel *_device)
                    : TimingDevicePort(_device->name() + ".dcache_port", _device),
                    tickEvent(_device)
                {
                cacheBlockMask = ~(device->getCacheLineSize() - 1);
                }

                Addr cacheBlockMask;
            protected:

            /** Snoop a coherence request, we need to check if this causes
            * a wakeup event on a device that is monitoring an address
            */
            virtual void recvTimingSnoopReq(PacketPtr pkt);

            virtual bool recvTimingResp(PacketPtr pkt);

            virtual void recvReqRetry();

            virtual bool isSnooping() const {
                return true;
            }

            struct DTickEvent : public TickEvent
            {
                DTickEvent(THLinkType2Accel *_device)
                    : TickEvent(_device) {}
                void process();
                const char *description() const { return "Timing THLinkDevice dcache tick"; }
            };

            DTickEvent tickEvent;

        };

        class IcachePort : public TimingDevicePort {
            public:

                IcachePort(THLinkType2Accel *_device)
                    : TimingDevicePort(_device->name() + ".icache_port", _device)
                { }

            protected:

                virtual bool recvTimingResp(PacketPtr pkt);

                virtual void recvReqRetry();
        };

        class SplitMainSenderState : public Packet::SenderState {
            public:
                int outstanding;
                PacketPtr fragments[2];

                int
                getPendingFragment()
                {
                    if (fragments[0]) {
                        return 0;
                    } else if (fragments[1]) {
                        return 1;
                    } else {
                        return -1;
                    }
                }
        };

        class SplitFragmentSenderState : public Packet::SenderState {
            public:
                SplitFragmentSenderState(PacketPtr _bigPkt, int _index) :
                    bigPkt(_bigPkt), index(_index)
                {}
                PacketPtr bigPkt;
                int index;

                void
                clearFromParent()
                {
                    SplitMainSenderState * main_send_state =
                        dynamic_cast<SplitMainSenderState *>(bigPkt->senderState);
                    main_send_state->fragments[index] = NULL;
                }
        };

        int lsu_mode;
        int lsu_num;
        int load_store;

        int cur_num;
        int recv_num;
        int put_param_finished;
        int LSU_finished;
        int stage;
        uint8_t* remote_data;

        item paddr;
        Addr cur_paddr;

        const unsigned int cacheLineSize;
        DcachePort dcachePort;
        IcachePort icachePort;
        PacketPtr dcache_pkt;

    protected:
        enum Status
        {
            Idle,
            Running,
            Faulting,
            DTBWaitResponse,
            DcacheRetry,
            DcacheWaitResponse,
            DcacheWaitSwitch,
        };

        enum AccelStatus
        {
            // Status of Accelerator
            Uninitialized,     // Nothing is ready
            Initialized,       // monitorAddr and paramsAddr are valid
            // GettingParams,     // Have issued requests for params
            ExecutingLoop,     // Got all params, actually executing
            Returning          // Returning the result to the CPU thread
        };

        Status status;
        AccelStatus accelStatus;
        Tick first_issue_time = -1;

    protected:

        /**
        * A deferred packet stores a packet along with its scheduled
        * transmission time
        */
        class DeferredPacket
        {
        public:
            const Tick tick;
            const PacketPtr pkt;
            /** When did pkt enter the transmitList */
            const Tick entryTime;
            DeferredPacket(PacketPtr _pkt, Tick _tick) : 
                tick(_tick), pkt(_pkt),
                entryTime(curTick())
            { }
        };

        // Forward declaration to allow the response port to have a pointer
        class THLinkRequestPort;

        /**
        * The port on the side that receives requests and sends
        * responses. The response port also has a buffer for the
        * responses not yet sent.
        */
        class THLinkResponsePort : public ResponsePort
        {
            private:

                /** The THLinkType2Accel to which this port belongs. */
                THLinkType2Accel& ctrl;

                /**
                * Request port on which THLinkType2Accel sends requests to the back-end memory media.
                */
                THLinkRequestPort& memReqPort;

                /** Latency in protocol processing by THLinkType2Accel. */
                const Cycles protoProcLat;

                /** Address ranges to pass through the THLinkType2Accel */
                const AddrRange devMemRange;

                /**
                * Response packet queue. Response packets are held in this
                * queue for a specified delay to model the processing delay
                * of the THLinkType2Accel.
                */
                std::deque<DeferredPacket> transmitList;

                /** Counter to track the outstanding responses. */
                unsigned int outstandingResponses;

                /** If we should send a retry when space becomes available. */
                bool retryReq;

                /** Max queue size for reserved responses. */
                unsigned int respQueueLimit;

                /**
                * Upstream caches need this packet until true is returned, so
                * hold it for deletion until a subsequent call
                */
                std::unique_ptr<Packet> pendingDelete;

                /**
                * Is this side blocked from accepting new response packets.
                *
                * @return true if the reserved space has reached the set limit
                */
                bool respQueueFull() const;

                /**
                * Handle send event, scheduled when the packet at the head of
                * the response queue is ready to transmit (for timing
                * accesses only).
                */
                void trySendTiming();

                /** Send event for the response queue. */
                EventFunctionWrapper sendEvent;

            public:
                /**
                * Constructor for the THLinkResponsePort.
                *
                * @param _name the port name including the owner
                * @param _ctrl the structural owner
                * @param _memReqPort the request port of THLinkType2Accel
                * @param _protoProcLat the delay in cycles from receiving to sending
                * @param _resp_limit the size of the response queue
                * @param _devMemRange the address range of the THLinkType2Accel
                */
                THLinkResponsePort(const std::string& _name, THLinkType2Accel& _ctrl,
                                THLinkRequestPort& _memReqPort, Cycles _protoProcLat,
                                int _resp_limit, AddrRange _devMemRange);

                /**
                * Queue a response packet to be sent out later and also schedule
                * a send if necessary.
                *
                * @param pkt a response to send out after a delay
                * @param when tick when response packet should be sent
                */
                void schedTimingResp(PacketPtr pkt, Tick when);

                /**
                * Retry any stalled request that we have failed to accept at
                * an earlier point in time. This call will do nothing if no
                * request is waiting.
                */
                void retryStalledReq();

            // protected:
                /** When receiving a timing request from the Host,
                    pass it to the back-end memory media. */
                bool recvTimingReq(PacketPtr pkt) override;

                /** When receiving a retry request from the Host,
                    pass it to the back-end memory media. */
                void recvRespRetry() override;

                /** When receiving an Atomic request from the Host,
                    pass it to the back-end memory media. */
                Tick recvAtomic(PacketPtr pkt) override;

                Tick recvAtomicBackdoor(
                    PacketPtr pkt, MemBackdoorPtr &backdoor) override;

                void recvMemBackdoorReq(
                    const MemBackdoorReq &req, MemBackdoorPtr &backdoor) override {};

                void recvFunctional(PacketPtr pkt) override {};

                /** When receiving a address range request the Host,
                    pass it to the back-end memory media. */
                AddrRangeList getAddrRanges() const override;

                Cycles processTHLinkMem(PacketPtr ptk);
        };


        /**
        * Port on the side that forwards requests to and receives 
        * responses from back-end memory media. The request port 
        * has a buffer for the requests not yet sent.
        */
        class THLinkRequestPort : public RequestPort
        {
            private:
                /** The THLinkType2Accel to which this port belongs. */
                THLinkType2Accel& ctrl;

                /**
                * The response port on the other side of the THLinkType2Accel.
                */
                THLinkResponsePort& THLinkRspPort;

                /** Latency in protocol processing by THLinkType2Accel. */
                const Cycles protoProcLat;

                /**
                * Request packet queue. Request packets are held in this
                * queue for a specified delay to model the processing delay
                * of the THLinkType2Accel.
                */
                std::deque<DeferredPacket> transmitList;

                /** Max queue size for request packets */
                const unsigned int reqQueueLimit;

                /**
                * Handle send event, scheduled when the packet at the head of
                * the outbound queue is ready to transmit (for timing
                * accesses only).
                */
                void trySendTiming();

                /** Send event for the request queue. */
                EventFunctionWrapper sendEvent;

            public:
                /**
                * Constructor for the THLinkRequestPort.
                *
                * @param _name the port name including the owner
                * @param _ctrl the structural owner
                * @param _THLinkRspPort the response port of THLinkType2Accel
                * @param _protoProcLat the delay in cycles from receiving to sending
                * @param _req_limit the size of the request queue
                */
                THLinkRequestPort(const std::string& _name, THLinkType2Accel& _ctrl,
                                THLinkResponsePort& _THLinkRspPort, Cycles _protoProcLat,
                                int _req_limit);

                /**
                * Is this side blocked from accepting new request packets.
                *
                * @return true if the occupied space has reached the set limit
                */
                bool reqQueueFull() const;

                /**
                * Queue a request packet to be sent out later and also schedule
                * a send if necessary.
                *
                * @param pkt a request to send out after a delay
                * @param when tick when response packet should be sent
                */
                void schedTimingReq(PacketPtr pkt, Tick when);

            protected:
                /** When receiving a timing request from the back-end memory media,
                    pass it to the Host. */
                bool recvTimingResp(PacketPtr pkt) override;

                /** When receiving a retry request from the back-end memory media,
                    pass it to the Host. */
                void recvReqRetry() override;
        };

        /** Response port of the THLinkType2Accel. */
        THLinkResponsePort THLinkRspPort;

        /** Request port of the THLinkType2Accel. */
        THLinkRequestPort memReqPort;

        Tick preRspTick = -1;
    
        struct THLinkStats : public statistics::Group
        {
            THLinkStats(THLinkType2Accel &_ctrl);
    
            statistics::Scalar totalLoadLatency;
            statistics::Scalar reqQueFullEvents;
            statistics::Scalar reqRetryCounts;
            statistics::Scalar rspQueFullEvents;
            statistics::Scalar reqSendFaild;
            statistics::Scalar rspSendFaild;
            statistics::Scalar reqSendSucceed;
            statistics::Scalar rspSendSucceed;
            statistics::Distribution reqQueueLenDist;
            statistics::Distribution rspQueueLenDist;
            statistics::Distribution rspOutStandDist;
            statistics::Distribution reqQueueLatDist;
            statistics::Distribution rspQueueLatDist;
            statistics::Distribution memToTHLinkCtrlRsp;
        };
    
        THLinkStats stats;

    public:
        inline unsigned int getCacheLineSize() const { return cacheLineSize; }

        Port &getPort(const std::string &if_name, PortID idx=InvalidPortID) override;
        AddrRangeList getAddrRanges() const override;

        Addr getPhyAddr(int index);

        Tick read(PacketPtr pkt) override;
        Tick write(PacketPtr pkt) override;

        void init() override;
        DrainState drain() override;

        void runLSU();
        void stage1();
        void stage2();

        void accessMemory(Addr paddr, int size, bool read, uint8_t *data);
        void sendData(const RequestPtr &req, uint8_t *data, bool read);
        PacketPtr buildPacket(const RequestPtr &req, bool read);
        bool handleReadPacket(PacketPtr pkt);
        bool handleWritePacket();
        void completeDataAccess(PacketPtr pkt);

        using Params = THLinkType2AccelParams;
        THLinkType2Accel(const Params &p);

    private:
        MemberEventWrapper<&THLinkType2Accel::runLSU> runEvent;
        MemberEventWrapper<&THLinkType2Accel::stage2> runStage2;
        void recvData(PacketPtr pkt);
        void LSUFinish();
};

} // namespace gem5

#endif // __DEV_X86_THLink_TYPE2_ACCEL_HH__
