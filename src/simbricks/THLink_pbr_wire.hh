/* SPDX-License-Identifier: BSD-3-Clause */
#ifndef __SIMBRICKS_THLink_PBR_WIRE_HH__
#define __SIMBRICKS_THLink_PBR_WIRE_HH__

#include <algorithm>
#include "simbricks/THLink_pbr_protocol.hh"
#include "simbricks/THLink_transport_message.hh"

namespace gem5::simbricks::THLink::pbr
{

// Protocol-v3 reinterpretation of the existing 128B SimBricks envelope.
// host is a packed SPID/DPID pair, not an out-of-band global host identifier.
// context contains LD-ID/opcode/channel; sequence carries byte enables.
inline Message encode(const Transaction &t)
{
    validate(t);
    Message m{};
    m.transaction = t.tag;
    m.address = t.hpa;
    m.sequence = t.byteEnable;
    m.host = uint32_t(t.spid) | (uint32_t(t.dpid) << 16);
    m.length = t.length;
    m.flags = static_cast<uint16_t>(t.format);
    m.context = uint64_t(t.ldid) |
        (uint64_t(static_cast<uint8_t>(t.opcode)) << 16) |
        (uint64_t(static_cast<uint8_t>(channel(t))) << 24) |
        (uint64_t(t.coherent) << 32) | (uint64_t(t.needExclusive) << 33) |
        (uint64_t(t.metaValue) << 34) | (uint64_t(t.snoopType) << 36) |
        (uint64_t(t.biId) << 40) | (uint64_t(t.biTag) << 52);
    m.status = static_cast<uint32_t>(t.status);
    m.reserved = EnvelopeMagic;
    const auto kind = isBISnp(t) ? BISnoop : isBIRsp(t) ? BIResponse :
        isRequest(t) ? (channel(t) == Channel::Req ? ReadReq : WriteReq) :
        (isRead(t) ? ReadResp : WriteResp);
    setType(m, kind);
    std::copy(t.data.begin(), t.data.end(), m.data);
    return m;
}

inline Transaction decode(const Message &m)
{
    if (m.reserved != EnvelopeMagic || m.flags > unsigned(Format::PBR) ||
        (m.context & (uint64_t(3) << 38)))
        throw std::invalid_argument("invalid THLink-v3 envelope/version");
    Transaction t;
    t.tag = m.transaction;
    t.hpa = m.address;
    t.byteEnable = m.sequence;
    t.spid = m.host & 0xffff;
    t.dpid = m.host >> 16;
    t.length = m.length;
    t.format = static_cast<Format>(m.flags);
    t.ldid = m.context & 0xffff;
    t.opcode = static_cast<Opcode>((m.context >> 16) & 0xff);
    t.status = static_cast<Status>(m.status);
    t.coherent = (m.context >> 32) & 1;
    t.needExclusive = (m.context >> 33) & 1;
    t.metaValue = (m.context >> 34) & 3;
    t.snoopType = (m.context >> 36) & 3;
    t.biId = (m.context >> 40) & 0xfff;
    t.biTag = (m.context >> 52) & 0xfff;
    std::copy(std::begin(m.data), std::end(m.data), t.data.begin());
    validate(t);
    const auto expected = isBISnp(t) ? BISnoop : isBIRsp(t) ? BIResponse :
        isRequest(t) ? (channel(t) == Channel::Req ? ReadReq : WriteReq) :
        (isRead(t) ? ReadResp : WriteResp);
    if (type(m) != expected || ((m.context >> 24) & 0xff) !=
        static_cast<unsigned>(channel(t)))
        throw std::invalid_argument("THLink opcode/channel/envelope mismatch");
    return t;
}

} // namespace gem5::simbricks::THLink::pbr
#endif
