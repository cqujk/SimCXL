/* SPDX-License-Identifier: BSD-3-Clause
 * Standard-256B semantic slot engine. This models legal slot occupancy and
 * implicit DATA/BE association, not specification wire-bit encodings or PHY.
 * CXL 4.0 v1.0 sections 4.3.2--4.3.4; CKID=TC=0, no EMD/LOpt/CXL.cache.
 */
#ifndef __SIMBRICKS_CXL_FLIT_ENGINE_HH__
#define __SIMBRICKS_CXL_FLIT_ENGINE_HH__

#include <algorithm>
#include <array>
#include <cstddef>
#include <cstdint>
#include <deque>
#include <limits>
#include <stdexcept>
#include <vector>

#include "simbricks/cxl_pbr_protocol.hh"

namespace gem5::simbricks::cxl::pbr::slot
{

constexpr unsigned SlotCount = 15;
constexpr unsigned WireBytes = 256;
constexpr unsigned MaxHeadersPerSlot = 3;
constexpr std::array<unsigned, CreditChannels> RollingLimits = {4, 2, 3, 6, 2, 3};

enum class Policy : uint8_t { Fifo = 0, SlotAware = 1, Critical = 2 };
enum class Kind : uint8_t { Empty = 0, Header = 1, Raw = 2 };

inline void require(bool condition, const char *why)
{
    if (!condition)
        throw std::invalid_argument(why);
}

inline unsigned formatFor(Channel c)
{
    switch (c) {
      case Channel::Req: return 4;
      case Channel::RwD: return 14;
      case Channel::DRS: return 15;
      case Channel::NDR: return 7;
      case Channel::BISnp: return 6;
      case Channel::BIRsp: return 5;
    }
    throw std::invalid_argument("invalid slot channel");
}

inline unsigned headerCapacity(Channel c, bool h, Format format)
{
    if (c == Channel::DRS || c == Channel::NDR || c == Channel::BIRsp)
        return h || format == Format::PBR ? 2 : 3;
    return 1;
}

inline bool dataChannel(Channel c)
{
    return c == Channel::RwD || c == Channel::DRS;
}

inline unsigned payloadSlots(const Transaction &t)
{
    return hasData(t) ? 4 + unsigned(t.opcode == Opcode::MemWrPtl) : 0;
}

struct Slot
{
    Kind kind = Kind::Empty;
    // Empty slots use a legal non-data format with all message Valid bits 0.
    uint8_t format = 4;
    std::vector<Transaction> headers;
    // A raw slot deliberately has no Tag, PID, chunk index or message UID.
    std::array<uint8_t, 16> raw{};
};

struct Flit
{
    std::array<Slot, SlotCount> slots;
    unsigned occupied = 0, headerSlots = 0, dataSlots = 0, trailerSlots = 0;
    unsigned headers = 0, carriedIn = 0, carriedOut = 0;
};

struct PendingData
{
    Transaction message;
    unsigned next = 0;
};

using GroupCounts = std::array<unsigned, CreditChannels>;

struct State
{
    // Only the immediately previous 64B group and current counts are needed
    // to check each adjacent rolling 128B group, including cross-FLIT DA.
    GroupCounts previous{};
    std::deque<PendingData> pending;
    std::array<unsigned, CreditChannels> waiting{};
    uint64_t generation = 0;
};

inline unsigned remainingSlots(const std::deque<PendingData> &pending)
{
    unsigned result = 0;
    for (const auto &p : pending)
        result += payloadSlots(p.message) - p.next;
    return result;
}

inline Transaction headerOnly(const Transaction &t)
{
    auto h = t;
    h.data.fill(0);
    // BE is reconstructed from the trailer, not copied from the header.
    if (h.opcode == Opcode::MemWrPtl)
        h.byteEnable = 0;
    return h;
}

class Packer
{
  private:
    State state;

