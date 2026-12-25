/* SPDX-License-Identifier: BSD-3-Clause */
#include <cassert>
#include <iostream>
#include <set>
#include "simbricks/cxl_cell_crossbar.hh"

using namespace gem5::simbricks::cxl::pbr;

int main()
{
    // Three partial writes: the third crosses the FLIT boundary. Hold back
    // FLIT 1 until the fabric is idle for lack of outstanding payload.
    std::vector<Transaction> writes(3);
    for (unsigned i = 0; i < writes.size(); ++i) {
        auto &w = writes[i];
        w.tag = i;
        w.hpa = 64*i + 8;
        w.length = 8;
        w.opcode = Opcode::MemWrPtl;
        w.byteEnable = 0xff00;
        for (unsigned n = 0; n < 64; ++n) w.data[n] = i*64+n;
    }
    slot::Packer packer;
    slot::Decoder decoder;
    CellCrossbar x(3,1,3);
    unsigned completed = 0;
    auto feed = [&](const slot::Flit &flit, uint64_t cycle) {
        std::vector<slot::Cell> stream;
        decoder.consume(flit,&stream);
        for (const auto &c : stream) {
            if (!c.index) x.header(0,2,1,c.context,c.header,6,cycle);
            else x.data(0,c.context,c.index,c.raw.data(),cycle);
        }
    };
    auto finish = [&](const auto &t) {
        const auto &w = writes.at(completed++);
        assert(t.message.tag == w.tag && t.message.data == w.data);
        assert(t.message.byteEnable == w.byteEnable);
        x.release(t.output,t.txClass);
    };
    auto nop = [](const auto &, unsigned) {};
    auto head = packer.preview(writes);
    packer.commit(head);
    feed(head.flit,0);
    uint64_t c = 0;
    while (c != x.Never) { assert(c < 20); c = x.step(c,nop,finish); }
    assert(x.stats.earlyHeaders == 1 && x.stats.beats == 15);
    assert(completed == 2 && !x.idle() && !decoder.idle());
    auto tail = packer.preview({});
    feed(tail.flit,25);
    c = 25;
    while (c != x.Never) { assert(c < 35); c = x.step(c,nop,finish); }
    assert(completed == 3 && x.idle() && decoder.idle() && x.stats.beats == 18);

    // Same tag AND same local context on two links. RR interleaves their
    // beats at one destination, preserving index order and payload identity.
    CellCrossbar rr(3,2,2);
    Transaction d;
    d.opcode = Opcode::MemData;
    for (unsigned i : {0u,1u}) {
        rr.header(i,2,2,1,d,5,0);
        for (unsigned n = 1; n <= 4; ++n)
            rr.data(i,1,n,writes[i].data.data()+16*(n-1),0);
    }
    unsigned k = 0;
    for (c = 0; c <= 10; ++c) {
        rr.step(c,[&](const auto &t, unsigned index) {
            assert(t.input == k%2 && index == k/2);
            ++k;
        },[&](const auto &t) {
            assert(t.message.data == writes[t.input].data);
            rr.release(t.output,t.txClass);
        });
    }
    assert(k == 10 && rr.idle());

    // Saturated output must not block a second VOQ. Simultaneous output
    // grants to the same input are mutually exclusive; disjoint pairs run.
    CellCrossbar voq(4,1,4);
    Transaction r;
    voq.header(0,2,0,1,r,1,0);
    voq.header(0,2,0,2,r,1,0);
    voq.header(0,3,0,3,r,1,0);
    voq.header(1,0,0,1,r,1,0);
    std::set<unsigned> inputs, outputs;
    auto observe = [&](const auto &t,unsigned) {
        assert(inputs.insert(t.input).second && outputs.insert(t.output).second);
    };
    auto hold = [](const auto &) {};
    voq.step(0,observe,hold);
    assert(outputs == std::set<unsigned>({0,2}));
    inputs.clear(); outputs.clear();
    voq.step(1,observe,hold);
    assert(outputs == std::set<unsigned>({3}));
    assert(voq.step(2,nop,hold) == voq.Never);
    for (unsigned o : {0u,2u,3u}) voq.release(o,0);
    voq.step(3,nop,hold);
    voq.step(4,nop,hold);
    voq.release(2,0);
    assert(voq.idle() && voq.stats.conflicts && voq.stats.blocked);
    std::cout << "cell-voq: early header, BE, RR, VOQ bypass, matching and drain passed\n";
}
