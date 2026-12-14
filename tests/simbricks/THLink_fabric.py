"""One role in a four-process, statically partitioned THLink.mem fabric test.

Use THLink_fabric_runner.py with ordinary Python to launch all four processes.
The host test sources connect directly to the adapters, so no XBar contributes
hidden latency to the explicit first-read timing example.
"""

import argparse
import json
from pathlib import Path
import sys

from THLink_fabric_runner import add_backend_arguments, expected_first_response

import m5
from m5.params import Latency
from m5.objects import (
    AddrRange,
    THLinkHostAdapter,
    THLinkMemoryDevice,
    THLinkSwitch,
    Root,
    SimBricksTHLinkFabricTest,
    SimpleMemory,
    SrcClockDomain,
    System,
    VoltageDomain,
)


BASE = 0x100000000
SIZE = 16 * 1024 * 1024
HOSTS = 2
PREFIX = "SIMBRICKS_THLink_FABRIC_RESULT "
PASS = "SIMBRICKS THLink FABRIC NODE PASS"


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--role", choices=("host", "switch", "device"), required=True)
parser.add_argument("--host-id", type=int, choices=range(HOSTS), default=0)
parser.add_argument("--channel-dir", type=Path, required=True)
parser.add_argument("--queue-depth", type=int, default=8)
parser.add_argument("--ring-entries", type=int, default=64)
parser.add_argument("--sync-interval", default="10ns")
parser.add_argument("--transactions", type=int, default=16)
parser.add_argument("--stop-tick", type=int, default=None)
parser.add_argument("--pause-wall-ms", type=int, default=0)
parser.add_argument("--wall-timeout-ms", type=int, default=30000)
parser.add_argument("--stop-file", default="")
parser.add_argument("--status-interval-ticks", type=int, default=0)
parser.add_argument("--external-stop", action="store_true")
parser.add_argument("--fault", choices=("wrong-host", "outside-window"), default=None,
                    help="Test-only fault injection into host0")
parser.add_argument("--no-sync", action="store_true")
add_backend_arguments(parser)
args = parser.parse_args()
if args.stop_tick is None:
    args.stop_tick = 50000000 if args.device_backend == "simTHLink" else 20000000
if args.native_queue_size is not None and args.native_queue_size < 1:
    parser.error("native-queue-size must be positive")
if args.device_backend == "simTHLink" and args.native_media == "ddr" and args.native_mode == "asic" and args.transactions < 3:
    parser.error("native DDR5 channel coverage requires at least 3 transactions")
m5.ticks.setGlobalFrequency("1ps")
m5.ticks.fixGlobalFrequency()
sync_interval_ps = Latency(args.sync_interval).getValue()
if not 0 < sync_interval_ps <= 10000:
    parser.error("sync-interval must be positive and no greater than the 10ns link latency")
minimum_ring = 4 * args.queue_depth + 8 + (10000 - 1) // sync_interval_ps
if args.queue_depth < 1 or args.ring_entries < minimum_ring:
    parser.error(f"queue-depth must be positive; ring-entries must be >= {minimum_ring}")
if not 1 <= args.transactions <= 1024 or args.stop_tick <= 500000:
    parser.error("transactions must be in [1,1024]; stop-tick must exceed 500ns")
if min(args.pause_wall_ms, args.wall_timeout_ms) < 0 or not args.wall_timeout_ms:
    parser.error("pause must be nonnegative and wall timeout must be positive")
if args.status_interval_ticks < 0:
    parser.error("status-interval-ticks must be nonnegative")
if args.role == "host" and args.no_sync:
    parser.error("the deterministic timing host test requires synchronization")
if args.external_stop and not args.stop_file:
    parser.error("external-stop requires a stop-file")
if args.fault and (args.role != "host" or args.host_id != 0):
    parser.error("fault injection applies only to host0")

