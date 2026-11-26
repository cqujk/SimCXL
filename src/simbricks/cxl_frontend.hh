#ifndef __SIMBRICKS_CXL_FRONTEND_HH__
#define __SIMBRICKS_CXL_FRONTEND_HH__

#include "dev/pci/device.hh"
#include "params/CXLFabricFrontend.hh"

namespace gem5::simbricks::cxl
{

/** PCI discovery only; data accesses belong to CXLHostAdapter. */
class Frontend : public PciDevice
{
  public:
    explicit Frontend(const CXLFabricFrontendParams &p) : PciDevice(p) {}

    AddrRangeList getAddrRanges() const override { return {}; }
    Tick read(PacketPtr pkt) override;
    Tick write(PacketPtr pkt) override;
};

} // namespace gem5::simbricks::cxl

#endif
