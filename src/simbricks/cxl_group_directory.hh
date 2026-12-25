// SPDX-License-Identifier: BSD-3-Clause
#ifndef __SIMBRICKS_CXL_GROUP_DIRECTORY_HH__
#define __SIMBRICKS_CXL_GROUP_DIRECTORY_HH__

#include <cstdint>
#include <map>
#include <set>
#include <stdexcept>

namespace gem5::simbricks::cxl
{

/** One backend line. A root X bound permits one child writer OR several
 * readers. Absence from children means no root permission. All operations
 * for this line serialize at the device; RwD can still retire during BI. */
class GroupDirectoryLine
{
  public:
    using Id = uint16_t;
    struct Plan {
        bool local = false;
        bool retainX = false;
        std::set<Id> localBIs;
        std::map<Id, std::set<Id>> remoteBIs;
    };

    bool owns(Id group, Id ld) const
    {
        auto it = children.find(group);
        return exclusiveGroup == group && it != children.end() &&
               it->second.writer == ld;
    }

    bool localHit(Id group, bool write, bool grouped) const
    {
        return grouped && children.count(group) && (!write || exclusiveGroup == group);
    }

    Plan plan(Id group, Id ld, bool write, bool grouped) const
    {
        Plan p;
        const auto mine = children.find(group);
        p.retainX = grouped && exclusiveGroup == group;
        p.local = localHit(group, write, grouped);
        if (mine != children.end() && (write || mine->second.writer >= 0)) {
            p.localBIs = mine->second.holders;
            if (write) p.localBIs.erase(ld);
        }
        // A group hit never consults other groups' member lists. On a miss
        // revoke incompatible root bounds, fanning out within each victim.
        if (!p.local && (write || exclusiveGroup >= 0)) {
            for (const auto &[other, child] : children) {
                if (other != group && (write || exclusiveGroup == other))
                    p.remoteBIs.emplace(other, child.holders);
            }
        }
        return p;
    }

    void release(Id group, Id ld)
    {
        auto it = children.find(group);
        if (it == children.end()) return; // dirty RwD may precede BIRsp
        auto &child = it->second;
        child.holders.erase(ld);
        if (child.writer == ld) child.writer = -1;
        if (child.holders.empty()) {
            children.erase(it);
            if (exclusiveGroup == group) exclusiveGroup = -1;
        }
    }

    void grant(Id group, Id ld, bool write, bool retainX)
    {
        const auto mine = children.find(group);
        const bool otherGroups = children.size() > (mine != children.end() ? 1u : 0u);
        if ((exclusiveGroup >= 0 && exclusiveGroup != group) ||
            ((write || retainX) && otherGroups)) {
            throw std::logic_error("conflicting root grant");
        }
        auto &child = children[group];
        if ((write && !child.holders.empty() &&
             (child.holders.size() != 1 || !child.holders.count(ld))) ||
            (!write && child.writer >= 0)) {
            throw std::logic_error("conflicting member grant");
        }
        child.holders.insert(ld);
        child.writer = write ? ld : -1;
        if (write || retainX) exclusiveGroup = group;
    }

  private:
    struct Members {
        std::set<Id> holders;
        int writer = -1;
    };
    std::map<Id, Members> children;
    int exclusiveGroup = -1;
};

} // namespace gem5::simbricks::cxl
#endif