output = Path(m5.options.outdir)
output.mkdir(parents=True, exist_ok=True)
common = dict(
    link_latency="10ns",
    sync_interval=args.sync_interval,
    queue_depth=args.queue_depth,
    ring_entries=args.ring_entries,
    sync=not args.no_sync,
    trace_path=str(output / "fabric.jsonl"),
    stop_file=args.stop_file,
    wall_timeout_ms=args.wall_timeout_ms,
)
system = System(mem_mode="timing", cache_line_size=64)
system.voltage_domain = VoltageDomain(voltage="1V")
system.clk_domain = SrcClockDomain(clock="1GHz", voltage_domain=system.voltage_domain)
native_backend = None
if args.role == "host":
    system.mem_ranges = [AddrRange(BASE, size=SIZE)]
    system.fabric = THLinkHostAdapter(
        socket=str(args.channel_dir / f"host{args.host_id}.sock"),
        host_id=1 if args.fault == "wrong-host" else args.host_id,
        base_address=BASE,
        size="16MiB",
        send_latency="0ns",
        **common,
    )
    system.tester = SimBricksTHLinkFabricTest(
        host_id=args.host_id,
        base_address=BASE + SIZE if args.fault == "outside-window" else BASE,
        window_size="16MiB",
        transactions=args.transactions,
        first_request="100ns",
        burst_start="1us" if args.device_backend == "simTHLink" else "500ns",
        expected_first_response=f"{expected_first_response(args.queue_depth, args.host_id, args) or 0}ps",
        require_retry=args.transactions > args.queue_depth,
        pause_wall_ms=args.pause_wall_ms,
    )
    system.tester.port = system.fabric.port
elif args.role == "switch":
    system.mem_ranges = []
    system.fabric = THLinkSwitch(
        upstream_sockets=[str(args.channel_dir / f"host{i}.sock") for i in range(HOSTS)],
        downstream_socket=str(args.channel_dir / "device.sock"),
        host_count=HOSTS,
        window_base=BASE,
        window_size="16MiB",
        route_latency="10ns",
        send_latency="10ns",
        **common,
    )
else:
    system.mem_ranges = [AddrRange(0, size=HOSTS * SIZE)]
    system.fabric = THLinkMemoryDevice(
        socket=str(args.channel_dir / "device.sock"),
        shm_path=str(args.channel_dir / "device.shm"),
        backend_base=0,
        window_base=BASE,
        size_per_host="16MiB",
        host_count=HOSTS,
        request_latency="0ns",
        response_latency="0ns",
        send_latency="10ns",
        **common,
    )
    if args.device_backend == "simTHLink":
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "configs/simbricks"))
        from THLink_native_backend import configure_native_type3
        native_backend = configure_native_type3(
            system, system.fabric, backend_base=0, capacity_bytes=HOSTS * SIZE,
            is_asic=args.native_mode == "asic", media=args.native_media,
            memory_latency="30ns", queue_size=args.native_queue_size,
        )
    else:
        # Preserve the original direct-memory calibration path and oracle.
        system.memory = SimpleMemory(
            range=system.mem_ranges[0], latency="30ns", latency_var="0ns"
        )
        system.fabric.mem_side = system.memory.port

root = Root(full_system=False, system=system)
m5.instantiate()


def write_status():
    status = {
        "role": args.role,
        "tick": int(m5.curTick()),
        "fabric": json.loads(system.fabric.result()),
    }
    if native_backend is not None:
        status["native_backend"] = native_backend.result()
    temporary = output / "status.json.tmp"
    temporary.write_text(json.dumps(status, sort_keys=True) + "\n")
    temporary.replace(output / "status.json")


interval = args.status_interval_ticks or (
    (100000000 if args.no_sync else 1000000) if args.stop_file else args.stop_tick
)
write_status()
while True:
    duration = interval if args.external_stop else min(interval, args.stop_tick - int(m5.curTick()))
    event = m5.simulate(duration)
    write_status()
    if event.getCause() != "simulate() limit reached" or (
        not args.external_stop and int(m5.curTick()) >= args.stop_tick
    ):
        break
cause = event.getCause()
fabric_stop_tick = int(m5.curTick())
if args.external_stop and cause != "THLink fabric coordinated stop":
    raise RuntimeError(f"Unexpected external stop at {m5.curTick()}: {cause}")
if not args.stop_file and (
    int(m5.curTick()) != args.stop_tick or cause != "simulate() limit reached"
):
    raise RuntimeError(f"Unexpected early stop at {m5.curTick()}: {cause}")
result = {
    "role": args.role,
    "host": args.host_id if args.role == "host" else None,
    "stop_tick": fabric_stop_tick,
    "cause": cause,
    "queue_depth": args.queue_depth,
    "ring_entries": args.ring_entries,
    "sync_interval_ps": sync_interval_ps,
    "device_backend": args.device_backend,
}
if args.role == "host":
    result["tester"] = json.loads(system.tester.result())
if native_backend is not None:
    native_backend.drain_after_stop(stop_cause=cause, sources_stopped=True)
    m5.stats.dump()
    result["native_backend"] = native_backend.result()
    result["drain_end_tick"] = int(m5.curTick())
result["model"] = json.loads(system.fabric.result())
(output / "result.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
print(PREFIX + json.dumps(result, sort_keys=True), flush=True)
print(PASS, flush=True)