    static int priority(Channel c, bool h, Policy policy)
    {
        if (policy == Policy::Fifo)
            return 0;
        if (policy == Policy::Critical) {
            // These are a policy under study, not protocol-mandated priority.
            static constexpr std::array<int, CreditChannels> rank =
                {4, 2, 5, 1, 3, 0};
            return rank[static_cast<unsigned>(c)];
        }
        // Use scarce H capacity for types with no G packing-density gain.
        // The inverse preference on G is subject to rolling-rate limits.
        if (h)
            return c == Channel::Req || c == Channel::RwD ? 0 : 1;
        return c == Channel::BIRsp || c == Channel::NDR || c == Channel::DRS ? 0 : 1;
    }

  public:
    struct Result
    {
        Flit flit;
        std::vector<size_t> consumed;
        State next;
        uint64_t baseGeneration = 0;
        // All currently available input cannot fit, or data continues, or
        // every slot is occupied. Root can otherwise wait for coalescing.
        bool full = false;
    };

    bool hasPending() const { return !state.pending.empty(); }
    unsigned pendingSlots() const { return remainingSlots(state.pending); }
    uint64_t generation() const { return state.generation; }

    Result preview(const std::vector<Transaction> &available,
                   Policy policy = Policy::Fifo,
                   bool allowRollover = true, bool multiDataHeader = true,
                   bool checkExpansion = true) const
    {
        Result result;
        result.next = state;
        result.baseGeneration = state.generation;
        result.flit.carriedIn = remainingSlots(state.pending);
        std::vector<bool> used(available.size(), false);
        std::array<bool, CreditChannels> queued{}, served{};
        Format format = Format::Host;
        bool haveFormat = false;
        for (const auto &p : state.pending) {
            format = p.message.format;
            haveFormat = true;
        }
        for (const auto &t : available) {
            validate(t);
            if (haveFormat)
                require(t.format == format, "mixed formats on a physical link");
            format = t.format;
            haveFormat = true;
            queued[creditChannel(t)] = true;
        }

        GroupCounts current{};
        unsigned group = 0;
        for (unsigned s = 0; s < SlotCount; ++s) {
            const unsigned nextGroup = s / 4;
            if (nextGroup != group) {
                result.next.previous = current;
                current.fill(0);
                group = nextGroup;
            }
            auto &out = result.flit.slots[s];
            const bool h = s == 0;
            if (!h && !result.next.pending.empty()) {
                auto &pending = result.next.pending.front();
                out.kind = Kind::Raw;
                out.format = 0;
                if (pending.next < 4) {
                    std::copy_n(pending.message.data.begin() + 16 * pending.next,
                                16, out.raw.begin());
                    ++result.flit.dataSlots;
                } else {
                    require(pending.message.opcode == Opcode::MemWrPtl,
                            "unexpected TX trailer");
                    for (unsigned byte = 0; byte < 8; ++byte)
                        out.raw[byte] = pending.message.byteEnable >> (8 * byte);
                    ++result.flit.trailerSlots;
                }
                ++pending.next;
                if (pending.next == payloadSlots(pending.message))
                    result.next.pending.pop_front();
                ++result.flit.occupied;
                continue;
            }

            std::array<size_t, CreditChannels> first;
            first.fill(std::numeric_limits<size_t>::max());
            for (size_t i = 0; i < available.size(); ++i) {
                const auto c = creditChannel(available[i]);
                if (!used[i] && first[c] == std::numeric_limits<size_t>::max())
                    first[c] = i;
            }
            size_t selected = std::numeric_limits<size_t>::max();
            int bestRank = std::numeric_limits<int>::max();
            for (unsigned c = 0; c < CreditChannels; ++c) {
                const size_t i = first[c];
                if (i == std::numeric_limits<size_t>::max())
                    continue;
                if (result.next.previous[c] + current[c] >= RollingLimits[c])
                    continue;
                const auto &t = available[i];
                if (h && hasData(t) && remainingSlots(result.next.pending) > 16)
                    continue;
                if (!allowRollover && hasData(t) &&
                    remainingSlots(result.next.pending) + payloadSlots(t) >
                        (h ? 14 : 14 - s))
                    continue;
                int rank = priority(static_cast<Channel>(c), h, policy);
                // After four unserved emitted FLITs, pending classes outrank
                // nominal priorities. RR/age state is not a wire field.
                if (policy != Policy::Fifo && state.waiting[c] >= 4)
                    rank = -static_cast<int>(state.waiting[c]);
                if (rank < bestRank || (rank == bestRank && i < selected)) {
                    selected = i;
                    bestRank = rank;
                }
            }
            if (selected == std::numeric_limits<size_t>::max())
                continue;

            const auto cls = channel(available[selected]);
            const unsigned c = static_cast<unsigned>(cls);
            unsigned capacity = headerCapacity(cls, h, format);
            if (cls == Channel::DRS && !multiDataHeader)
                capacity = 1;
            capacity = std::min(capacity, RollingLimits[c] -
                                result.next.previous[c] - current[c]);
            out.kind = Kind::Header;
            out.format = formatFor(cls);
            // Preserve class order even when the policy selects a later
            // class. A multi-header slot only merges that chosen class.
            for (size_t i = selected; i < available.size() &&
                 out.headers.size() < capacity; ++i) {
                if (used[i] || channel(available[i]) != cls)
                    continue;
                const auto &t = available[i];
                if (!allowRollover && hasData(t) &&
                    remainingSlots(result.next.pending) + payloadSlots(t) >
                        (h ? 14 : 14 - s))
                    break;
                out.headers.push_back(headerOnly(t));
                result.consumed.push_back(i);
                used[i] = true;
                ++current[c];
                ++result.flit.headers;
                if (hasData(t))
                    result.next.pending.push_back({t, 0});
                served[c] = true;
            }
            require(!out.headers.empty(), "empty data-header slot");
            ++result.flit.headerSlots;
            ++result.flit.occupied;
        }
        result.next.previous = current;
        result.flit.carriedOut = remainingSlots(result.next.pending);
        ++result.next.generation;
        for (unsigned c = 0; c < CreditChannels; ++c) {
            if (served[c] || !queued[c])
                result.next.waiting[c] = 0;
            else if (result.next.waiting[c] < 1000)
                ++result.next.waiting[c];
        }
        result.full = result.consumed.size() < available.size() ||
            result.flit.carriedOut || result.flit.occupied == SlotCount;
        // A rolling-rate-limited stream can have no usable capacity even
        // though it leaves physical slots empty. Probe one additional head
        // of each offered class using the same immutable starting state;
        // if none can increase admitted heads, do not wait just to collect
        // more traffic of those classes. This is a flush policy, not a
        // requirement to flush all mixed traffic at that point.
        if (checkExpansion && !result.full && !available.empty()) {
            auto expanded = available;
            std::array<bool, CreditChannels> added{};
            for (const auto &t : available) {
                const auto c = creditChannel(t);
                if (!added[c]) {
                    expanded.push_back(t);
                    added[c] = true;
                }
            }
            auto probe = preview(expanded, policy, allowRollover,
                                 multiDataHeader, false);
            result.full = probe.consumed.size() <= result.consumed.size();
        }
        return result;
    }

