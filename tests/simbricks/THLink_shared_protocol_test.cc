/* SPDX-License-Identifier: BSD-3-Clause */
#include <cassert>
#include <iostream>
#include "simbricks/THLink_pbr_wire.hh"

namespace p = gem5::simbricks::THLink::pbr;
using namespace gem5::simbricks::THLink;
int main()
{
    assert(p::CreditChannels == 6);
    p::Transaction read;
    read.hpa = 0x100001000ULL;
    read.tag = 65535;
    read.coherent = read.needExclusive = true;
    read.metaValue = 2;
    read.snoopType = 3;
    auto t = p::decode(p::encode(read));
    assert(t.coherent && t.needExclusive && t.metaValue == 2 && t.snoopType == 3);
    auto data = p::responseFor(read, p::Status::Success);
    assert(data.coherent && data.opcode == p::Opcode::MemData);
    auto cmp = data;
    cmp.opcode = p::Opcode::CmpE;
    assert(p::creditChannel(cmp) == 3 && p::isCompletion(cmp));
    assert(p::decode(p::encode(cmp)).opcode == p::Opcode::CmpE);

    p::Transaction probe;
    probe.format = p::Format::MLD;
    probe.opcode = p::Opcode::BISnp;
    probe.coherent = true;
    probe.biId = 15;
    probe.biTag = 4095;
    probe.hpa = 0x300001000ULL;
    assert(type(p::encode(probe)) == BISnoop);
    t = p::decode(p::encode(probe));
    assert(p::isBISnp(t) && t.biId == 15 && t.biTag == 4095 && !t.ldid);
    assert(p::creditChannel(t) == 4);
    probe.opcode = p::Opcode::BIRsp;
    probe.hpa = 0;
    assert(type(p::encode(probe)) == BIResponse);
    assert(p::creditChannel(p::decode(p::encode(probe))) == 5);

    probe.format = p::Format::PBR;
    probe.biId = 0;
    probe.spid = 0x10;
    probe.dpid = 0x40;
    t = p::decode(p::encode(probe));
    assert(t.spid == 0x10 && t.dpid == 0x40 && t.biTag == 4095);

    auto conflict = read;
    conflict.opcode = p::Opcode::BIConflict;
    conflict.needExclusive = false;
    conflict.metaValue = conflict.snoopType = 0;
    assert(p::isRequest(conflict) && p::creditChannel(conflict) == 1);
    auto ack = p::responseFor(conflict, p::Status::Success);
    ack.opcode = p::Opcode::BIConflictAck;
    assert(p::decode(p::encode(ack)).tag == read.tag);
    assert(p::creditChannel(ack) == 3);
    std::cout << "THLink SHARED PROTOCOL PASS\n";
}
