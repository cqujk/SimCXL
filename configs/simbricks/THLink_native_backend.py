"""Reuse SimTHLink's Type-3 controller in a CPU-less fabric device process.

The PCI context exists to satisfy the original THLinkMemCtrl/PciDevice contract.
It is not part of the fabric data path and does not boot a guest.  Host-side
THLinkBridge processing remains in the host simulator.
"""

import json

import m5

from gem5.components.memory.single_channel import (
    DIMM_DDR5_4400,
    SingleChannelDDR4_3200,
)
from m5.objects import (
    AddrRange,
    BaseCPU,
    THLinkMemCtrl,
    IOXBar,
    Pc,
    SimpleMemory,
    StubWorkload,
)


CONTROLLER_COUNTERS = (
    "reqSendSucceed",
    "rspSendSucceed",
    "reqQueFullEvents",
    "rspQueFullEvents",
    "reqRetryCounts",
    "reqSendFaild",
    "rspSendFaild",
)


def _counter(obj, name):
    """Read native scalar/vector counters without parsing stats.txt."""
    value = obj.resolveStat(name).value
    return int(sum(value) if isinstance(value, (list, tuple)) else value)


class NativeType3Backend:
    """References to the native objects and their JSON-serializable evidence."""

    def __init__(self, adapter, controller, controllers, memories, media_objects, metadata):
        self.adapter = adapter
        self.controller = controller
        self.controllers = tuple(controllers)
        self.memories = tuple(memories)
        self._media_objects = tuple(media_objects)
        self._metadata = metadata
        self._drain = {
            "native_drain_complete": False,
            "transport_quiesced": False,
            "native_drain_start_tick": None,
            "native_drain_end_tick": None,
            "native_drain_method": None,
            "native_drain_stop_cause": None,
        }

    @property
    def metadata(self):
        # Configuration helpers run before System is attached to Root.  Derive
        # paths when queried so results never retain an orphan object's path.
        return {
            **self._metadata,
            **self._drain,
            "controller_path": self.controller.path(),
            "data_path": [
                self.adapter.path() + ".mem_side",
                self.controller.path() + ".THLink_rsp_port",
                self.controller.path() + ".mem_req_port",
                *[obj.path() for obj in self._media_objects],
            ],
        }

    def drain_after_stop(self, *, stop_cause, sources_stopped):
        """Drain native media only after the caller's common simulation stop.

        Call from top-level Python after simulate() returns and every source
        has stopped issuing.  Fabric idle alone does not prove that DDR writes
        have completed.  Quiescing the idle transport first prevents a future
        synchronization event from waiting for peers that have already exited.
        No further simulate() or transport work is supported after this call.
        """
        if self._drain["native_drain_complete"]:
            return dict(self._drain)
        if sources_stopped is not True:
            raise RuntimeError("native drain requires all fabric sources to have stopped")
        if stop_cause not in (
            "THLink fabric coordinated stop", "simulate() limit reached"
        ):
            raise RuntimeError(f"native drain requires a common stop, got {stop_cause!r}")
        fabric = json.loads(self.adapter.result())
        if (not fabric.get("idle")
                or fabric.get("accepted") != fabric.get("completed")
                or fabric.get("backend_requests") != fabric.get("backend_responses")):
            raise RuntimeError("cannot quiesce/drain a device with fabric transactions in flight")
        self._drain["native_drain_start_tick"] = int(m5.curTick())
        self._drain["native_drain_stop_cause"] = stop_cause
        self.adapter.quiesceTransport()
        quiesced = json.loads(self.adapter.result()).get("transport", {}).get("quiesced")
        if quiesced is not True:
            raise RuntimeError("native drain could not verify quiesced transport state")
        self._drain["transport_quiesced"] = quiesced
        self._drain["native_drain_method"] = "m5.drain"
        # m5.drain returns only after DrainManager's isDrained() assertion.
        # Use the original MemCtrl/DRAM drain contract unchanged. With DRAM
        # powerdown disabled it does not inspect every private writeDoneEvent.
        m5.drain()
        self._drain["native_drain_end_tick"] = int(m5.curTick())
        self._drain["native_drain_complete"] = True
        return dict(self._drain)

    def result(self):
        """Call after instantiate; all values come from native gem5 stats."""
        metadata = self.metadata
        channels = []
        for index, (controller, memory) in enumerate(
            zip(self.controllers, self.memories)
        ):
            reads = _counter(memory, "numReads")
            writes = _counter(memory, "numWrites")
            channels.append({
                "index": index,
                "controller_path": controller.path(),
                "memory_path": memory.path(),
                "read_requests": (
                    _counter(controller, "readReqs")
                    if metadata["media"] == "ddr" else reads
                ),
                "write_requests": (
                    _counter(controller, "writeReqs")
                    if metadata["media"] == "ddr" else writes
                ),
                "reads": reads,
                "writes": writes,
                "bytes_read": _counter(memory, "bytesRead"),
                "bytes_written": _counter(memory, "bytesWritten"),
                # These are DRAM command issues, distinct from early-acked
                # AbstractMemory accesses. Native drain-contract completion is
                # established above by m5.drain(), not by a burst counter alone.
                "media_read_bursts": (
                    _counter(memory, "readBursts")
                    if metadata["media"] == "ddr" else None
                ),
                "media_write_bursts": (
                    _counter(memory, "writeBursts")
                    if metadata["media"] == "ddr" else None
                ),
            })
        return {
            **metadata,
            "controller": {
                name: _counter(self.controller, name)
                for name in CONTROLLER_COUNTERS
            },
            "channels": channels,
        }


