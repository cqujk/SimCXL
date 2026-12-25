"""Static pooled CXL 3.x data-plane models over SimBricks protocol v2.

Initialization represents an already configured fabric. This is not the
specification's no-FM Static Fabric Initialization mode, which excludes MLDs.
"""
from m5.params import *
from m5.proxy import Parent
from m5.SimObject import PyBindMethod, SimObject


class CXLPbrHostAdapter(SimObject):
    type = "CXLPbrHostAdapter"
    cxx_class = "gem5::simbricks::cxl::PbrHostAdapter"
    cxx_header = "simbricks/cxl_pbr_host.hh"
    cxx_exports = [PyBindMethod("result"), PyBindMethod("freeze"),
                   PyBindMethod("activateTransport"), PyBindMethod("relativeTick")]
    port = ResponsePort("Host timing accesses to statically decoded CXL memory")
    fm_socket = Param.String("", "Optional DCD management endpoint")
    socket = Param.String("SimBricks socket")
    shm_path = Param.String("", "Listener shared-memory path")
    listen = Param.Bool(False, "Listen instead of connecting")
    dc_mailbox = Param.Addr(0, "Reserved 4 KiB management page")
    system = Param.System(Parent.any, "Owning Classic coherence domain")
    permission_policy = Param.String("eager-x", "eager-x or shared-first for coherent windows")
    host_id = Param.Unsigned(0, "Statistics label; never used for fabric routing")
    host_pid = Param.Unsigned(0x10, "Configured Host Edge USP PID")
    base_address = Param.Addr(0x100000000, "Default HPA window base")
    size = Param.MemorySize("512MiB", "Default HPA window size")
    ranges = VectorParam.String([], "Optional HPA base,size rows")
    coherent_ranges = VectorParam.String([], "HDM-DB shared HPA base,size rows")
    defer_start = Param.Bool(False, "Start transport only after activateTransport at timing ROI")
    send_latency = Param.Latency("2ns", "Serialization of one semantic 256B flit")
    flit_mode = Param.String("legacy", "legacy per-message or packed Standard256B slots")
    flit_latency = Param.Latency("8ns", "Packed256B wire serialization duration")
    pack_timeout = Param.Latency("0ns", "Oldest message coalescing deadline")
    pack_policy = Param.String("fifo", "fifo/slot-aware/critical packing arbitration")
    rx_dispatch = Param.String("slot-order", "Host same-FLIT dispatch: slot-order/ndr-first/responses-first; preserve NDR FIFO")
    link_latency = Param.Latency("10ns", "One-way propagation latency")
    sync_interval = Param.Latency("10ns", "Conservative synchronization interval")
    queue_depth = Param.Unsigned(2, "Per-channel link receive/credit capacity")
    pending_limit = Param.Unsigned(0, "Host ordinary outstanding limit; 0 uses queue_depth. Writes may use an equal extra reserve")
    ring_entries = Param.Unsigned(128, "Ring entries per direction")
    sync = Param.Bool(True, "Conservative virtual-time synchronization")
    trace_path = Param.String("", "JSON-lines trace")
    stop_file = Param.String("", "File containing coordinated future stop tick")
    profile_transport = Param.Bool(False, "Measure host-side execution costs")
    fast_transport = Param.Bool(False, "Skip future input heads and redundant FLIT work")
    parallel_start = Param.Bool(False, "Rendezvous after all local listeners are ready")
    wall_timeout_ms = Param.Unsigned(30000, "Wall-clock transport timeout")


