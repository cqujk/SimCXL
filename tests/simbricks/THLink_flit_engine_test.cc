/* SPDX-License-Identifier: BSD-3-Clause */
#include <algorithm>
#include <cassert>
#include <iostream>
#include <map>
#include <random>
#include <stdexcept>
#include <vector>
#include "simbricks/THLink_flit_engine.hh"

namespace pbr = gem5::simbricks::THLink::pbr;
namespace sl = pbr::slot;

pbr::Transaction message(unsigned tag, pbr::Channel channel,
                         pbr::Format format = pbr::Format::Host,
                         bool partial = false)
{
    pbr::Transaction t;
    t.tag = tag;
    t.format = format;
    t.hpa = uint64_t(tag) * 64;
    if (format == pbr::Format::PBR) {
        t.spid = 12;
        t.dpid = 25;
    }
    switch (channel) {
      case pbr::Channel::Req: t.opcode = pbr::Opcode::MemRd; break;
      case pbr::Channel::RwD:
        t.opcode = partial ? pbr::Opcode::MemWrPtl : pbr::Opcode::MemWr;
        t.length = partial ? 8 : 64;
        t.byteEnable = partial ? 0xff : ~uint64_t(0);
        break;
      case pbr::Channel::DRS:
        t.opcode = pbr::Opcode::MemData;
        t.hpa = 0;
        t.spid = 0;
        break;
      case pbr::Channel::NDR:
        t.opcode = pbr::Opcode::Cmp;
        t.hpa = 0;
        t.spid = 0;
        break;
      case pbr::Channel::BISnp:
        t.opcode = pbr::Opcode::BISnp;
        t.coherent = true;
        t.biTag = tag % 4096;
        break;
      case pbr::Channel::BIRsp:
        t.opcode = pbr::Opcode::BIRsp;
        t.coherent = true;
        t.biTag = tag % 4096;
        t.hpa = 0;
        break;
    }
    if (pbr::hasData(t))
        for (unsigned b = 0; b < 64; ++b)
            t.data[b] = (tag * 71 + b * 29) & 255;
    pbr::validate(t);
    return t;
}

void equal(const pbr::Transaction &a, const pbr::Transaction &b)
{
    assert(a.tag == b.tag && a.hpa == b.hpa && a.byteEnable == b.byteEnable);
    assert(a.opcode == b.opcode && a.format == b.format);
    assert(a.spid == b.spid && a.dpid == b.dpid && a.ldid == b.ldid);
    assert(a.data == b.data && a.length == b.length);
    assert(a.coherent == b.coherent && a.needExclusive == b.needExclusive);
    assert(a.metaValue == b.metaValue && a.snoopType == b.snoopType);
    assert(a.biId == b.biId && a.biTag == b.biTag && a.status == b.status);
}

unsigned roundtrip(std::vector<pbr::Transaction> input,
                   sl::Policy policy = sl::Policy::Fifo,
                   bool rollover = true)
{
    std::map<uint64_t, pbr::Transaction> expected;
    for (const auto &t : input)
        assert(expected.emplace(t.tag, t).second);
    sl::Packer packer;
    sl::Decoder decoder;
    unsigned flits = 0;
    while (!input.empty() || packer.hasPending()) {
        auto encoded = packer.preview(input, policy, rollover);
        assert(encoded.flit.occupied);
        packer.commit(encoded);
        for (const auto &t : decoder.consume(encoded.flit)) {
            auto found = expected.find(t.tag);
            assert(found != expected.end());
            equal(found->second, t);
            expected.erase(found);
        }
        std::sort(encoded.consumed.rbegin(), encoded.consumed.rend());
        for (size_t i : encoded.consumed)
            input.erase(input.begin() + i);
        assert(++flits < 10000);
    }
    assert(decoder.idle() && expected.empty());
    return flits;
}

template<class Fn> void rejects(Fn fn)
{
    bool caught = false;
    try { fn(); } catch (const std::invalid_argument &) { caught = true; }
    assert(caught);
}

