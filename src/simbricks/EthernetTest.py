"""Small deterministic Ethernet endpoint for SimBricks integration tests."""

from m5.objects.Ethernet import EtherInt
from m5.params import Param
from m5.SimObject import PyBindMethod, SimObject


class SimBricksEthernetTest(SimObject):
    type = "SimBricksEthernetTest"
    cxx_class = "gem5::simbricks::EthernetTest"
    cxx_header = "simbricks/ethernet_test.hh"
    cxx_exports = [PyBindMethod("result")]

    int0 = EtherInt("Interface connected to a SimBricks Ethernet adapter")
    role = Param.Unsigned("Endpoint role, either zero or one")
    link_latency = Param.Latency("Expected one-way link latency")
    pause_wall_ms = Param.Unsigned(0, "Real-time pause during simulation")
