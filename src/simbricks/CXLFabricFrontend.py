"""Local PCI discovery function for the remote CXL NUMA window.

The fixed host-physical memory window is served by CXLHostAdapter.  This
function intentionally advertises no PIO data range and owns no local RAM.
"""

from m5.objects.PciDevice import PciDevice, PciMemBar, PciMemUpperBar


class CXLFabricFrontend(PciDevice):
    type = "CXLFabricFrontend"
    cxx_class = "gem5::simbricks::cxl::Frontend"
    cxx_header = "simbricks/cxl_frontend.hh"

    VendorID = 0x8086
    DeviceID = 0x7890
    Status = 0x280
    ClassCode = 0x05
    SubClassCode = 0x00
    InterruptLine = 0x1F
    InterruptPin = 0x01
    BAR0 = PciMemBar(size="16MiB")
    BAR1 = PciMemUpperBar()
