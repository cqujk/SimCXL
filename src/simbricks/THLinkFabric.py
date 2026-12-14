"""Partitioned THLink.mem fabric carried over timestamped SimBricks links."""

from m5.params import *
from m5.proxy import Parent
from m5.SimObject import PyBindMethod, SimObject


class THLinkHostAdapter(SimObject):
    type = "THLinkHostAdapter"
    cxx_class = "gem5::simbricks::THLink::HostAdapter"
    cxx_header = "simbricks/THLink_models.hh"
    cxx_exports = [PyBindMethod("result"), PyBindMethod("freeze")]

    port = ResponsePort("Host CPU/cache access to the remote THLink window")
    socket = Param.String("SimBricks Unix-domain socket")
    shm_path = Param.String("", "Listener shared-memory path")
    listen = Param.Bool(False, "Listen instead of connecting")
    host_id = Param.Unsigned(0, "Static host partition identifier")
    base_address = Param.Addr(0x100000000, "Host physical window base")
    size = Param.MemorySize("16MiB", "Host physical window size")
    send_latency = Param.Latency("10ns", "Output message serialization time")
    link_latency = Param.Latency("10ns", "One-way transport latency")
    sync_interval = Param.Latency("10ns", "Conservative synchronization interval")
    queue_depth = Param.Unsigned(8, "Maximum local outstanding transactions")
    ring_entries = Param.Unsigned(64, "Transport ring entries per direction")
    sync = Param.Bool(True, "Enable conservative virtual-time synchronization")
    trace_path = Param.String("", "JSON-lines event trace path")
    stop_file = Param.String("", "Stop simulation when this file appears")
    wall_timeout_ms = Param.Unsigned(30000, "Wall-clock wait timeout")


class THLinkSwitch(SimObject):
    type = "THLinkSwitch"
    cxx_class = "gem5::simbricks::THLink::Switch"
    cxx_header = "simbricks/THLink_models.hh"
    cxx_exports = [PyBindMethod("result")]

    upstream_sockets = VectorParam.String([], "Listening sockets, indexed by host ID")
    downstream_socket = Param.String("Socket of the downstream memory device")
    host_count = Param.Unsigned(2, "Number of statically bound host partitions")
    window_base = Param.Addr(0x100000000, "Host physical window base")
    window_size = Param.MemorySize("16MiB", "Window size per host")
    route_latency = Param.Latency("10ns", "Input decoding and routing delay")
    send_latency = Param.Latency("10ns", "Per-output message serialization time")
    link_latency = Param.Latency("10ns", "One-way transport latency")
    sync_interval = Param.Latency("10ns", "Conservative synchronization interval")
    queue_depth = Param.Unsigned(8, "Input capacity per link")
    ring_entries = Param.Unsigned(64, "Transport ring entries per direction")
    sync = Param.Bool(True, "Enable conservative virtual-time synchronization")
    trace_path = Param.String("", "JSON-lines event trace path")
    stop_file = Param.String("", "Stop simulation when this file appears")
    wall_timeout_ms = Param.Unsigned(30000, "Wall-clock wait timeout")


class THLinkMemoryDevice(SimObject):
    type = "THLinkMemoryDevice"
    cxx_class = "gem5::simbricks::THLink::MemoryDevice"
    cxx_header = "simbricks/THLink_models.hh"
    cxx_exports = [PyBindMethod("result"), PyBindMethod("quiesceTransport")]

    system = Param.System(Parent.any, "System owning the backend requestor ID")
    mem_side = RequestPort("Local timing-memory backend")
    socket = Param.String("SimBricks Unix-domain socket")
    shm_path = Param.String("", "Listener shared-memory path")
    listen = Param.Bool(True, "Listen instead of connecting")
    backend_base = Param.Addr(0, "Device physical backing-memory base")
    window_base = Param.Addr(0x100000000, "Host physical window base")
    size_per_host = Param.MemorySize("16MiB", "Statically isolated capacity per host")
    host_count = Param.Unsigned(2, "Number of static host partitions")
    request_latency = Param.Latency("15ns", "Device request-processing delay")
    response_latency = Param.Latency("15ns", "Device response-processing delay")
    require_THLink_response = Param.Bool(
        False, "Require the backend to return the matching THLink S2M response marker"
    )
    send_latency = Param.Latency("10ns", "Output message serialization time")
    link_latency = Param.Latency("10ns", "One-way transport latency")
    sync_interval = Param.Latency("10ns", "Conservative synchronization interval")
    queue_depth = Param.Unsigned(8, "Maximum accepted requests")
    ring_entries = Param.Unsigned(64, "Transport ring entries per direction")
    sync = Param.Bool(True, "Enable conservative virtual-time synchronization")
    trace_path = Param.String("", "JSON-lines event trace path")
    stop_file = Param.String("", "Stop simulation when this file appears")
    wall_timeout_ms = Param.Unsigned(30000, "Wall-clock wait timeout")
