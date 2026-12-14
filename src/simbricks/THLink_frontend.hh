#ifndef __SIMBRICKS_THLink_FRONTEND_HH__
#define __SIMBRICKS_THLink_FRONTEND_HH__

#include "dev/pci/device.hh"
#include "params/THLinkFabricFrontend.hh"

namespace gem5::simbricks::THLink
{

/** PCI discovery only; data accesses belong to THLinkHostAdapter. */
class Frontend : public PciDevice
{
  public:
    explicit Frontend(const THLinkFabricFrontendParams &p) : PciDevice(p) {}

    AddrRangeList getAddrRanges() const override { return {}; }
    Tick read(PacketPtr pkt) override;
    Tick write(PacketPtr pkt) override;
};

} // namespace gem5::simbricks::THLink

#endif
