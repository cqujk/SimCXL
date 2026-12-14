from m5.params import *
from m5.objects.PciDevice import *
from m5.objects.XBar import THLinkMemBar


class THLinkMemCtrl(PciDevice):
    type = 'THLinkMemCtrl'
    cxx_header = "dev/x86/THLink_mem_ctrl.hh"
    cxx_class = 'gem5::THLinkMemCtrl'

    THLink_rsp_port = ResponsePort(
        "This port sends responses to and receives requests from the Host"
    )
    mem_req_port = RequestPort(
        "This port sends requests to and receives responses from the back-end memory media"
    )

    rsp_size = Param.Unsigned(48, "The number of responses to buffer")
    req_size = Param.Unsigned(48, "The number of requests to buffer")
    
    proto_proc_lat = Param.Latency("15ns", "Latency of the THLink controller processing THLink.mem sub-protocol packets")
    THLink_mem_range = Param.AddrRange("2GB", "THLink expander memory range that can be identified as system memory")

    VendorID = 0x8086
    DeviceID = 0X7890
    Command = 0x0
    Status = 0x280
    Revision = 0x0
    ClassCode = 0x05
    SubClassCode = 0x00
    ProgIF = 0x00
    InterruptLine = 0x1f
    InterruptPin = 0x01

    # Primary
    BAR0 = PciMemBar(size='2GB')
    BAR1 = PciMemUpperBar()
    BAR2 = PciMemBar(size="2MiB")
    BAR3 = PciMemUpperBar()
    BAR4 = PciMemBar(size="512KiB")
    BAR5 = PciMemUpperBar()

    def connectMemory(self, THLink_mem_range, THLink_memory):
        self.THLink_mem_range = THLink_mem_range
        self.BAR0.size = THLink_memory.get_size_str()
        self.THLink_mem_bus = THLinkMemBar()
        self.THLink_mem_bus.cpu_side_ports = self.mem_req_port
        for _, port in THLink_memory.get_mem_ports():
            self.THLink_mem_bus.mem_side_ports = port

    def configTHLink(self, proc_lat, queue_size):
        self.proto_proc_lat = proc_lat
        self.rsp_size = queue_size
        self.req_size = queue_size

class THLinkType1Accel(PciDevice):
    type = 'THLinkType1Accel'
    cxx_header = "dev/x86/THLink_type1_accel.hh"
    cxx_class = 'gem5::THLinkType1Accel'
    dcache_port = RequestPort("Data Port")
    icache_port = RequestPort("Intr Port")
    cacheline_size = Param.Int(64, "Device cache line size ")
    lsu_mode = Param.Int(1, "1 for single-point access; 2 for sequential access; 3 for random access")
    lsu_num = Param.Int(1, "Number of LSU sending requests to the host")
    load_store = Param.Int(1, "1 for load; 2 for store")

    VendorID = 0x8086
    DeviceID = 0X7890
    Command = 0x0
    Status = 0x280
    Revision = 0x0
    ClassCode = 0x05
    SubClassCode = 0x00
    ProgIF = 0x00
    InterruptLine = 0x1f
    InterruptPin = 0x01

    # Primary
    BAR0 = PciMemBar(size='4MiB')
    BAR1 = PciMemUpperBar()

    def connectCachedPorts(self, in_ports):
        self.dcache_port = in_ports

    def configTHLink(self, lsu_mode, lsu_num, load_store):
        self.lsu_mode = lsu_mode
        self.lsu_num = lsu_num
        self.load_store = load_store


class THLinkType1RAOAccel(PciDevice):
    type = 'THLinkType1RAOAccel'
    cxx_header = "dev/x86/THLink_type1_rao_accel.hh"
    cxx_class = 'gem5::THLinkType1RAOAccel'
    dcache_port = RequestPort("Data Port")
    icache_port = RequestPort("Instr Port")
    cacheline_size = Param.Int(64, "Device cache line size")
    max_ops = Param.Int(4096, "Maximum number of trace entries")
    compute_latency = Param.Latency(
        "15ns", "Compute/control latency before a mutating RAO write"
    )

    VendorID = 0x8086
    DeviceID = 0x7890
    Command = 0x0
    Status = 0x280
    Revision = 0x0
    ClassCode = 0x05
    SubClassCode = 0x00
    ProgIF = 0x00
    InterruptLine = 0x1f
    InterruptPin = 0x01

    BAR0 = PciMemBar(size='4MiB')
    BAR1 = PciMemUpperBar()

    def connectCachedPorts(self, in_ports):
        self.dcache_port = in_ports

class THLinkType2Accel(PciDevice):
    type = 'THLinkType2Accel'
    cxx_header = "dev/x86/THLink_type2_accel.hh"
    cxx_class = 'gem5::THLinkType2Accel'
    dcache_port = RequestPort("Data Port")
    icache_port = RequestPort("Intr Port")
    cacheline_size = Param.Int(64, "Device cache line size ")
    acceptance_atomic_gap = Param.Cycles(
        1, "Minimum device cycles between completed acceptance atomics"
    )
    THLink_rsp_port = ResponsePort(
        "This port sends responses to and receives requests from the Host"
    )
    mem_req_port = RequestPort(
        "This port sends requests to and receives responses from the back-end memory media"
    )
    rsp_size = Param.Unsigned(48, "The number of responses to buffer")
    req_size = Param.Unsigned(48, "The number of requests to buffer")
    proto_proc_lat = Param.Latency("15ns", "Latency of the THLink controller processing THLink.mem sub-protocol packets")
    THLink_mem_range = Param.AddrRange("2GB", "THLink expander memory range that can be identified as system memory")
    lsu_mode = Param.Int(1, "1 for single-point access; 2 for sequential access; 3 for random access")
    lsu_num = Param.Int(1, "Number of LSU sending requests to the host")
    load_store = Param.Int(1, "1 for load; 2 for store")

    VendorID = 0x8086
    DeviceID = 0X7890
    Command = 0x0
    Status = 0x280
    Revision = 0x0
    ClassCode = 0x05
    SubClassCode = 0x00
    ProgIF = 0x00
    InterruptLine = 0x1f
    InterruptPin = 0x01

    # Primary
    BAR0 = PciMemBar(size='2GB')
    BAR1 = PciMemUpperBar()
    BAR2 = PciMemBar(size="2MiB")
    BAR3 = PciMemUpperBar()
    BAR4 = PciMemBar(size="512KiB")
    BAR5 = PciMemUpperBar()

    def connectCachedPorts(self, in_ports):
        self.dcache_port = in_ports

    def connectMemory(self, THLink_mem_range, THLink_memory):
        self.THLink_mem_range = THLink_mem_range
        self.BAR0.size = THLink_memory.get_size_str()
        self.THLink_mem_bus = THLinkMemBar()
        self.THLink_mem_bus.cpu_side_ports = self.mem_req_port
        for _, port in THLink_memory.get_mem_ports():
            self.THLink_mem_bus.mem_side_ports = port

    def configTHLink(self, proc_lat, queue_size, lsu_mode, lsu_num, load_store):
        self.proto_proc_lat = proc_lat
        self.rsp_size = queue_size
        self.req_size = queue_size
        self.lsu_mode = lsu_mode
        self.lsu_num = lsu_num
        self.load_store = load_store