def configure_native_type3(
    system,
    adapter,
    *,
    backend_base,
    capacity_bytes,
    is_asic,
    media="ddr",
    memory_latency="30ns",
    queue_size=None,
    protocol_latency=None,
    memory_bandwidth="12.8GiB/s",
    request_queue_size=None,
    response_queue_size=None,
):
    """Connect a fabric adapter to the existing Type-3 processing path.

    ``system`` must already own its clock/voltage domains and ``adapter``.
    Capacity includes all statically isolated host partitions.  This first
    iteration keeps the original power-of-two PCI BAR capacity restriction.
    ``media='simple'`` retains the controller but replaces only the media for
    deterministic timing comparisons; DDR uses connectMemory and THLinkMemBar.
    """
    if not isinstance(capacity_bytes, int) or isinstance(capacity_bytes, bool):
        raise ValueError("native Type-3 capacity_bytes must be an integer")
    if capacity_bytes <= 0 or capacity_bytes & (capacity_bytes - 1):
        raise ValueError("native Type-3 total capacity must be a positive power of two")
    if not isinstance(backend_base, int) or not 0 <= backend_base < 1 << 64:
        raise ValueError("native Type-3 backend_base must be a 64-bit address")
    if capacity_bytes > (1 << 64) - backend_base:
        raise ValueError("native Type-3 backing range overflows the address space")
    if media not in ("ddr", "simple"):
        raise ValueError("native Type-3 media must be 'ddr' or 'simple'")
    if queue_size is None:
        queue_size = 48 if is_asic else 36
    if not isinstance(queue_size, int) or isinstance(queue_size, bool) or queue_size <= 0:
        raise ValueError("native Type-3 queue_size must be a positive integer")
    request_queue_size = queue_size if request_queue_size is None else request_queue_size
    response_queue_size = queue_size if response_queue_size is None else response_queue_size
    if any(not isinstance(q, int) or isinstance(q, bool) or q <= 0
           for q in (request_queue_size, response_queue_size)):
        raise ValueError("native request/response queue sizes must be positive integers")
    if protocol_latency is None:
        protocol_latency = "15ns" if is_asic else "60ns"
    if any(isinstance(obj, BaseCPU) for obj in system.descendants()):
        raise ValueError("native fabric device context must not contain a CPU")
    if not isinstance(system.workload, StubWorkload):
        raise ValueError("native fabric device context must use StubWorkload, without a guest OS")
    for name in ("pc", "iobus", "THLink_native_memory"):
        if hasattr(system, name):
            raise ValueError(f"native Type-3 would replace existing system.{name}")

    backing_range = AddrRange(backend_base, size=capacity_bytes)
    system.mem_ranges = [backing_range]
    system.pc = Pc()
    system.iobus = IOXBar()
    system.pc.south_bridge.THLink_device = THLinkMemCtrl(
        pci_bus=0, pci_dev=6, pci_func=0,
        THLink_mem_range=backing_range,
        proto_proc_lat=protocol_latency,
        req_size=request_queue_size,
        rsp_size=response_queue_size,
    )
    controller = system.pc.south_bridge.THLink_device
    if media == "ddr":
        memory_type = DIMM_DDR5_4400 if is_asic else SingleChannelDDR4_3200
        system.THLink_native_memory = memory_type(size=f"{capacity_bytes}B")
        system.THLink_native_memory.set_memory_range([backing_range])
        controller.connectMemory(backing_range, system.THLink_native_memory)
        controllers = system.THLink_native_memory.get_memory_controllers()
        memories = [obj.dram for obj in controllers]
        media_objects = [controller.THLink_mem_bus, *controllers]
    else:
        system.THLink_native_memory = SimpleMemory(
            range=backing_range, latency=memory_latency, latency_var="0ns",
            bandwidth=memory_bandwidth,
        )
        controller.BAR0.size = f"{capacity_bytes}B"
        controller.mem_req_port = system.THLink_native_memory.port
        controllers = [system.THLink_native_memory]
        memories = [system.THLink_native_memory]
        media_objects = [system.THLink_native_memory]
    system.memories = memories

    # Excluding this DMA port also leaves THLink_rsp_port free for the adapter.
    # All ordinary PIO/PCI dependencies retain the original Pc.attachIO wiring.
    system.pc.attachIO(system.iobus, [controller.dma])
    controller.dma = system.iobus.cpu_side_ports
    system.system_port = system.iobus.cpu_side_ports
    adapter.request_latency = "0ns"
    adapter.response_latency = "0ns"
    adapter.require_THLink_response = True
    adapter.mem_side = controller.THLink_rsp_port

    metadata = {
        "backend": "simTHLink",
        "mode": "asic" if is_asic else "fpga",
        "is_asic": bool(is_asic),
        "media": media,
        "simple_memory_latency": str(memory_latency) if media == "simple" else None,
        "simple_memory_bandwidth": str(memory_bandwidth) if media == "simple" else None,
        "protocol_latency": str(protocol_latency),
        "queue_size": queue_size,
        "request_queue_size": request_queue_size,
        "response_queue_size": response_queue_size,
        "backend_base": backend_base,
        "capacity_bytes": capacity_bytes,
        "channel_count": len(controllers),
        "cpu_count": 0,
        "guest_os": False,
        "system_context_only": True,
        "THLink_bridge": False,
    }
    return NativeType3Backend(
        adapter, controller, controllers, memories, media_objects, metadata
    )
