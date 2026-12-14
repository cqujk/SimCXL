"""Check the Type-3 THLink timing data path without a guest kernel or disk.

Run from the repository root, for example::

    build/X86/gem5.opt -d output/type3-smoke tests/THLink_tests/type3_smoke.py

MemTest validates returned bytes against its write reference. This checks
THLink.mem transport and data integrity; it does not test guest drivers or NUMA.
"""

import argparse
import json

import m5
from m5.objects import (
    AddrRange,
    THLinkBridge,
    THLinkMemCtrl,
    IOXBar,
    MemTest,
    Pc,
    Root,
    SimpleMemory,
    SrcClockDomain,
    System,
    VoltageDomain,
)


def positive_int(value):
    result = int(value)
    if result <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return result


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--max-loads", type=positive_int, default=10000)
parser.add_argument("--max-ticks", type=positive_int, default=10000000000)
parser.add_argument("--is-asic", choices=("True", "False"), default="True")
args = parser.parse_args()

system = System(mem_mode="timing")
system.voltage_domain = VoltageDomain()
system.clk_domain = SrcClockDomain(
    clock="1GHz", voltage_domain=system.voltage_domain
)
THLink_base = 0x100000000
THLink_range = AddrRange(THLink_base, size="16MiB")
system.mem_ranges = [THLink_range]

# Pc supplies the PCI host and mandatory programmed-I/O wiring only.
system.pc = Pc()
system.iobus = IOXBar()
system.pc.south_bridge.THLink_device = THLinkMemCtrl(
    pci_bus=0,
    pci_dev=6,
    pci_func=0,
    THLink_mem_range=THLink_range,
    proto_proc_lat="15ns" if args.is_asic == "True" else "60ns",
    req_size=48 if args.is_asic == "True" else 36,
    rsp_size=48 if args.is_asic == "True" else 36,
)
THLink = system.pc.south_bridge.THLink_device
THLink.BAR0.size = "16MiB"

# Exclude this DMA port so attachIO leaves THLink_rsp_port for our bridge.
system.pc.attachIO(system.iobus, [THLink.dma])
THLink.dma = system.iobus.cpu_side_ports
system.system_port = system.iobus.cpu_side_ports

system.bridge = THLinkBridge(
    bridge_lat="50ns",
    proto_proc_lat="12ns",
    req_fifo_depth=128,
    resp_fifo_depth=128,
    ranges=[THLink_range],
)
system.bridge.mem_side_port = THLink.THLink_rsp_port
system.memory = SimpleMemory(range=THLink_range, latency="30ns")
THLink.mem_req_port = system.memory.port

# The fixed gem5 RNG seed makes this repeatable. A 10-cycle interval keeps
# the tester below its 100-outstanding-request guard for both device modes.
# Functional requests are disabled because the THLink controller's functional
# access handler is currently a stub; all traffic here uses timing ports.
system.tester = MemTest(
    interval=10,
    size=65536,
    base_addr_1=THLink_base + 0x100000,
    base_addr_2=THLink_base + 0x400000,
    max_loads=args.max_loads,
    percent_reads=65,
    percent_functional=0,
    percent_uncacheable=0,
    percent_atomic=0,
    progress_interval=args.max_loads,
)
system.tester.port = system.bridge.cpu_side_port

root = Root(full_system=False, system=system)
m5.instantiate()
event = m5.simulate(args.max_ticks)
m5.stats.dump()


def counter(obj, name):
    return int(obj.resolveStat(name).value)


counts = {
    "reads": counter(system.tester, "numReads"),
    "writes": counter(system.tester, "numWrites"),
    "bridge_requests": counter(system.bridge, "reqSendSucceed"),
    "bridge_responses": counter(system.bridge, "rspSendSucceed"),
    "controller_requests": counter(THLink, "reqSendSucceed"),
    "controller_responses": counter(THLink, "rspSendSucceed"),
}
cause = event.getCause()
if cause != "maximum number of loads reached":
    raise RuntimeError(f"THLink smoke test stopped before completion: {cause}")
if counts["reads"] < args.max_loads or any(value <= 0 for value in counts.values()):
    raise RuntimeError(f"THLink smoke test has incomplete traffic: {counts}")

print(f"THLink TYPE3 SMOKE PASS @ tick {m5.curTick()}: {cause}")
print(json.dumps(counts, sort_keys=True))