class CXLStaticPbrSwitch(SimObject):
    type = "CXLStaticPbrSwitch"
    cxx_class = "gem5::simbricks::cxl::StaticPbrSwitch"
    cxx_header = "simbricks/cxl_pbr_switch.hh"
    cxx_exports = [PyBindMethod("result")]
    partition_member = Param.Bool(False, "Group static switches on one event queue")
    sockets = VectorParam.String([], "Physical port sockets")
    listen = VectorParam.Bool([], "Listener flag per port")
    port_kinds = VectorParam.String([], "host/fabric/mld per physical port")
    port_pids = VectorParam.Unsigned([], "Host USP, FPort or Edge DSP PID")
    decoders = VectorParam.String([], "host_pid,base,size,target_pid")
    bindings = VectorParam.String([], "host_pid,local_fabric_pid")
    ld_mappings = VectorParam.String([], "port_index,host_pid,ld_id")
    routes = VectorParam.String([], "ingress_index,dpid,egress_index")
    route_latency = Param.Latency("10ns", "Address decode and forwarding latency")
    xbar_mode = Param.String("off", "off (old output model), fifo, voq or packed cell-voq")
    xbar_execution = Param.String("cycle", "Crossbar engine: cycle, event or sparse")
    xbar_cycle = Param.Latency("1ns", "Internal crossbar beat duration")
    xbar_bytes = Param.Unsigned(16, "Internal bytes transferred per beat")
    xbar_depth = Param.Unsigned(4, "Reserved + queued messages per output/class")
    send_latency = Param.Latency("2ns", "Serialization of one semantic 256B flit")
    flit_mode = Param.String("legacy", "legacy per-message or packed Standard256B slots")
    flit_latency = Param.Latency("8ns", "Packed256B wire serialization duration")
    pack_timeout = Param.Latency("0ns", "Oldest message coalescing deadline")
    pack_policy = Param.String("fifo", "fifo/slot-aware/critical packing arbitration")
    rx_dispatch = Param.String("slot-order", "Host same-FLIT dispatch: slot-order/ndr-first/responses-first; preserve NDR FIFO")
    link_latency = Param.Latency("10ns", "One-way propagation latency")
    sync_interval = Param.Latency("10ns", "Conservative synchronization interval")
    queue_depth = Param.Unsigned(2, "Capacity per ingress and message class")
    ring_entries = Param.Unsigned(128, "Ring entries per direction")
    sync = Param.Bool(True, "Conservative virtual-time synchronization")
    trace_path = Param.String("", "JSON-lines trace")
    stop_file = Param.String("", "File containing coordinated future stop tick")
    profile_transport = Param.Bool(False, "Measure host-side execution costs")
    fast_transport = Param.Bool(False, "Skip future input heads and redundant FLIT work")
    parallel_start = Param.Bool(False, "Rendezvous after all local listeners are ready")
    wall_timeout_ms = Param.Unsigned(30000, "Wall-clock transport timeout")


class CXLPooledMemoryDevice(SimObject):
    type = "CXLPooledMemoryDevice"
    cxx_class = "gem5::simbricks::cxl::PooledMemoryDevice"
    cxx_header = "simbricks/cxl_pbr_device.hh"
    cxx_exports = [PyBindMethod("result"), PyBindMethod("quiesceTransport")]
    system = Param.System(Parent.any, "System owning the backend requestor ID")
    mem_side = RequestPort("Shared native Type-3 controller backend")
    fm_socket = Param.String("", "Optional DCD management endpoint")
    socket = Param.String("SimBricks socket")
    shm_path = Param.String("", "Listener shared-memory path")
    listen = Param.Bool(True, "Listen instead of connecting")
    backend_base = Param.Addr(0, "Native backend address-range base")
    capacity = Param.MemorySize("512MiB", "Total physical device capacity")
    ld_decoders = VectorParam.String([], "ld_id,hpa_base,size,dpa_skip,backing_base")
    coherent_ranges = VectorParam.String([], "HDM-DB rows: ld_id,hpa_base,size")
    coherence_groups = VectorParam.Unsigned([], "One 16-bit LD mask per directory group; empty = flat")
    root_lookup_latency = Param.Latency("0ps", "Optional global directory lookup penalty")
    shared_backing = Param.Bool(False, "Explicitly permit identical coherent LD backing spans")
    require_cxl_response = Param.Bool(True, "Check native S2M response markers")
    request_latency = Param.Latency("0ns", "Additional endpoint request delay")
    response_latency = Param.Latency("0ns", "Additional endpoint response delay")
    send_latency = Param.Latency("2ns", "Serialization of one semantic 256B flit")
    flit_mode = Param.String("legacy", "legacy per-message or packed Standard256B slots")
    flit_latency = Param.Latency("8ns", "Packed256B wire serialization duration")
    pack_timeout = Param.Latency("0ns", "Oldest message coalescing deadline")
    pack_policy = Param.String("fifo", "fifo/slot-aware/critical packing arbitration")
    rx_dispatch = Param.String("slot-order", "Host same-FLIT dispatch: slot-order/ndr-first/responses-first; preserve NDR FIFO")
    link_latency = Param.Latency("10ns", "One-way propagation latency")
    sync_interval = Param.Latency("10ns", "Conservative synchronization interval")
    queue_depth = Param.Unsigned(2, "Capacity per request message class")
    ring_entries = Param.Unsigned(128, "Ring entries per direction")
    sync = Param.Bool(True, "Conservative virtual-time synchronization")
    trace_path = Param.String("", "JSON-lines trace")
    stop_file = Param.String("", "File containing coordinated future stop tick")
    profile_transport = Param.Bool(False, "Measure host-side execution costs")
    fast_transport = Param.Bool(False, "Skip future input heads and redundant FLIT work")
    parallel_start = Param.Bool(False, "Rendezvous after all local listeners are ready")
    wall_timeout_ms = Param.Unsigned(30000, "Wall-clock transport timeout")
