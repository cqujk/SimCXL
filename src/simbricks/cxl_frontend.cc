#include "simbricks/cxl_frontend.hh"

#include "base/logging.hh"

namespace gem5::simbricks::cxl
{

Tick
Frontend::read(PacketPtr)
{
    panic("CXLFabricFrontend has no PIO data aperture; "
          "use the E820 remote CXL NUMA window");
}

Tick
Frontend::write(PacketPtr)
{
    panic("CXLFabricFrontend has no PIO data aperture; "
          "use the E820 remote CXL NUMA window");
}

} // namespace gem5::simbricks::cxl
