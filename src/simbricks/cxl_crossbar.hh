/* SPDX-License-Identifier: BSD-3-Clause */
#ifndef __SIMBRICKS_CXL_CROSSBAR_HH__
#define __SIMBRICKS_CXL_CROSSBAR_HH__

#include <algorithm>
#include <array>
#include <cstdint>
#include <deque>
#include <limits>
#include <stdexcept>
#include <vector>

#include "simbricks/cxl_pbr_wire.hh"

namespace gem5::simbricks::cxl::pbr
{

// Store-and-forward, non-preemptive crossbar. Time is in switch clock cycles.
// The transport bounds all ingress queues together by input credit class.
// Each grant reserves one destination cell (a whole message) until TX admission.
class Crossbar
{
  public:
    enum class Execution { CycleStep, Event, Sparse };
    using Cycle = uint64_t;
    static constexpr Cycle Never = std::numeric_limits<Cycle>::max();
    struct Transfer
    {
        Message message;
        unsigned input, output, rxClass, txClass, beats;
        Cycle ready;
    };
    struct Stats
    {
        uint64_t grants = 0, beats = 0, completions = 0, events = 0;
        uint64_t waitCycles = 0, peakParallel = 0, peakBuffered = 0;
        uint64_t inputConflicts = 0, outputConflicts = 0, bufferBlocks = 0;
    } stats;

  private:
    struct Lane
    {
        Transfer transfer{};
        Cycle finish = Never;
    };
    const unsigned ports, width, depth;
    const bool voq;
    const Execution execution;
    std::vector<std::deque<Transfer>> queues;
    // In sparse mode, one bit per nonempty queue, in arbitration order.
    std::vector<uint64_t> nonempty;
    std::vector<Lane> lanes;
    std::vector<bool> locked;
    std::vector<std::array<unsigned, CreditChannels>> occupied;
    size_t cursor = 0;
    uint64_t waiting = 0, active = 0, buffered = 0;

    // First candidate in [index, end). Never wrap within a pass: a queue
    // whose head was just granted must not participate a second time.
    size_t candidate(size_t index, size_t end) const
    {
        if (execution != Execution::Sparse)
            return index;
        while (index < end) {
            const size_t word = index / 64;
            const auto bits = nonempty[word] & (~uint64_t(0) << (index % 64));
            if (bits)
                return std::min(end, word * 64 + __builtin_ctzll(bits));
            index = (word + 1) * 64;
        }
        return end;
    }

  public:
    Crossbar(unsigned count, bool useVoq, unsigned beatBytes, unsigned entries,
             Execution engine = Execution::CycleStep)
        : ports(count), width(beatBytes), depth(entries), voq(useVoq),
          execution(engine),
          queues(size_t(count) * CreditChannels * (voq ? count : 1)),
          nonempty(engine == Execution::Sparse ? (queues.size() + 63) / 64 : 0),
          lanes(count), locked(count), occupied(count)
    {
        if (!count || !width || width > 256 || !depth)
            throw std::invalid_argument("invalid crossbar geometry");
    }

    void enqueue(unsigned input, unsigned output, unsigned rxClass,
                 const Transaction &t, Cycle ready)
    {
        if (input >= ports || output >= ports || rxClass >= CreditChannels)
            throw std::out_of_range("invalid crossbar input/output/class");
        // One internal 16-byte descriptor, optional cache line and BE mask.
        // These are not wire FLIT bytes or the simulator's Message ABI size.
        const unsigned bytes = 16 + (hasData(t) ? CacheLineBytes : 0) +
                               (t.opcode == Opcode::MemWrPtl ? 8 : 0);
        const unsigned txClass = creditChannel(t);
        const size_t index = (voq ? size_t(output) * ports : 0) + input;
        const size_t id = index * CreditChannels + rxClass;
        if (execution == Execution::Sparse)
            nonempty[id / 64] |= uint64_t(1) << (id % 64);
        queues[id].push_back(
            {encode(t), input, output, rxClass, txClass,
             (bytes + width - 1) / width, ready});
        ++waiting;
    }

    bool pending() const { return waiting != 0; }
    bool idle() const { return !waiting && !active && !buffered; }
    unsigned bufferedAt(unsigned output, unsigned channel) const
    {
        return occupied.at(output).at(channel);
    }
    void release(unsigned output, unsigned channel)
    {
        auto &used = occupied.at(output).at(channel);
        if (!used)
            throw std::logic_error("crossbar output underflow");
        --used;
        --buffered;
    }

    // Retire last beats before matching. In each round, visit all queues once
    // starting just after the previous round's first grant. A ready head may
    // claim one free input and output. A blocked class never blocks other VCs.
    template<class Start, class Complete>
    Cycle step(Cycle now, Start start, Complete complete)
    {
        ++stats.events;
        Cycle next = Never;
        for (auto &lane : lanes) {
            if (lane.finish == Never)
                continue;
            if (lane.finish < now)
                throw std::logic_error("missed crossbar completion");
            if (lane.finish == now) {
                locked[lane.transfer.input] = false;
                lane.finish = Never;
                --active;
                ++stats.completions;
                complete(lane.transfer);
            } else {
                next = std::min(next, lane.finish);
            }
        }
        const size_t first = cursor;
        bool granted = false;
        auto match = [&](size_t begin, size_t end) {
            for (size_t index = candidate(begin, end); waiting && index < end;
                 index = candidate(index + 1, end)) {
                auto &q = queues[index];
                if (q.empty())
                    continue;
                const auto &t = q.front();
                if (t.ready > now) {
                    next = std::min(next, t.ready);
                    continue;
                }
                auto &lane = lanes[t.output];
                auto &used = occupied[t.output][t.txClass];
                if (locked[t.input]) {
                    ++stats.inputConflicts;
                } else if (lane.finish != Never) {
                    ++stats.outputConflicts;
                } else if (used == depth) {
                    ++stats.bufferBlocks;
                } else {
                    if (!granted)
                        cursor = (index + 1) % queues.size();
                    granted = true;
                    locked[t.input] = true;
                    lane = {t, now + t.beats};
                    next = std::min(next, lane.finish);
                    ++used;
                    ++buffered;
                    ++active;
                    ++stats.grants;
                    stats.beats += t.beats;
                    stats.waitCycles += now - t.ready;
                    stats.peakBuffered = std::max<uint64_t>(stats.peakBuffered, used);
                    stats.peakParallel = std::max(stats.peakParallel, active);
                    start(t);
                    q.pop_front();
                    if (execution == Execution::Sparse && q.empty())
                        nonempty[index / 64] &= ~(uint64_t(1) << (index % 64));
                    --waiting;
                }
            }
        };
        if (waiting) match(first, queues.size());
        if (waiting) match(0, first);
        // No grant can change until a lane finishes or a head becomes ready:
        // even the new head behind a grant shares its locked input. External
        // arrivals and egress releases MUST pull the event forward as needed.
        return active && execution == Execution::CycleStep ? now + 1 : next;
    }
};

} // namespace gem5::simbricks::cxl::pbr
#endif
