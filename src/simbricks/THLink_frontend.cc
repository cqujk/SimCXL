#include "simbricks/THLink_frontend.hh"

#include "base/logging.hh"

namespace gem5::simbricks::THLink
{

Tick
Frontend::read(PacketPtr)
{
    panic("THLinkFabricFrontend has no PIO data aperture; "
          "use the E820 remote THLink NUMA window");
}

Tick
Frontend::write(PacketPtr)
{
    panic("THLinkFabricFrontend has no PIO data aperture; "
          "use the E820 remote THLink NUMA window");
}

} // namespace gem5::simbricks::THLink
