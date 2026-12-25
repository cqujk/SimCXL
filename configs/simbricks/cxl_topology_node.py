"""Multi-destination timing source and measured startup barrier for PBR graphs."""

import argparse
import json
import resource
import time
from pathlib import Path

import m5
from m5.objects import (
    AddrRange, CXLPbrHostAdapter, CXLPooledMemoryDevice, CXLStaticPbrSwitch,
    Root, SimBricksCXLFabricTest, SrcClockDomain, StubWorkload, System,
    VoltageDomain,
)

from cxl_native_backend import configure_native_type3


PREFIX = "SIMBRICKS_CXL_PBR_RESULT "
PASS = "SIMBRICKS CXL PBR NODE PASS"


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--start-file", type=Path, required=True)
parser.add_argument("--trace", action="store_true")
parser.add_argument("--snapshot", type=Path, required=True)
parser.add_argument("--node", required=True)
parser.add_argument("--switch-peer", action="append", default=[])
parser.add_argument("--parallel-start", action="store_true")
parser.add_argument("--fast-transport", action="store_true")
parser.add_argument("--profile-transport", action="store_true")
parser.add_argument("--transactions", type=int, default=16)
parser.add_argument("--access-size", type=int, choices=(1, 2, 4, 8, 16, 32, 64), default=64)
parser.add_argument("--stop-tick", type=int, default=50000000)
parser.add_argument("--native-mode", choices=("asic", "fpga"), default="asic")
parser.add_argument("--native-media", choices=("simple", "ddr"), default="simple")
parser.add_argument("--native-queue-size", type=int)
parser.add_argument("--native-request-queue-size", type=int)
parser.add_argument("--native-response-queue-size", type=int)
parser.add_argument("--pause-wall-ms", type=int, default=0)
parser.add_argument("--flit-mode", choices=("legacy", "packed"), default="packed")
parser.add_argument("--pack-timeout-ps", type=int, default=0)
parser.add_argument("--pack-policy", choices=("fifo", "slot-aware", "critical"), default="fifo")
parser.add_argument("--flit-latency-ps", type=int, default=8000)
parser.add_argument("--interval-ps", type=int, default=0)
parser.add_argument("--destination-order", choices=("round-robin",), default="round-robin")
parser.add_argument("--host-offset-ps", type=int, default=0)
parser.add_argument("--host-pending-limit", type=int, default=0)
parser.add_argument("--memory-latency-ns", type=int, default=30)
parser.add_argument("--memory-bandwidth", default="12.8GiB/s")
parser.add_argument("--read-start-ps", type=int, default=6000000)
args = parser.parse_args()
snapshot = json.loads(args.snapshot.read_text())
if args.node not in snapshot["nodes"]:
    parser.error("node is absent from the compiled snapshot")
node = snapshot["nodes"][args.node]
transport = snapshot["transport"]
if not 1 <= args.transactions <= 30000:
    parser.error("transactions must be in [1,30000]")
if args.native_mode == "asic" and args.native_media == "ddr" and args.transactions < 4:
    parser.error("DDR5 channel coverage requires at least 4 transactions")
if args.stop_tick < 10000000 or args.pause_wall_ms < 0:
    parser.error("stop-tick must be >=10us and pause-wall-ms nonnegative")
if args.native_queue_size is not None and args.native_queue_size < 1:
    parser.error("native-queue-size must be positive")
if any(q is not None and q < 1 for q in
       (args.native_request_queue_size, args.native_response_queue_size)):
    parser.error("native request/response queue sizes must be positive")
if args.interval_ps < 0 or args.host_offset_ps < 0:
    parser.error("interval and host offset must be nonnegative")
if not 0 <= args.host_pending_limit <= 32767 or args.memory_latency_ns <= 0:
    parser.error("invalid host pending limit or media latency")
if args.read_start_ps and not 2000000 < args.read_start_ps < args.stop_tick:
    parser.error("read start must follow write start and precede stop")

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
    sync=True, parallel_start=args.parallel_start,
    fast_transport=args.fast_transport, profile_transport=args.profile_transport,
    trace_path=str(output / "fabric.jsonl") if args.trace else "",
    wall_timeout_ms=transport["wall_timeout_ms"],
)
system = System(mem_mode="timing", cache_line_size=64, workload=StubWorkload())
system.voltage_domain = VoltageDomain(voltage="1V")
system.clk_domain = SrcClockDomain(clock="1GHz", voltage_domain=system.voltage_domain)
native = None
partition = {}
if args.switch_peer and (not args.parallel_start or args.flit_mode != 'packed' or
                         node['kind'] != 'switch' or snapshot['features']['sharing']):
    parser.error('partitions require static private switches, packed FLITs and parallel start')
