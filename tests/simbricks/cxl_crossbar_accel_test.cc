/* SPDX-License-Identifier: BSD-3-Clause */
// Trace differential test and isolated wall-time benchmark, no gem5 dependency.
#include <algorithm>
#include <chrono>
#include <iostream>
#include <map>
#include <random>
#include <stdexcept>
#include <tuple>
#include <vector>

#include "simbricks/cxl_crossbar.hh"

namespace p = gem5::simbricks::cxl::pbr;
using Xbar = p::Crossbar;
using Engine = Xbar::Execution;
using Cycle = Xbar::Cycle;
using Event = std::tuple<Cycle, char, uint64_t, unsigned, unsigned, unsigned>;

struct Arrival
{
    Cycle at, ready;
    unsigned src, dst;
    p::Transaction message;
};

std::vector<Arrival>
traffic(unsigned ports, unsigned count, unsigned seed)
{
    std::mt19937 rng(seed);
    std::vector<Arrival> arrivals;
    Cycle at = 0;
    for (unsigned i = 0; i < count; ++i) {
        p::Transaction t;
        t.tag = i + 1;
        t.opcode = static_cast<p::Opcode>(rng() % 5);
        if (t.opcode == p::Opcode::MemWrPtl)
            t.length = 8;
        if (p::isRequest(t) && p::hasData(t))
            t.byteEnable = p::byteMask(0, t.length);
        // Bursts, occasional hotspots and idle periods. Later arrivals can
        // interrupt a jump even if the currently scheduled finish is far away.
        if (i % ports == 0)
            at += rng() % 14;
        const unsigned src = rng() % ports;
        const unsigned dst = rng() % 5 ? rng() % ports : 0;
        arrivals.push_back({at, at + rng() % 6, src, dst, t});
    }
    return arrivals;
}

struct Result
{
    std::vector<Event> timeline;
    Xbar::Stats stats;
    double ms;
};

Result
simulate(const std::vector<Arrival> &arrivals, unsigned ports, bool voq,
         unsigned width, unsigned depth, Engine engine)
{
    using Clock = std::chrono::steady_clock;
    Xbar x(ports, voq, width, depth, engine);
    std::multimap<Cycle, std::pair<unsigned, unsigned>> releases;
    Result result;
    result.timeline.reserve(arrivals.size() * 2);
    size_t i = 0;
    Cycle wake = Xbar::Never;
    const auto start = Clock::now();
    while (i < arrivals.size() || !releases.empty() || wake != Xbar::Never) {
        Cycle now = wake;
        if (i < arrivals.size())
            now = std::min(now, arrivals[i].at);
        if (!releases.empty())
            now = std::min(now, releases.begin()->first);
        while (i < arrivals.size() && arrivals[i].at == now) {
            const auto &a = arrivals[i++];
            x.enqueue(a.src, a.dst, p::creditChannel(a.message), a.message, a.ready);
            wake = std::min(wake, a.ready);
        }
        if (wake == now) {
            auto record = [&](char kind, const Xbar::Transfer &t) {
                result.timeline.emplace_back(now, kind, t.message.transaction,
                                             t.input, t.output, t.txClass);
            };
            wake = x.step(now, [&](const auto &t) { record('s', t); },
                [&](const auto &t) {
                    record('f', t);
                    releases.emplace(now + t.message.transaction % 11,
                                     std::make_pair(t.output, t.txClass));
                });
        }
        // As in gem5, output admission happens after this edge's arbitration.
        while (!releases.empty() && releases.begin()->first == now) {
            const auto [output, channel] = releases.begin()->second;
            x.release(output, channel);
            releases.erase(releases.begin());
            if (x.pending())
                wake = std::min(wake, now + 1);
        }
    }
    result.ms = std::chrono::duration<double, std::milli>(Clock::now() - start).count();
    if (!x.idle() || x.stats.completions != arrivals.size())
        throw std::logic_error("incomplete drain");
    result.stats = x.stats;
    return result;
}

void
compare(const Result &ref, const Result &other)
{
    const auto &a = ref.stats, &b = other.stats;
    if (ref.timeline != other.timeline || a.waitCycles != b.waitCycles ||
        a.grants != b.grants || a.beats != b.beats ||
        a.peakParallel != b.peakParallel || a.peakBuffered != b.peakBuffered ||
        b.events > a.events)
        throw std::logic_error("crossbar execution diverged");
}

int
main(int argc, char **argv)
{
    for (unsigned seed = 1; seed <= 20; ++seed) {
        const unsigned ports = 1 + seed % 13, depth = 1 + seed % 4;
        const auto trace = traffic(ports, 500, seed);
        for (bool voq : {false, true}) {
            for (unsigned width : {1, 7, 16, 64, 128}) {
                const auto ref = simulate(trace, ports, voq, width, depth, Engine::CycleStep);
                for (auto e : {Engine::Event, Engine::Sparse})
                    compare(ref, simulate(trace, ports, voq, width, depth, e));
            }
        }
    }
    std::cerr << "PASS: 200 randomized traces, 400 differential checks\n";
    if (argc != 2 || std::string(argv[1]) != "--bench")
        return 0;
    std::cout << "ports,width,engine,events,median_ms\n";
    for (unsigned ports : {4, 16, 32}) {
        const auto trace = traffic(ports, 20000, 42);
        for (unsigned width : {8, 16, 64}) {
            const auto ref = simulate(trace, ports, true, width, 2, Engine::CycleStep);
            for (auto e : {Engine::CycleStep, Engine::Event, Engine::Sparse}) {
                std::vector<double> times;
                uint64_t events = 0;
                for (int repeat = 0; repeat < 5; ++repeat) {
                    const auto r = simulate(trace, ports, true, width, 2, e);
                    compare(ref, r);
                    times.push_back(r.ms);
                    events = r.stats.events;
                }
                std::sort(times.begin(), times.end());
                const char *name = e == Engine::CycleStep ? "cycle" :
                    e == Engine::Event ? "event" : "sparse";
                std::cout << ports << ',' << width << ',' << name << ','
                          << events << ',' << times[2] << '\n';
            }
        }
    }
}
