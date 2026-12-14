"""CPU-less THLink switch or memory endpoint for the Linux fabric example."""

import argparse
import json
import sys
from pathlib import Path

import m5
from m5.objects import (
    AddrRange, THLinkMemoryDevice, THLinkSwitch, IOXBar, Root, SimpleMemory,
    SrcClockDomain, System, VoltageDomain,
)
from m5.util.convert import toMemorySize

sys.path.insert(0, str(Path(__file__).resolve().parent))
from THLink_native_backend import configure_native_type3


def write_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    temporary.replace(path)


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--role", choices=("switch", "device"), required=True)
parser.add_argument("--channel-dir", type=Path, required=True)
parser.add_argument("--stop-file", type=Path, required=True)
parser.add_argument("--hosts", type=int, default=2)
parser.add_argument("--THLink-size", default="32MiB")
parser.add_argument("--no-sync", dest="sync", action="store_false")
parser.set_defaults(sync=True)
parser.add_argument("--queue-depth", type=int, default=8)
parser.add_argument("--ring-entries", type=int, default=64)
parser.add_argument("--link-latency", default="10ns")
parser.add_argument("--sync-interval", default="10ns")
parser.add_argument("--send-latency", default="10ns")
parser.add_argument("--route-latency", default="10ns")
parser.add_argument("--memory-latency", default="30ns")
parser.add_argument("--device-backend", choices=("simTHLink", "simple"), default="simTHLink")
parser.add_argument("--native-media", choices=("ddr", "simple"), default="ddr")
parser.add_argument("--native-mode", choices=("asic", "fpga"), default="asic")
parser.add_argument("--native-queue-size", type=int)
parser.add_argument("--native-protocol-latency")
parser.add_argument("--no-trace", action="store_true")
parser.add_argument("--wall-timeout-ms", type=int, default=30000)
parser.add_argument("--status-interval-ticks", type=int, default=100000000)
options = parser.parse_args()
if min(options.hosts, options.queue_depth, options.ring_entries,
       options.wall_timeout_ms, options.status_interval_ticks) <= 0:
    parser.error("host/queue/ring/time limits must be positive")
if options.native_queue_size is not None and options.native_queue_size <= 0:
    parser.error("native-queue-size must be positive")
if options.role == "device" and options.device_backend == "simTHLink":
    capacity = options.hosts * toMemorySize(options.THLink_size)
    if capacity <= 0 or capacity & (capacity - 1):
        parser.error("native Type-3 total capacity must be a positive power of two")
outdir = Path(m5.options.outdir).resolve()
outdir.mkdir(parents=True, exist_ok=True)
system = System()
system.voltage_domain = VoltageDomain()
system.clk_domain = SrcClockDomain(clock="1GHz", voltage_domain=system.voltage_domain)
system.mem_mode = "timing"
native_backend = None
common = {
    "host_count": options.hosts,
    "sync": options.sync,
    "queue_depth": options.queue_depth,
    "ring_entries": options.ring_entries,
    "link_latency": options.link_latency,
    "sync_interval": options.sync_interval,
    "send_latency": options.send_latency,
    "wall_timeout_ms": options.wall_timeout_ms,
    "trace_path": "" if options.no_trace else str(outdir / "fabric.jsonl"),
    "stop_file": str(options.stop_file),
}
if options.role == "switch":
    system.fabric = THLinkSwitch(
        upstream_sockets=[str(options.channel_dir / f"host{i}.sock") for i in range(options.hosts)],
        downstream_socket=str(options.channel_dir / "device.sock"),
        window_size=options.THLink_size, route_latency=options.route_latency,
        **common,
    )
else:
    total_size = options.hosts * toMemorySize(options.THLink_size)
    system.fabric = THLinkMemoryDevice(
        socket=str(options.channel_dir / "device.sock"),
        shm_path=str(options.channel_dir / "device.shm"),
        size_per_host=options.THLink_size,
        request_latency="0ns", response_latency="0ns", **common,
    )
    if options.device_backend == "simTHLink":
        native_backend = configure_native_type3(
            system, system.fabric, backend_base=0, capacity_bytes=total_size,
            is_asic=options.native_mode == "asic", media=options.native_media,
            memory_latency=options.memory_latency, queue_size=options.native_queue_size,
            protocol_latency=options.native_protocol_latency,
        )
    else:
        system.mem_ranges = [AddrRange(total_size)]
        system.memory = SimpleMemory(range=system.mem_ranges[0], latency=options.memory_latency)
        system.membus = IOXBar()
        system.system_port = system.membus.cpu_side_ports
        system.memory.port = system.membus.mem_side_ports
        system.fabric.mem_side = system.membus.cpu_side_ports
root = Root(full_system=False, system=system)
m5.instantiate()
while True:
    write_json(outdir / "status.json", {
        "role": options.role, "tick": int(m5.curTick()),
        "fabric": json.loads(system.fabric.result()),
        "device_backend": options.device_backend if options.role == "device" else None,
        "native": native_backend.result() if native_backend else None,
    })
    event = m5.simulate(options.status_interval_ticks)
    if event.getCause() == "THLink fabric coordinated stop":
        break
    if event.getCause() != "simulate() limit reached":
        raise RuntimeError(f"unexpected fabric endpoint exit: {event.getCause()}")
fabric_stop_tick = int(m5.curTick())
if native_backend:
    # The runner requests this common stop only after both hosts are frozen
    # and the fabric has no business traffic.  Subsequent native-media drain
    # is local; cancel transport gates before peers close their interfaces.
    native_backend.drain_after_stop(
        stop_cause=event.getCause(), sources_stopped=True
    )
result = {
    "role": options.role, "tick": fabric_stop_tick,
    "drain_end_tick": int(m5.curTick()) if native_backend else None,
    "stop_cause": event.getCause(), "fabric": json.loads(system.fabric.result()),
    "device_backend": options.device_backend if options.role == "device" else None,
    "native": native_backend.result() if native_backend else None,
}
m5.stats.dump()
write_json(outdir / "result.json", result)
print("SIMBRICKS_THLink_FS_ENDPOINT_RESULT " + json.dumps(result, sort_keys=True), flush=True)