if node["kind"] == "host":
    system.mem_ranges = [AddrRange(w["base"], size=w["size"]) for w in node["windows"]]
    system.fabric = CXLPbrHostAdapter(
        **node["params"], host_id=node["test"]["host_id"],
        pending_limit=args.host_pending_limit, **common
    )
    # Every source cycles all its statically advertised destination windows.
    test = node["test"]
    windows = node["windows"]
    system.tester = SimBricksCXLFabricTest(
        host_id=test["host_id"], base_address=test["base_address"],
        window_size=f'{test["window_size"]}B', transactions=args.transactions,
        boundary_offset=0, access_size=args.access_size,
        target_window_bases=[w["base"] for w in windows],
        first_request="100ns",
        burst_start=f"{2000000 + test['host_id'] * args.host_offset_ps}ps",
        request_interval=f"{args.interval_ps}ps", destination_order=args.destination_order,
        read_start=f"{args.read_start_ps + test['host_id'] * args.host_offset_ps}ps",
        expected_first_response="0ps",
        require_retry=args.transactions > (args.host_pending_limit or transport["queue_depth"]),
        response_stall="7ns", pause_wall_ms=args.pause_wall_ms,
    )
    system.tester.port = system.fabric.port
elif node["kind"] == "switch":
    system.mem_ranges = []
    for index, name in enumerate([args.node] + args.switch_peer):
        member = snapshot['nodes'][name]
        if name in partition or member['kind'] != 'switch':
            parser.error('duplicate or non-switch partition member')
        directory = output.parent / name if index else output
        directory.mkdir(exist_ok=True)
        config = dict(common, trace_path=str(directory / 'fabric.jsonl') if args.trace else '')
        fabric = CXLStaticPbrSwitch(**member['params'], partition_member=bool(args.switch_peer),
            route_latency=f'{transport["route_latency_ps"]}ps', **config)
        setattr(system, 'fabric' if not index else f'peer{index}', fabric)
        partition[name] = fabric
else:
    backend = node["backend"]
    system.mem_ranges = [AddrRange(backend["backend_base"], size=backend["capacity_bytes"])]
    system.fabric = CXLPooledMemoryDevice(**node["params"], **common)
    native = configure_native_type3(
        system, system.fabric, **backend,
        is_asic=args.native_mode == "asic", media=args.native_media,
        memory_latency=f"{args.memory_latency_ns}ns", queue_size=args.native_queue_size,
        memory_bandwidth=args.memory_bandwidth,
        request_queue_size=args.native_request_queue_size,
        response_queue_size=args.native_response_queue_size,
    )

root = Root(full_system=False, system=system)
m5.instantiate()
# The transport handshake completes in init, before the timed barrier. This
# separates interpreter/configuration/handshake startup from simulation time.
(output / "ready.json").write_text(json.dumps(dict(pid=__import__('os').getpid(), ready_ns=time.monotonic_ns())))
barrier_deadline = time.monotonic() + transport['wall_timeout_ms']/1000
while not args.start_file.exists():
    if time.monotonic() > barrier_deadline:
        raise RuntimeError('start barrier timed out')
    time.sleep(.001)
usage_before = resource.getrusage(resource.RUSAGE_SELF)
wall_begin_ns = time.monotonic_ns()
event = m5.simulate(args.stop_tick)
wall_end_ns = time.monotonic_ns()
usage_after = resource.getrusage(resource.RUSAGE_SELF)
cause = event.getCause()
stop_tick = int(m5.curTick())
if stop_tick != args.stop_tick or cause != "simulate() limit reached":
    raise RuntimeError(f"unexpected stop at {stop_tick}: {cause}")
result = {"performance":dict(simulation_begin_ns=wall_begin_ns, simulation_end_ns=wall_end_ns,
              simulation_wall_s=(wall_end_ns-wall_begin_ns)/1e9,
              simulation_user_s=usage_after.ru_utime-usage_before.ru_utime,
              simulation_system_s=usage_after.ru_stime-usage_before.ru_stime,
              voluntary_switches=usage_after.ru_nvcsw-usage_before.ru_nvcsw,
              involuntary_switches=usage_after.ru_nivcsw-usage_before.ru_nivcsw,
              process_max_rss_kib=usage_after.ru_maxrss), "node": args.node, "kind": node["kind"], "stop_tick": stop_tick,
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
for name, fabric in partition.items():
    if name != args.node:
        peer = dict(result, node=name, process_owner=args.node, model=json.loads(fabric.result()))
        (output.parent / name / 'result.json').write_text(json.dumps(peer, sort_keys=True) + '\n')
result["model"] = json.loads(system.fabric.result())
(output / "result.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
print(PREFIX + json.dumps(result, sort_keys=True), flush=True)
print(PASS, flush=True)
