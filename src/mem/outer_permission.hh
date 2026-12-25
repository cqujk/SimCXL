/* SPDX-License-Identifier: BSD-3-Clause */
#ifndef __MEM_OUTER_PERMISSION_HH__
#define __MEM_OUTER_PERMISSION_HH__

#include <map>
#include "base/types.hh"

namespace gem5
{
class System;

// A synchronous policy hook, not a second directory. Only the owning
// adapter knows the shared ranges and their current per-host permissions.
class OuterPermission
{
    using Registry = std::multimap<const System *, const OuterPermission *>;
    static Registry &registry() { static Registry entries; return entries; }
    Registry::iterator registration;
  protected:
    explicit OuterPermission(const System *system)
        : registration(registry().emplace(system, this)) {}
    virtual ~OuterPermission() { registry().erase(registration); }
    virtual bool requiresGrant(Addr) const = 0;
  public:
    static bool needsGrant(const System *system, Addr addr)
    {
        auto [it, end] = registry().equal_range(system);
        for (; it != end; ++it)
            if (it->second->requiresGrant(addr)) return true;
        return false;
    }
};
} // namespace gem5
#endif
