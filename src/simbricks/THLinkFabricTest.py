"""Deterministic timing traffic source for the THLink fabric integration test."""

from m5.params import Param, RequestPort, VectorParam
from m5.proxy import Parent
from m5.SimObject import PyBindMethod, SimObject


class SimBricksTHLinkFabricTest(SimObject):
    type = "SimBricksTHLinkFabricTest"
    cxx_class = "gem5::simbricks::THLink::FabricTest"
    cxx_header = "simbricks/THLink_test.hh"
    cxx_exports = [PyBindMethod("result")]

    system = Param.System(Parent.any, "System owning the requestor ID")
    port = RequestPort("Port directly connected to a THLinkHostAdapter")
    host_id = Param.Unsigned(0, "Host-specific reference-data pattern")
    base_address = Param.Addr(0x100000000, "Identical HPA window in each host")
    window_size = Param.MemorySize("16MiB", "Host-visible address-window size")
    transactions = Param.Unsigned(16, "Writes, then checked reads, per host")
    boundary_offset = Param.Addr(0, "Optional internal HDM boundary to exercise")
    access_size = Param.Unsigned(64, "Contiguous access bytes within one cacheline")
    first_request = Param.Latency("100ns", "Initial read injection time")
    burst_start = Param.Latency("500ns", "Start of the outstanding write burst")
    request_interval = Param.Latency("0ps", "Intended issue interval in write/read phases; zero is a burst")
    read_start = Param.Latency("0ps", "Fixed read phase start relative to startup; zero waits for writes")
    destination_order = Param.String("legacy", "legacy/alternating/grouped order across two HDM windows")
    target_window_bases = VectorParam.Addr([], "Round-robin source: base of each statically configured HDM window")
    expected_first_response = Param.Latency("0ps", "Exact first response time; zero disables")
    require_retry = Param.Bool(False, "Require at least one rejected timing request")
    response_stall = Param.Latency("7ns", "Reject the first write response for this duration")
    pause_wall_ms = Param.Unsigned(0, "Wall-clock pause after the first send")