int main()
{
    // Explicit normative full-write layout: H14 DDDD G14 DDDD G14 DDDD.
    std::vector<pbr::Transaction> full;
    for (unsigned i = 0; i < 3; ++i)
        full.push_back(message(i, pbr::Channel::RwD));
    sl::Packer packer;
    auto f = packer.preview(full);
    assert(f.flit.headerSlots == 3 && f.flit.dataSlots == 12);
    assert(f.flit.slots[0].kind == sl::Kind::Header);
    assert(f.flit.slots[5].kind == sl::Kind::Header);
    assert(f.flit.slots[10].kind == sl::Kind::Header);
    assert(roundtrip(full) == 1);

    std::vector<pbr::Transaction> reqs;
    for (unsigned i = 0; i < 8; ++i)
        reqs.push_back(message(i, pbr::Channel::Req));
    auto reqFlit = packer.preview(reqs);
    assert(reqFlit.consumed.size() == 8 && reqFlit.full);
    assert(reqFlit.flit.occupied == 8); // rolling limits, not slot exhaustion
    auto partialCapacity = packer.preview(std::vector<pbr::Transaction>{full[0]});
    assert(!partialCapacity.full);

    // Data first nibbles often look like legal SlotFmt. The decoder must
    // consume them as raw payload whenever the implicit state says DATA.
    for (unsigned i = 0; i < 3; ++i)
        for (unsigned b = 0; b < 64; ++b)
            full[i].data[b] = (b % 3 == 0 ? 4 : b % 3 == 1 ? 14 : 15);
    assert(roundtrip(full) == 1);

    // Finite-burst oracles follow separate periodic layouts, not decode.
    for (unsigned n = 1; n <= 200; ++n) {
        std::vector<pbr::Transaction> writes, partial;
        for (unsigned i = 0; i < n; ++i) {
            writes.push_back(message(i, pbr::Channel::RwD));
            partial.push_back(message(i, pbr::Channel::RwD,
                                      pbr::Format::Host, true));
        }
        assert(roundtrip(writes) == (n + 2) / 3);
        assert(roundtrip(partial) == (6 * n + 14) / 15);
        assert(roundtrip(partial, sl::Policy::Fifo, false) == (n + 1) / 2);
    }

    // Every supported channel, both HBR and PBR, mixing data, BE and many
    // small headers with rollover and the cross-FLIT DA rate constraint.
    std::mt19937 rng(9471);
    for (auto fmt : {pbr::Format::Host, pbr::Format::MLD, pbr::Format::PBR}) {
        for (unsigned seed = 0; seed < 30; ++seed) {
            std::vector<pbr::Transaction> mixed;
            for (unsigned i = 0; i < 217; ++i)
                mixed.push_back(message(i, static_cast<pbr::Channel>(rng()%6),
                                        fmt, rng()%2));
            for (auto policy : {sl::Policy::Fifo, sl::Policy::SlotAware,
                                sl::Policy::Critical}) {
                roundtrip(mixed, policy);
                roundtrip(mixed, policy, false);
            }
        }
    }

    // Independent decoder rejection: cannot hide payload/BE in a header,
    // insert a header where implicit DATA is required, or exceed the
    // rolling message rate even when the slot itself has header capacity.
    auto bad = f.flit;
    bad.slots[0].headers[0].data[0] = 1;
    rejects([&] { sl::Decoder d; d.consume(bad); });
    bad = f.flit;
    bad.slots[1] = bad.slots[0];
    rejects([&] { sl::Decoder d; d.consume(bad); });
    sl::Flit tooMany;
    for (unsigned i = 0; i < 8; ++i) {
        tooMany.slots[i].kind = sl::Kind::Header;
        tooMany.slots[i].format = 4;
        tooMany.slots[i].headers.push_back(message(i, pbr::Channel::Req));
    }
    rejects([&] { sl::Decoder d; d.consume(tooMany); });
    // DA spans FLIT boundaries: three BIRsp headers in group D leave no
    // BIRsp budget for group A of the following FLIT.
    sl::Flit tail, nextHead;
    tail.slots[12].kind = sl::Kind::Header;
    tail.slots[12].format = 5;
    for (unsigned i = 0; i < 3; ++i)
        tail.slots[12].headers.push_back(message(i, pbr::Channel::BIRsp));
    nextHead.slots[0].kind = sl::Kind::Header;
    nextHead.slots[0].format = 5;
    nextHead.slots[0].headers.push_back(message(3, pbr::Channel::BIRsp));
    rejects([&] { sl::Decoder d; d.consume(tail); d.consume(nextHead); });
    sl::Flit wrongEmpty;
    wrongEmpty.slots[0].format = 14;
    rejects([&] { sl::Decoder d; d.consume(wrongEmpty); });
    packer.commit(f);
    rejects([&] { packer.commit(f); });

    // HBR G15 can carry three headers while H15 carries two, but each
    // data body still occupies four G slots; this must drain across FLITs.
    std::vector<pbr::Transaction> reads;
    for (unsigned i = 0; i < 31; ++i)
        reads.push_back(message(i, pbr::Channel::DRS));
    roundtrip(reads);
    std::cout << "THLink semantic FLIT engine: all layout, roundtrip, rollover, "
                 "rolling-rate and rejection checks passed\n";
}
