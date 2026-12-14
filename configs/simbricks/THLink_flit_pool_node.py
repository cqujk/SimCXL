"""One gem5 process in the real FLIT pool/burst experiment.

Launch through scripts/run_simbricks_THLink_pbr.py.  The snapshot, not discovery
or a runtime Fabric Manager, installs all initial state before simulation.
"""

import argparse
import json
from pathlib import Path

import m5
from m5.objects import (
    AddrRange, THLinkPbrHostAdapter, THLinkPooledMemoryDevice, THLinkStaticPbrSwitch,
    Root, SimBricksTHLinkFabricTest, SrcClockDomain, StubWorkload, System,
    VoltageDomain,
)

from THLink_native_backend import configure_native_type3


PREFIX = "SIMBRICKS_THLink_PBR_RESULT "
PASS = "SIMBRICKS THLink PBR NODE PASS"


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--snapshot", type=Path, required=True)
parser.add_argument("--node", required=True)
parser.add_argument("--transactions", type=int, default=16)
parser.add_argument("--access-size", type=int, choices=(1, 2, 4, 8, 16, 32, 64), default=64)
parser.add_argument("--stop-tick", type=int, default=50000000)
parser.add_argument("--native-mode", choices=("asic", "fpga"), default="asic")
parser.add_argument("--native-media", choices=("simple", "ddr"), default="simple")
parser.add_argument("--native-queue-size", type=int)
parser.add_argument("--pause-wall-ms", type=int, default=0)
parser.add_argument("--flit-mode", choices=("legacy", "packed"), default="packed")
parser.add_argument("--pack-timeout-ps", type=int, default=0)
parser.add_argument("--pack-policy", choices=("fifo", "slot-aware", "critical"), default="fifo")
parser.add_argument("--flit-latency-ps", type=int, default=8000)
args = parser.parse_args()
snapshot = json.loads(args.snapshot.read_text())
if args.node not in snapshot["nodes"]:
    parser.error("node is absent from the compiled snapshot")
node = snapshot["nodes"][args.node]
transport = snapshot["transport"]
if not 2 <= args.transactions <= 1024 or args.transactions % 2:
    parser.error("transactions must be an even integer in [2,1024]")
if args.native_mode == "asic" and args.native_media == "ddr" and args.transactions < 4:
    parser.error("DDR5 channel coverage requires at least 4 transactions")
if args.stop_tick < 10000000 or args.pause_wall_ms < 0:
    parser.error("stop-tick must be >=10us and pause-wall-ms nonnegative")
if args.native_queue_size is not None and args.native_queue_size < 1:
    parser.error("native-queue-size must be positive")

m5.ticks.setGlobalFrequency("1ps")
m5.ticks.fixGlobalFrequency()
output = Path(m5.options.outdir)
output.mkdir(parents=True, exist_ok=True)
common = dict(
    link_latency=f'{transport["link_latency_ps"]}ps',
    sync_interval=f'{transport["sync_interval_ps"]}ps',
    send_latency=f'{transport["send_latency_ps"]}ps',
    flit_mode=args.flit_mode, flit_latency=f"{args.flit_latency_ps}ps",
    pack_timeout=f"{args.pack_timeout_ps}ps", pack_policy=args.pack_policy,
    rx_dispatch=transport.get("rx_dispatch", "slot-order"),
    queue_depth=transport["queue_depth"],
    ring_entries=transport["ring_entries"],
    sync=True,
    trace_path=str(output / "fabric.jsonl"),
    wall_timeout_ms=transport["wall_timeout_ms"],
)
system = System(mem_mode="timing", cache_line_size=64, workload=StubWorkload())
system.voltage_domain = VoltageDomain(voltage="1V")
system.clk_domain = SrcClockDomain(clock="1GHz", voltage_domain=system.voltage_domain)
native = None
if node["kind"] == "host":
    system.mem_ranges = [AddrRange(w["base"], size=w["size"]) for w in node["windows"]]
    system.fabric = THLinkPbrHostAdapter(
        **node["params"], host_id=node["test"]["host_id"], **common
    )
    # This deterministic source alternates both ends of the advertised span.
    # The supplied example has two contiguous HDM windows, one per device.
    test = node["test"]
    windows = node["windows"]
    boundary = (windows[0]["size"] if len(windows) == 2
                and windows[0]["base"] + windows[0]["size"] == windows[1]["base"]
                else 0)
    system.tester = SimBricksTHLinkFabricTest(
        host_id=test["host_id"], base_address=test["base_address"],
        window_size=f'{test["window_size"]}B', transactions=args.transactions,
        boundary_offset=boundary, access_size=args.access_size,
        first_request="100ns", burst_start="2us", expected_first_response="0ps",
        require_retry=args.transactions > transport["queue_depth"],
        response_stall="7ns", pause_wall_ms=args.pause_wall_ms,
    )
    system.tester.port = system.fabric.port
elif node["kind"] == "switch":
    system.mem_ranges = []
    system.fabric = THLinkStaticPbrSwitch(
        **node["params"], route_latency=f'{transport["route_latency_ps"]}ps', **common
    )
else:
    backend = node["backend"]
    system.mem_ranges = [AddrRange(backend["backend_base"], size=backend["capacity_bytes"])]
    system.fabric = THLinkPooledMemoryDevice(**node["params"], **common)
    native = configure_native_type3(
        system, system.fabric, **backend,
        is_asic=args.native_mode == "asic", media=args.native_media,
        memory_latency="30ns", queue_size=args.native_queue_size,
    )

root = Root(full_system=False, system=system)
m5.instantiate()
event = m5.simulate(args.stop_tick)
cause = event.getCause()
stop_tick = int(m5.curTick())
if stop_tick != args.stop_tick or cause != "simulate() limit reached":
    raise RuntimeError(f"unexpected stop at {stop_tick}: {cause}")
result = {"node": args.node, "kind": node["kind"], "stop_tick": stop_tick,
          "cause": cause, "queue_depth": transport["queue_depth"],
          "ring_entries": transport["ring_entries"],
          "flit_mode": args.flit_mode, "pack_timeout_ps": args.pack_timeout_ps,
          "pack_policy": args.pack_policy, "flit_latency_ps": args.flit_latency_ps,
          "scope": "static-shared-hdm-db-pbr" if snapshot["features"]["sharing"] else "static-private-hdm-h-pbr", "model": None}
if node["kind"] == "host":
    result["tester"] = json.loads(system.tester.result())
if native is not None:
    native.drain_after_stop(stop_cause=cause, sources_stopped=True)
    m5.stats.dump()
    result["native_backend"] = native.result()
    result["drain_end_tick"] = int(m5.curTick())
result["model"] = json.loads(system.fabric.result())
(output / "result.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
print(PREFIX + json.dumps(result, sort_keys=True), flush=True)
print(PASS, flush=True)
