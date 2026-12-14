"""Check timing reads and writes through SimBricksMem using gem5 MemTest.

Run memory_runner.py with host Python to start the external memory process.
MemTest compares every returned byte against its own reference data and panics
on a mismatch. No local SimpleMemory backs the tested address range.
"""

import argparse
import json
from pathlib import Path

import m5
from m5.objects import (
    AddrRange,
    MemTest,
    NoncoherentXBar,
    Root,
    SimBricksMem,
    SrcClockDomain,
    System,
    VoltageDomain,
)


MEMORY_SIZE = 16 * 1024 * 1024
TEST_REGION_SIZE = 64 * 1024
RESULT_PREFIX = "SIMBRICKS_MEMORY_RESULT "


def read_counts(path):
    names = {
        "system.tester.numReads": "reads",
        "system.tester.numWrites": "writes",
        "system.tester.numAtomics": "atomics",
    }
    counts = {}
    for line in path.read_text().splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[0] in names:
            counts[names[fields[0]]] = int(fields[1])
    if counts.keys() != {"reads", "writes", "atomics"}:
        raise RuntimeError(f"Missing MemTest counters in {path}: {counts}")
    return counts


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--socket", required=True)
parser.add_argument("--latency-ps", type=int, default=500000)
parser.add_argument("--loads", type=int, default=10000)
parser.add_argument("--interval-cycles", type=int, default=50)
parser.add_argument("--max-ticks", type=int, default=10000000000)
args = parser.parse_args()
if min(args.latency_ps, args.loads, args.interval_cycles, args.max_ticks) <= 0:
    parser.error("latency, loads, interval, and tick limit must be positive")
if args.interval_cycles < 20:
    parser.error("use an injection interval of at least 20 cycles")

m5.ticks.setGlobalFrequency("1ps")
# MemTest's deterministic default seed matches the native THLink smoke test.
latency = f"{args.latency_ps}ps"
system = System(
    mem_mode="timing",
    mem_ranges=[AddrRange(0, size=MEMORY_SIZE)],
    cache_line_size=64,
)
system.voltage_domain = VoltageDomain(voltage="1V")
system.clk_domain = SrcClockDomain(
    clock="1GHz", voltage_domain=system.voltage_domain
)
system.membus = NoncoherentXBar(
    width=16,
    frontend_latency=1,
    forward_latency=1,
    response_latency=1,
)
system.memory = SimBricksMem(
    listen=False,
    uxsocket_path=args.socket,
    sync=True,
    link_latency=latency,
    sync_tx_interval=latency,
    static_as_id=0,
    base_address=0,
    size=MEMORY_SIZE,
)
# Revisit bytes often enough to check reads of previously written values, while
# covering both the low and high ends of the external device's 16 MiB range.
system.tester = MemTest(
    size=TEST_REGION_SIZE,
    base_addr_1=0,
    base_addr_2=MEMORY_SIZE - TEST_REGION_SIZE,
    max_loads=args.loads,
    interval=args.interval_cycles,
    percent_reads=65,
    percent_functional=0,
    percent_uncacheable=0,
    percent_atomic=0,
    progress_interval=args.loads,
)
system.tester.port = system.membus.cpu_side_ports
system.memory.port = system.membus.mem_side_ports
system.system_port = system.membus.cpu_side_ports
root = Root(full_system=False, system=system)
m5.instantiate()
event = m5.simulate(args.max_ticks)
cause = event.getCause()
if cause != "maximum number of loads reached":
    raise RuntimeError(f"Memory test stopped at {m5.curTick()}: {cause}")
m5.stats.dump()
counts = read_counts(Path(m5.options.outdir) / "stats.txt")
if counts["reads"] < args.loads or counts["writes"] == 0 or counts["atomics"] != 0:
    raise RuntimeError(f"Incomplete timing read/write test: {counts}")
result = {
    "counts": counts,
    "expected_loads": args.loads,
    "latency_ps": args.latency_ps,
    "memory_size": MEMORY_SIZE,
    "stop_tick": int(m5.curTick()),
    "cause": cause,
    "synchronized": True,
    "data_checked": "MemTest reference bytes",
}
print(RESULT_PREFIX + json.dumps(result, sort_keys=True), flush=True)
print("SIMBRICKS MEMORY ENDPOINT PASS", flush=True)