    void commit(const Result &result)
    {
        require(result.baseGeneration == state.generation,
                "stale FLIT preview committed");
        require(result.flit.occupied != 0, "cannot emit an empty FLIT");
        state = result.next;
    }
};

// Decoder-local identity, never transmitted. A compact header slot may fan
// out into several independently routed header cells; raw slots never do.
struct Cell {
    uint64_t context;
    unsigned index; // 0 = header, 1..4 = DATA, 5 = BE
    Transaction header;
    std::array<uint8_t, 16> raw{};
};

class Decoder
{
  private:
    struct Pending {
        uint64_t context;
        Transaction message;
        unsigned next = 0;
    };
    std::deque<Pending> pending;
    GroupCounts previous{};
    uint64_t flits = 0, nextContext = 1;
    Format linkFormat = Format::Host;
    bool haveFormat = false;

    unsigned remaining() const
    {
        unsigned result = 0;
        for (const auto &p : pending)
            result += payloadSlots(p.message) - p.next;
        return result;
    }

  public:
    bool idle() const { return pending.empty(); }
    unsigned pendingSlots() const { return remaining(); }
    uint64_t flitCount() const { return flits; }

    std::vector<Transaction> consume(const Flit &flit,
                                     std::vector<Cell> *stream = nullptr)
    {
        std::vector<Transaction> complete;
        GroupCounts current{};
        unsigned group = 0;
        for (unsigned s = 0; s < SlotCount; ++s) {
            if (s / 4 != group) {
                previous = current;
                current.fill(0);
                group = s / 4;
            }
            const auto &in = flit.slots[s];
            const bool h = s == 0;
            if (!h && !pending.empty()) {
                // Resolve implicit DATA/BE from parser state BEFORE reading
                // any payload bits or simulator-side slot-kind annotation.
                require(in.kind == Kind::Raw && in.headers.empty(),
                        "missing implicit DATA/BE slot");
                auto &p = pending.front();
                if (stream) stream->push_back({p.context, p.next + 1, {}, in.raw});
                if (p.next < 4) {
                    if (!stream)
                        std::copy(in.raw.begin(), in.raw.end(),
                                  p.message.data.begin() + 16 * p.next);
                } else {
                    require(p.message.opcode == Opcode::MemWrPtl,
                            "unexpected RX trailer");
                    uint64_t be = 0;
                    for (unsigned byte = 0; byte < 8; ++byte)
                        be |= uint64_t(in.raw[byte]) << (8 * byte);
                    for (unsigned byte = 8; byte < 16; ++byte)
                        require(in.raw[byte] == 0, "nonzero BE reserved byte");
                    p.message.byteEnable = be;
                }
                ++p.next;
                if (p.next == payloadSlots(p.message)) {
                    validate(p.message);
                    complete.push_back(p.message);
                    pending.pop_front();
                }
                continue;
            }

            if (in.kind == Kind::Empty) {
                require(in.headers.empty() &&
                    (in.format == 4 || in.format == 5 ||
                     in.format == 6 || in.format == 7),
                    "invalid empty slot or invalid first data header");
                continue;
            }
            require(in.kind == Kind::Header && !in.headers.empty(),
                    "unexpected raw data or empty header");
            const auto cls = channel(in.headers.front());
            const auto fmt = in.headers.front().format;
            const unsigned c = static_cast<unsigned>(cls);
            if (haveFormat)
                require(linkFormat == fmt, "RX link format changed");
            linkFormat = fmt;
            haveFormat = true;
            require(in.format == formatFor(cls), "SlotFmt/channel mismatch");
            require(in.headers.size() <= headerCapacity(cls, h, fmt),
                    "too many headers in slot");
            require(previous[c] + current[c] + in.headers.size() <= RollingLimits[c],
                    "rolling128B message-rate limit exceeded");
            if (h && dataChannel(cls))
                require(remaining() <= 16, "H data-header rollover limit exceeded");
            current[c] += in.headers.size();
            for (const auto &header : in.headers) {
                require(channel(header) == cls && header.format == fmt,
                        "mixed classes/formats in header slot");
                require(std::all_of(header.data.begin(), header.data.end(),
                                    [](uint8_t b) { return b == 0; }),
                        "data supplied out-of-band in header");
                auto message = header;
                // Validate full semantics after data/BE arrives. Partial BE
                // in the header must be absent; it comes from the trailer.
                if (message.opcode == Opcode::MemWrPtl)
                    require(message.byteEnable == 0,
                            "BE supplied out-of-band in header");
                const auto context = nextContext++;
                if (stream) {
                    auto route = message;
                    // Only for header validation/routing. Actual BE is
                    // checked at RX and installed from the last raw cell.
                    if (route.opcode == Opcode::MemWrPtl)
                        route.byteEnable = byteMask(route.hpa, route.length);
                    validate(route);
                    stream->push_back({context, 0, route});
                }
                if (hasData(message)) {
                    pending.push_back({context, message, 0});
                } else {
                    validate(message);
                    complete.push_back(message);
                }
            }
        }
        previous = current;
        ++flits;
        return complete;
    }
};

} // namespace gem5::simbricks::cxl::pbr::slot
#endif
