"""FLIT policy endpoint: static four-table switch or native Type3 device."""
import argparse
import json
from pathlib import Path

import m5
from m5.objects import (
    AddrRange, THLinkPooledMemoryDevice, THLinkStaticPbrSwitch, Root,
    SrcClockDomain, StubWorkload, System, VoltageDomain,
)
from THLink_native_backend import configure_native_type3


def atomic_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, sort_keys=True) + "\n")
    temporary.replace(path)


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--snapshot", type=Path, required=True)
parser.add_argument("--node", required=True)
parser.add_argument("--stop-file", type=Path, required=True)
parser.add_argument("--status-interval-ticks", type=int, default=10000000)
parser.add_argument("--max-ticks", type=int, default=20000000000)
parser.add_argument("--native-media", choices=("simple", "ddr"), default="simple")
parser.add_argument("--native-mode", choices=("asic", "fpga"), default="asic")
parser.add_argument("--trace", action="store_true")
args = parser.parse_args()
snapshot = json.loads(args.snapshot.read_text())
node = snapshot["nodes"][args.node]
if node["kind"] not in ("switch", "device"):
    parser.error("this configuration is only for switches/devices")
if min(args.status_interval_ticks, args.max_ticks) <= 0:
    parser.error("time limits must be positive")
m5.ticks.setGlobalFrequency("1ps")
m5.ticks.fixGlobalFrequency()
out = Path(m5.options.outdir)
out.mkdir(parents=True, exist_ok=True)
t = snapshot["transport"]
common = dict(
    link_latency=f'{t["link_latency_ps"]}ps',
    sync_interval=f'{t["sync_interval_ps"]}ps',
    send_latency=f'{t["send_latency_ps"]}ps',
    queue_depth=t["queue_depth"], ring_entries=t["ring_entries"], sync=True,
    trace_path=str(out / "fabric.jsonl") if args.trace else "",
    stop_file=str(args.stop_file), wall_timeout_ms=t["wall_timeout_ms"],
    flit_mode=t.get("slot_mode", "legacy"),
    pack_timeout=f'{snapshot.get("experiment_node_timeouts_ps",{}).get(args.node,t.get("pack_timeout_ps",0))}ps',
    pack_policy=t.get("pack_policy", "fifo"),
    rx_dispatch=t.get("rx_dispatch", "slot-order"),
    flit_latency=f'{t["send_latency_ps"]}ps',
)
system = System(mem_mode="timing", cache_line_size=64, workload=StubWorkload())
system.voltage_domain = VoltageDomain(voltage="1V")
system.clk_domain = SrcClockDomain(clock="1GHz", voltage_domain=system.voltage_domain)
native = None
if node["kind"] == "switch":
    system.mem_ranges = []
    system.fabric = THLinkStaticPbrSwitch(
        **node["params"], route_latency=f'{t["route_latency_ps"]}ps', **common)
else:
    b = node["backend"]
    system.mem_ranges = [AddrRange(b["backend_base"], size=b["capacity_bytes"])]
    system.fabric = THLinkPooledMemoryDevice(**node["params"], **common)
    native = configure_native_type3(
        system, system.fabric, **b, is_asic=args.native_mode == "asic",
        media=args.native_media, memory_latency="30ns")
root = Root(full_system=False, system=system)
m5.instantiate()


def status(cause=None):
    value = {"node": args.node, "kind": node["kind"], "tick": int(m5.curTick()),
             "fabric": json.loads(system.fabric.result()), "exit_cause": cause}
    atomic_json(out / "status.json", value)
    return value


status()
while True:
    if int(m5.curTick()) >= args.max_ticks:
        raise RuntimeError("benchmark endpoint reached simulated time limit")
    event = m5.simulate(min(args.status_interval_ticks, args.max_ticks - int(m5.curTick())))
    result = status(event.getCause())
    if event.getCause() == "THLink fabric coordinated stop":
        break
    if event.getCause() != "simulate() limit reached":
        raise RuntimeError(f"unexpected endpoint stop: {event.getCause()}")
result["stop_tick"] = int(m5.curTick())
result["passed"] = result["fabric"]["idle"]
if native is not None:
    native.drain_after_stop(stop_cause=event.getCause(), sources_stopped=True)
    m5.stats.dump()
    result["native_backend"] = native.result()
    result["drain_end_tick"] = int(m5.curTick())
    result["fabric"] = json.loads(system.fabric.result())
atomic_json(out / "result.json", result)
print("THLink_BENCH_ENDPOINT_PASS " + json.dumps(result, sort_keys=True), flush=True)
