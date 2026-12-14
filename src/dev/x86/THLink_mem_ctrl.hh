#ifndef __DEV_X86_THLink_MEM_CTRL_HH__
#define __DEV_X86_THLink_MEM_CTRL_HH__

#include <deque>

#include "base/addr_range.hh"
#include "base/trace.hh"
#include "base/types.hh"
#include "base/statistics.hh"
#include "dev/pci/device.hh"
#include "mem/packet.hh"
#include "mem/packet_access.hh"
#include "mem/port.hh"
#include "params/THLinkMemCtrl.hh"
#include "sim/clocked_object.hh"


namespace gem5
{

class THLinkMemCtrl : public PciDevice
{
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

                /** The THLinkMemCtrl to which this port belongs. */
                THLinkMemCtrl& ctrl;

                /**
                * Request port on which THLinkMemCtrl sends requests to the back-end memory media.
                */
                THLinkRequestPort& memReqPort;

                /** Latency in protocol processing by THLinkMemCtrl. */
                const Cycles protoProcLat;

                /** Address ranges to pass through the THLinkMemCtrl */
                const AddrRange devMemRange;

                /**
                * Response packet queue. Response packets are held in this
                * queue for a specified delay to model the processing delay
                * of the THLinkMemCtrl.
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
                * @param _memReqPort the request port of THLinkMemCtrl
                * @param _protoProcLat the delay in cycles from receiving to sending
                * @param _resp_limit the size of the response queue
                * @param _devMemRange the address range of the THLinkMemCtrl
                */
                THLinkResponsePort(const std::string& _name, THLinkMemCtrl& _ctrl,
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
                /** The THLinkMemCtrl to which this port belongs. */
                THLinkMemCtrl& ctrl;

                /**
                * The response port on the other side of the THLinkMemCtrl.
                */
                THLinkResponsePort& THLinkRspPort;

                /** Latency in protocol processing by THLinkMemCtrl. */
                const Cycles protoProcLat;

                /**
                * Request packet queue. Request packets are held in this
                * queue for a specified delay to model the processing delay
                * of the THLinkMemCtrl.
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
                * @param _THLinkRspPort the response port of THLinkMemCtrl
                * @param _protoProcLat the delay in cycles from receiving to sending
                * @param _req_limit the size of the request queue
                */
                THLinkRequestPort(const std::string& _name, THLinkMemCtrl& _ctrl,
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

        /** Response port of the THLinkMemCtrl. */
        THLinkResponsePort THLinkRspPort;

        /** Request port of the THLinkMemCtrl. */
        THLinkRequestPort memReqPort;

        Tick preRspTick = -1;

        struct THLinkCtrlStats : public statistics::Group
        {
            THLinkCtrlStats(THLinkMemCtrl &_ctrl);
    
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
    
        THLinkCtrlStats stats;

    public:
        Tick read(PacketPtr pkt) override;

        Tick write(PacketPtr pkt) override;

        Port &getPort(const std::string &if_name,
            PortID idx=InvalidPortID) override;

        void init() override;

        AddrRangeList getAddrRanges() const override;

        PARAMS(THLinkMemCtrl);
        THLinkMemCtrl(const Params &p);
};

} // namespace gem5

#endif // __DEV_X86_THLink_MEM_CTRL_HH__
