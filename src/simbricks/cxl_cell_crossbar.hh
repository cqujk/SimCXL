/* SPDX-License-Identifier: BSD-3-Clause */
#ifndef __SIMBRICKS_CXL_CELL_CROSSBAR_HH__
#define __SIMBRICKS_CXL_CELL_CROSSBAR_HH__

#include <algorithm>
#include <array>
#include <deque>
#include <limits>
#include <map>
#include <vector>
#include "simbricks/cxl_flit_engine.hh"

namespace gem5::simbricks::cxl::pbr
{
// One iteration of request/grant/accept per clock. VOQs contain references
// into the shared cell store, never independent copies of the payload.
class CellCrossbar
{
  public:
    static constexpr uint64_t Never = std::numeric_limits<uint64_t>::max();
    struct Transfer {
        unsigned input, output, rxClass, txClass;
        uint64_t context;
        Transaction message; // translated header, then egress assembly buffer
    };
    struct {
        uint64_t events = 0, beats = 0, completions = 0, earlyHeaders = 0;
        uint64_t blocked = 0, conflicts = 0, peakCells = 0, peakContexts = 0;
        uint64_t peakParallel = 0, peakVoq = 0, peakEgress = 0;
    } stats;
  private:
    using Key = std::pair<unsigned, uint64_t>;
    struct Beat {
        uint64_t ready;
        std::array<uint8_t, 16> raw{};
    };
    struct Context {
        Transfer transfer;
        unsigned total, next = 0;
        std::deque<Beat> cells{};
    };
    const unsigned ports, depth;
    const uint64_t capacity;
    std::map<Key, Context> pool;
    std::vector<std::deque<Key>> queues;
    std::vector<unsigned> grant, accept, used;
    std::vector<Transfer> flight;
    uint64_t resident = 0, reserved = 0;
    size_t queue(unsigned out, unsigned contender) const
    { return size_t(out) * ports * CreditChannels + contender; }
    void append(Context &ctx, const Beat &beat)
    {
        ctx.cells.push_back(beat);
        stats.peakCells = std::max(stats.peakCells, ++resident);
    }
  public:
    CellCrossbar(unsigned n, unsigned outputDepth, unsigned inputCredits)
        : ports(n), depth(outputDepth),
          capacity(uint64_t(n) * CreditChannels * inputCredits * 6),
          queues(size_t(n) * n * CreditChannels), grant(n), accept(n),
          used(size_t(n) * CreditChannels)
    { slot::require(n && depth && inputCredits, "invalid cell fabric size"); }

    void header(unsigned in, unsigned out, unsigned rx, uint64_t id,
                const Transaction &t, unsigned total, uint64_t ready)
    {
        validate(t);
        const unsigned tx = creditChannel(t);
        const Key key{in, id};
        slot::require(in < ports && out < ports && rx < CreditChannels && id &&
                      (total == 1 || total == 5 || total == 6) &&
                      (!hasData(t) || total == 1 + slot::payloadSlots(t) ||
                       (total == 1 && t.status != Status::Success)) &&
                      reserved + total <= capacity, "invalid cell reservation");
        auto [it, ok] = pool.emplace(key, Context{{in,out,rx,tx,id,t},total});
        slot::require(ok, "duplicate live cell context");
        reserved += total; // reserve tail even if next FLIT has not arrived
        append(it->second, {ready});
        auto &q = queues[queue(out, in * CreditChannels + tx)];
        q.push_back(key);
        stats.peakVoq = std::max<uint64_t>(stats.peakVoq, q.size());
        stats.peakContexts = std::max<uint64_t>(stats.peakContexts, pool.size());
    }
    void data(unsigned in, uint64_t id, unsigned index, const uint8_t *raw,
              uint64_t ready)
    {
        auto &ctx = pool.at({in,id});
        slot::require(index == ctx.next + ctx.cells.size() && index < ctx.total,
                      "missing, duplicate or out-of-order raw cell");
        Beat b{ready};
        std::copy_n(raw, 16, b.raw.begin());
        append(ctx, b);
    }
    void release(unsigned out, unsigned tx)
    {
        auto &u = used.at(out * CreditChannels + tx);
        slot::require(u != 0, "cell egress underflow");
        --u;
    }
    bool pending() const { return !pool.empty() || !flight.empty(); }
    bool idle() const
    {
        return !pending() && !reserved && !resident &&
            std::none_of(used.begin(), used.end(), [](unsigned n){return n;});
    }
    uint64_t capacityCells() const { return capacity; }

    template<class Move, class Finish>
    uint64_t step(uint64_t cycle, Move move, Finish finish)
    {
        ++stats.events;
        for (const auto &t : flight) { finish(t); ++stats.completions; }
        flight.clear();
        uint64_t next = Never;
        const unsigned count = ports * CreditChannels;
        std::vector<unsigned> winner(ports, count);
        // Each output grants one ready (input,class), skipping VOQs that
        // lack a tail or a free reassembly slot. Started messages own a slot.
        for (unsigned o = 0; o < ports; ++o) {
            for (unsigned n = 0; n < count; ++n) {
                const unsigned a = (grant[o] + n) % count;
                auto &q = queues[queue(o,a)];
                if (q.empty()) continue;
                const auto &ctx = pool.at(q.front());
                if (ctx.cells.empty()) continue;
                const auto ready = ctx.cells.front().ready;
                if (ready > cycle) { next = std::min(next,ready); continue; }
                if (!ctx.next && used[o*CreditChannels + a%CreditChannels] >= depth) {
                    ++stats.blocked;
                    continue;
                }
                winner[o] = a;
                break;
            }
        }
        unsigned parallel = 0;
        for (unsigned i = 0; i < ports; ++i) {
            bool accepted = false;
            const unsigned first = accept[i];
            for (unsigned n = 0; n < ports; ++n) {
                const unsigned o = (first + n) % ports;
                const unsigned a = winner[o];
                if (a / CreditChannels != i) continue;
                if (accepted) { ++stats.conflicts; continue; }
                accepted = true;
                ++parallel;
                grant[o] = (a + 1) % count;
                accept[i] = (o + 1) % ports;
                auto &q = queues[queue(o,a)];
                auto it = pool.find(q.front());
                auto &ctx = it->second;
                auto &t = ctx.transfer;
                auto &m = t.message;
                const auto &raw = ctx.cells.front().raw;
                if (!ctx.next) {
                    auto &u = used[o*CreditChannels + t.txClass];
                    stats.peakEgress = std::max<uint64_t>(stats.peakEgress, ++u);
                    stats.earlyHeaders += ctx.cells.size() < ctx.total;
                } else if (hasData(m)) {
                    if (ctx.next <= 4) {
                        std::copy(raw.begin(), raw.end(), m.data.begin() + 16*(ctx.next-1));
                    } else {
                        m.byteEnable = 0;
                        for (unsigned b = 0; b < 8; ++b)
                            m.byteEnable |= uint64_t(raw[b]) << (8*b);
                    }
                } // rejected write drains its raw cells without forwarding data
                move(t, ctx.next);
                ++stats.beats;
                ctx.cells.pop_front();
                --resident;
                if (++ctx.next == ctx.total) {
                    validate(m);
                    flight.push_back(t);
                    reserved -= ctx.total;
                    q.pop_front();
                    pool.erase(it);
                }
            }
        }
        stats.peakParallel = std::max<uint64_t>(stats.peakParallel, parallel);
        // No polling when only downstream credit or an absent tail can help.
        return parallel ? cycle + 1 : next;
    }
};
} // namespace gem5::simbricks::cxl::pbr
#endif
