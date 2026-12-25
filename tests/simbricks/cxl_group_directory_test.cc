// SPDX-License-Identifier: BSD-3-Clause
#include "simbricks/cxl_group_directory.hh"

#include <cassert>
#include <iostream>

using gem5::simbricks::cxl::GroupDirectoryLine;

int main()
{
    GroupDirectoryLine line;
    for (unsigned i = 0; i < 4; ++i)
        line.grant(i / 2, i, false, false);
    auto p = line.plan(0, 0, true, true);
    assert(!p.local && p.localBIs == std::set<uint16_t>{1});
    assert(p.remoteBIs.size() == 1);
    assert(p.remoteBIs.at(1) == (std::set<uint16_t>{2, 3}));
    line.release(0, 1);
    line.release(1, 3);
    try {
        line.grant(0, 0, true, false);
        return 1; // one reader in the other group is still live
    } catch (const std::logic_error &) {}
    line.release(1, 2);
    line.grant(0, 0, true, false);
    assert(line.owns(0, 0));

    // B reads after A writes. A can supply dirty data and then acknowledge.
    p = line.plan(0, 1, false, true);
    assert(p.local && p.retainX && p.localBIs == std::set<uint16_t>{0});
    line.release(0, 0);
    line.release(0, 0);
    line.grant(0, 1, false, p.retainX);
    line.grant(0, 0, false, true);
    assert(!line.owns(0, 0) && !line.owns(0, 1));
    assert(line.localHit(0, true, true) && !line.localHit(0, true, false));
    assert(line.plan(0, 1, true, true).localBIs == std::set<uint16_t>{0});
    p = line.plan(1, 2, false, true);
    assert(!p.local && p.remoteBIs.at(0) == (std::set<uint16_t>{0, 1}));
    line.release(0, 0);
    line.release(0, 1);
    assert(!line.localHit(0, true, true));
    line.grant(1, 2, false, false);
    assert(!line.localHit(1, true, true));
    std::cout << "GROUP_DIRECTORY_PASS\n";
}
