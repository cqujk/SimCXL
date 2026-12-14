/* SPDX-License-Identifier: BSD-3-Clause */
#include <cassert>
#include <iostream>
#include <tuple>
#include "simbricks/cxl_crossbar.hh"

namespace p = gem5::simbricks::cxl::pbr;
using Xbar = p::Crossbar;
using Event = std::tuple<uint64_t, char, uint64_t>;

p::Transaction
request(unsigned tag, p::Opcode op = p::Opcode::MemRd)
{
    p::Transaction t;
    t.tag = tag;
    t.opcode = op;
    if (op == p::Opcode::MemWrPtl)
        t.length = 8;
    if (p::hasData(t))
        t.byteEnable = p::byteMask(0, t.length);
    return t;
}

int
main()
{
    // Two disjoint transfers in parallel; one contends for the same input,
    // another for the same output. A partial write carries a separate BE mask.
    Xbar x(4, true, 16, 2);
    x.enqueue(0, 2, 1, request(1, p::Opcode::MemWr), 3);
    x.enqueue(1, 3, 1, request(2, p::Opcode::MemWrPtl), 3);
    x.enqueue(0, 3, 0, request(3), 4);
    x.enqueue(3, 2, 0, request(4), 4);
    std::vector<Event> events;
    for (uint64_t c = 0; c != Xbar::Never; ) {
        c = x.step(c, [&](auto &t) { events.emplace_back(c, 's', t.message.transaction); },
            [&](auto &t) {
                events.emplace_back(c, 'f', t.message.transaction);
                x.release(t.output, t.txClass);
            });
    }
    const std::vector<Event> expected = {
        {3,'s',1}, {3,'s',2}, {8,'f',1}, {8,'s',4},
        {9,'f',4}, {9,'f',2}, {9,'s',3}, {10,'f',3}};
    assert(events == expected && x.idle());
    assert(x.stats.beats == 13 && x.stats.peakParallel == 2);
    assert(x.stats.inputConflicts && x.stats.outputConflicts);
    // Retain a full egress slot to induce same-class head-of-line blocking.
    for (bool voq : {false, true}) {
        Xbar b(4, voq, 16, 1);
        std::vector<unsigned> granted;
        auto start = [&](auto &t) { granted.push_back(t.message.transaction); };
        auto finish = [](auto &) {};
        b.enqueue(0, 2, 0, request(1), 0);
        assert(b.step(0, start, finish) == 1);
        b.enqueue(1, 2, 0, request(2), 1);
        b.enqueue(1, 3, 0, request(3), 1);
        auto next = b.step(1, start, finish);
        assert(b.bufferedAt(2, 0) == 1 && b.stats.bufferBlocks);
        if (voq) {
            assert(next == 2 && granted.back() == 3);
            next = b.step(2, start, finish);
        } else {
            assert(granted.size() == 1);
        }
        assert(next == Xbar::Never && !b.idle());
        b.release(2, 0);
        for (uint64_t c = 4; c != Xbar::Never; )
            c = b.step(c, start, finish);
        assert(granted == (voq ? std::vector<unsigned>{1,3,2} :
                                 std::vector<unsigned>{1,2,3}));
        b.release(2, 0);
        b.release(3, 0);
        assert(b.idle());
    }
    // A locally rejected read consumes a different outgoing class.
    Xbar e(1, true, 128, 1);
    auto error = p::responseFor(request(7), p::Status::DecodeError);
    e.enqueue(0, 0, 0, error, 0);
    auto noop = [](auto &) {};
    e.step(0, noop, noop);
    e.step(1, noop, [&](auto &t) {
        assert(t.rxClass == 0 && t.txClass == p::creditChannel(error));
        e.release(t.output, t.txClass);
    });
    assert(e.idle());
    std::cout << "CXL crossbar timing, matching, HOL and credits PASS\n";
}
