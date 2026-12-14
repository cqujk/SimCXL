/* SPDX-License-Identifier: BSD-3-Clause
 * Static, pooled THLink 3.x transaction semantics. This is a simulation ABI,
 * not the bit encoding of the THLink specification. Keep routing, transactions,
 * and the replaceable link/flit model separate.
 */
#ifndef __SIMBRICKS_THLink_PBR_PROTOCOL_HH__
#define __SIMBRICKS_THLink_PBR_PROTOCOL_HH__

#include <array>
#include <cstdint>
#include <limits>
#include <stdexcept>
#include <string>

namespace gem5::simbricks::THLink::pbr
{

constexpr unsigned WireVersion = 3;
constexpr uint32_t EnvelopeMagic = 0x43585033;
constexpr uint64_t DecoderGranularity = 1ULL << 28;
constexpr unsigned CacheLineBytes = 64;
constexpr unsigned CreditChannels = 6;
constexpr uint16_t LocalPid = 0xfff;

enum class Format : uint8_t { Host = 0, MLD = 1, PBR = 2 };
// Values are private ABI identifiers, not specification opcode bitfields.
enum class Opcode : uint8_t {
    MemRd = 0, MemWr = 1, MemWrPtl = 2, MemData = 3, Cmp = 4,
    BISnp = 5, BIRsp = 6, // Conservative BISnpInv / BIRspI policy.
    MemInv = 7, CmpS = 8, CmpE = 9, BIConflict = 10, BIConflictAck = 11
};
enum class Channel : uint8_t {
    Req = 0, RwD = 1, DRS = 2, NDR = 3, BISnp = 4, BIRsp = 5
};
enum class Status : uint32_t {
    Success = 0, DecodeError = 1, AccessDenied = 2, Unsupported = 3,
    Malformed = 4
};

struct Transaction
{
    uint64_t tag = 0;
    uint64_t hpa = 0;
    uint64_t byteEnable = 0;
    uint16_t spid = 0, dpid = 0, ldid = 0;
    uint16_t length = CacheLineBytes;
    bool coherent = false, needExclusive = false;
    uint8_t metaValue = 0, snoopType = 0;
    uint16_t biId = 0, biTag = 0;
    Format format = Format::Host;
    Opcode opcode = Opcode::MemRd;
    Status status = Status::Success;
    std::array<uint8_t, CacheLineBytes> data{};
};

inline bool validPid(uint16_t pid) { return pid < LocalPid; }
inline bool isRequest(const Transaction &t)
{
    return t.opcode == Opcode::MemRd || t.opcode == Opcode::MemWr ||
        t.opcode == Opcode::MemWrPtl || t.opcode == Opcode::MemInv ||
        t.opcode == Opcode::BIConflict;
}
inline bool isBISnp(const Transaction &t) { return t.opcode == Opcode::BISnp; }
inline bool isBIRsp(const Transaction &t) { return t.opcode == Opcode::BIRsp; }
inline bool hasData(const Transaction &t)
{
    return t.opcode == Opcode::MemWr || t.opcode == Opcode::MemWrPtl ||
        t.opcode == Opcode::MemData || t.opcode == Opcode::BIConflict;
}
inline bool isCompletion(const Transaction &t)
{
    return t.opcode == Opcode::Cmp || t.opcode == Opcode::CmpS ||
        t.opcode == Opcode::CmpE;
}
inline bool isRead(const Transaction &t)
{
    return t.opcode == Opcode::MemRd || t.opcode == Opcode::MemData;
}
inline Channel channel(const Transaction &t)
{
    switch (t.opcode) {
      case Opcode::MemRd:
      case Opcode::MemInv: return Channel::Req;
      case Opcode::MemWr:
      case Opcode::MemWrPtl:
      case Opcode::BIConflict: return Channel::RwD;
      case Opcode::MemData: return Channel::DRS;
      case Opcode::Cmp:
      case Opcode::CmpS:
      case Opcode::CmpE:
      case Opcode::BIConflictAck: return Channel::NDR;
      case Opcode::BISnp: return Channel::BISnp;
      case Opcode::BIRsp: return Channel::BIRsp;
    }
    throw std::invalid_argument("unknown THLink opcode");
}
inline unsigned creditChannel(const Transaction &t)
{
    const auto c = static_cast<unsigned>(channel(t));
    if (c >= CreditChannels)
        throw std::invalid_argument("invalid message channel");
    return c;
}
inline uint64_t byteMask(uint64_t address, unsigned length)
{
    if (!length || length > CacheLineBytes ||
        (address & 63) + length > CacheLineBytes)
        throw std::invalid_argument("THLink access must fit one 64B cacheline");
    return length == 64 ? ~uint64_t(0) :
        ((uint64_t(1) << length) - 1) << (address & 63);
}
inline bool contains(uint64_t address, uint64_t length,
                     uint64_t base, uint64_t size)
{
    return length && length <= size && address >= base &&
        address - base <= size - length;
}
inline bool validWindow(uint64_t base, uint64_t size)
{
    // gem5 AddrRange stores an exclusive end in Addr; 2^64 cannot be stored.
    return size && base <= std::numeric_limits<uint64_t>::max() - size
        && !(base % DecoderGranularity) && !(size % DecoderGranularity);
}

inline void validate(const Transaction &t)
{
    creditChannel(t);
    if (static_cast<unsigned>(t.format) > static_cast<unsigned>(Format::PBR))
        throw std::invalid_argument("unknown THLink link format");
    if (!t.length || t.length > CacheLineBytes)
        throw std::invalid_argument("invalid THLink access length");
    if (static_cast<uint32_t>(t.status) >
        static_cast<uint32_t>(Status::Malformed))
        throw std::invalid_argument("unknown THLink response status");
    if (t.format == Format::PBR) {
        if (!validPid(t.dpid) ||
            ((isRequest(t) || isBISnp(t) || isBIRsp(t)) && !validPid(t.spid)) ||
            t.ldid || t.biId)
            throw std::invalid_argument("invalid PID or LD-ID on PBR link");
        if (!isRequest(t) && !isBISnp(t) && !isBIRsp(t) && t.spid)
            throw std::invalid_argument("ordinary PBR responses have no SPID");
    } else if (t.spid || t.dpid || t.ldid > 15 ||
               (t.format == Format::Host && t.ldid)) {
        throw std::invalid_argument("invalid HBR host/MLD identifiers");
    }
    if (t.metaValue > 3 || t.snoopType > 3 || t.biId > 0xfff ||
        t.biTag > 0xfff)
        throw std::invalid_argument("invalid coherence fields");
    if (isBISnp(t) || isBIRsp(t)) {
        if (!t.coherent || t.ldid || t.byteEnable || t.length != 64 ||
            (isBISnp(t) && (t.hpa & 63)) ||
            (isBIRsp(t) && t.hpa))
            throw std::invalid_argument("invalid BI message");
        if (t.format == Format::MLD && t.biId > 15)
            throw std::invalid_argument("MLD BI-ID must contain a four-bit LD");
    } else if (t.biId || t.biTag) {
        throw std::invalid_argument("ordinary message has BI identifiers");
    }
    if (isRequest(t)) {
        if (t.status != Status::Success ||
            t.hpa > std::numeric_limits<uint64_t>::max() - (t.length - 1))
            throw std::invalid_argument("invalid THLink request address/status");
        const auto mask = byteMask(t.hpa, t.length);
        if (t.opcode == Opcode::MemRd && t.byteEnable)
            throw std::invalid_argument("read request has write byte enables");
        if (t.opcode == Opcode::MemWr &&
            (t.length != 64 || (t.hpa & 63) || t.byteEnable != ~uint64_t(0)))
            throw std::invalid_argument("MemWr must be an aligned full line");
        if (t.opcode == Opcode::MemWrPtl && t.byteEnable != mask)
            throw std::invalid_argument("partial write byte enables mismatch");
    } else if (!isBISnp(t) && (t.hpa || t.byteEnable)) {
        throw std::invalid_argument("response must not depend on a request address");
    }
}

inline Transaction responseFor(const Transaction &request, Status status)
{
    if (!isRequest(request))
        throw std::invalid_argument("response to non-request");
    Transaction result;
    result.tag = request.tag;
    result.length = request.length;
    result.format = request.format;
    result.opcode = isRead(request) ? Opcode::MemData : Opcode::Cmp;
    result.status = status;
    result.coherent = request.coherent;
    if (request.format == Format::PBR) result.dpid = request.spid;
    if (request.format == Format::MLD) result.ldid = request.ldid;
    return result;
}

/** One semantic, deliberately underfilled Standard 256B flit.
 *
 * The first iteration emits one message per flit, without coalescing. An
 * envelope carries only that message; unused slots, CRC and FEC bytes are
 * not copied through shared memory. The full 256B is charged to the physical
 * serializer. Header-slot budgets are conservative, not a wire-bit codec.
 * Replace this policy with multi-message packing without changing routing.
 */
struct Flit
{
    static constexpr unsigned WireBytes = 256;
    static constexpr unsigned PhysicalOverheadBytes = 16;
    static constexpr unsigned CreditBytes = 2;
    static constexpr unsigned GeneralSlotBytes = 16;
    Transaction transaction;

    explicit Flit(const Transaction &t) : transaction(t) { validate(t); }
    unsigned headerBytes() const
    {
        return transaction.format == Format::PBR ? 32 : 16;
    }
    unsigned dataBytes() const
    {
        return channel(transaction) == Channel::RwD ||
            channel(transaction) == Channel::DRS ? CacheLineBytes : 0;
    }
    unsigned unusedBytes() const
    {
        return WireBytes - PhysicalOverheadBytes - CreditBytes -
            headerBytes() - dataBytes();
    }
};

inline uint64_t flitSerializationTicks(uint64_t bytesPerSecond)
{
    if (!bytesPerSecond)
        throw std::invalid_argument("zero link bandwidth");
    constexpr uint64_t numerator = uint64_t(Flit::WireBytes) * 1000000000000ULL;
    return numerator / bytesPerSecond + (numerator % bytesPerSecond != 0);
}

} // namespace gem5::simbricks::THLink::pbr
#endif
