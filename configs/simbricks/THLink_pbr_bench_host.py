"""A real x86 CPU/cache SE host for the statically configured PBR fabric.

Only the benchmark's explicitly mapped data window is redirected to local,
near or far memory. ELF, stack, libc and SE page allocation remain local.
The program must emit m5 workbegin/workend annotations and exit normally.
Afterward this process continues participating in conservative synchronization
until the launcher publishes the common future stop tick.
"""

import argparse
import json
from pathlib import Path

import m5
from _m5.drain import DrainManager, DrainState
from m5.objects import (
    AddrRange, Cache, THLinkBridge, THLinkPbrHostAdapter, DerivO3CPU, L2XBar,
    Process, Root, SEWorkload, SimpleMemory, SrcClockDomain, System,
    SystemXBar, VoltageDomain, X86TimingSimpleCPU,
)
from m5.util.convert import toMemorySize


PREFIX = "SIMBRICKS_THLink_PBR_BENCH_HOST_RESULT "
PASS = "SIMBRICKS THLink PBR BENCH HOST PASS"
PAGE = 4096
LOCAL_ALLOC_BYTES = 128 * 1024 * 1024
LOCAL_BENCH_BASE = 0x80000000
LOCAL_BENCH_CAPACITY = 512 * 1024 * 1024


def integer(value):
    return int(value, 0)


def write_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    temporary.replace(path)


def byte_range(base, size):
    return {"base": int(base), "size": int(size), "end_exclusive": int(base + size)}


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--snapshot", type=Path, required=True)
parser.add_argument("--node", required=True)
parser.add_argument("--binary", type=Path, required=True)
parser.add_argument("--placement", choices=("local", "near", "far"), required=True)
parser.add_argument("--mapped-base", type=integer, default=0x1000000000)
parser.add_argument("--mapped-size", type=integer, required=True)
parser.add_argument("--arg", action="append", default=[])
parser.add_argument("--command-json", help="JSON argv including executable; exclusive with --arg")
parser.add_argument("--stop-file", type=Path, required=True)
parser.add_argument("--status-interval-ticks", type=int, default=10000000)
parser.add_argument("--max-ticks", type=int, default=1000000000000)
parser.add_argument("--cpu", choices=("timing", "o3"), default="timing",
                    help="timing is supported; o3 is disabled due to its unresolved SE-exit native drain")
parser.add_argument("--clock", default="1GHz")
parser.add_argument("--l1d-size", default="16KiB")
parser.add_argument("--l1i-size", default="16KiB")
parser.add_argument("--l2-size", default="64KiB")
parser.add_argument("--bridge-latency", default="50ns")
parser.add_argument("--bridge-protocol-latency", default="12ns")
parser.add_argument("--local-media", choices=("simple", "ddr"), default="simple")
parser.add_argument("--local-memory-latency", default="30ns")
trace = parser.add_mutually_exclusive_group()
trace.add_argument("--trace", action="store_true", dest="trace")
trace.add_argument("--no-trace", action="store_false", dest="trace")
parser.set_defaults(trace=False)
args = parser.parse_args()

if args.cpu == "o3":
    parser.error("--cpu o3 is currently unsupported: after the final SE thread exits, "
                 "native O3 Fetch/IEW drain does not complete; use --cpu timing. "
                 "No O3 benchmark score is accepted without a complete native drain.")
if not args.binary.is_file():
    parser.error("--binary must name an existing executable")
if args.mapped_base < 1 << 32 or args.mapped_base % PAGE:
    parser.error("mapped virtual base must be 4KiB aligned and >=4GiB, away from the static ELF")
if (args.mapped_size <= 0 or args.mapped_size % PAGE
        or args.mapped_size > 256 * 1024 * 1024
        or args.mapped_base + args.mapped_size >= 1 << 47):
    parser.error("mapped size must be page aligned, <=256MiB, in canonical userspace")
if min(args.status_interval_ticks, args.max_ticks) <= 0:
    parser.error("tick limits must be positive")
if args.command_json and args.arg:
    parser.error("--command-json and --arg are mutually exclusive")
for name in ("l1d_size", "l1i_size", "l2_size"):
    if toMemorySize(getattr(args, name)) <= 0:
        parser.error("cache sizes must be positive")
snapshot = json.loads(args.snapshot.read_text())
node = snapshot.get("nodes", {}).get(args.node)
if node is None or node.get("kind") != "host":
    parser.error("--node must select a host from the compiled snapshot")
transport = snapshot["transport"]
windows = sorted(node["windows"], key=lambda item: item["base"])
if not windows:
    parser.error("host has no THLink windows")
for first, second in zip(windows, windows[1:]):
    if first["base"] + first["size"] != second["base"]:
        parser.error("this THLinkBridge host configuration requires contiguous HPA windows")
for window in windows:
    for base, size in ((0, LOCAL_ALLOC_BYTES), (LOCAL_BENCH_BASE, LOCAL_BENCH_CAPACITY)):
        if window["base"] < base + size and base < window["base"] + window["size"]:
            parser.error("THLink window overlaps a host-local memory reservation")
if args.placement == "local":
    mapped_hpa = LOCAL_BENCH_BASE
    selected_window = byte_range(LOCAL_BENCH_BASE, LOCAL_BENCH_CAPACITY)
else:
    index = 0 if args.placement == "near" else 1
    if len(windows) <= index:
        parser.error("far placement requires a second HDM window")
    chosen = windows[index]
    if args.mapped_size > chosen["size"]:
        parser.error("mapped benchmark data exceeds selected THLink window")
    mapped_hpa = chosen["base"]
    selected_window = byte_range(chosen["base"], chosen["size"])

command = [str(args.binary.resolve()), *args.arg]
if args.command_json:
    try:
        command = json.loads(args.command_json)
    except json.JSONDecodeError as error:
        parser.error(str(error))
    if (not isinstance(command, list) or not command
            or any(not isinstance(item, str) for item in command)):
        parser.error("--command-json must be a nonempty JSON array of strings")
    if Path(command[0]).resolve() != args.binary.resolve():
        parser.error("--command-json executable must match --binary")

output = Path(m5.options.outdir).resolve()
output.mkdir(parents=True, exist_ok=True)
m5.ticks.setGlobalFrequency("1ps")
m5.ticks.fixGlobalFrequency()

system = System(mem_mode="timing", cache_line_size=64, exit_on_work_items=True,
                mmap_using_noreserve=True)
system.voltage_domain = VoltageDomain(voltage="1V")
system.clk_domain = SrcClockDomain(clock=args.clock, voltage_domain=system.voltage_domain)
system.mem_ranges = [AddrRange(0, size=LOCAL_ALLOC_BYTES)]
system.cpu = X86TimingSimpleCPU() if args.cpu == "timing" else DerivO3CPU()
system.l1i = Cache(size=args.l1i_size, assoc=2, tag_latency=2, data_latency=2,
                  response_latency=2, mshrs=4, tgts_per_mshr=20,
                  is_read_only=True, writeback_clean=True)
system.l1d = Cache(size=args.l1d_size, assoc=4, tag_latency=2, data_latency=2,
                  response_latency=2, mshrs=16, tgts_per_mshr=20,
                  writeback_clean=False)
system.l2bus = L2XBar()
system.l2 = Cache(size=args.l2_size, assoc=8, tag_latency=12, data_latency=12,
                 response_latency=12, mshrs=32, tgts_per_mshr=16,
                 writeback_clean=False)
system.membus = SystemXBar()
system.cpu.icache_port = system.l1i.cpu_side
system.cpu.dcache_port = system.l1d.cpu_side
system.l1i.mem_side = system.l2bus.cpu_side_ports
system.l1d.mem_side = system.l2bus.cpu_side_ports
system.l2.cpu_side = system.l2bus.mem_side_ports
system.l2.mem_side = system.membus.cpu_side_ports
system.system_port = system.membus.cpu_side_ports
system.cpu.createInterruptController()
system.cpu.interrupts[0].pio = system.membus.mem_side_ports
system.cpu.interrupts[0].int_requestor = system.membus.cpu_side_ports
system.cpu.interrupts[0].int_responder = system.membus.mem_side_ports

# Only this range is reported to the SE allocator. A second local memory is
# real AbstractMemory backing, but is deliberately outside its allocation pool.
system.local_allocator_memory = SimpleMemory(
    range=system.mem_ranges[0], latency=args.local_memory_latency,
    latency_var="0ns", conf_table_reported=True,
)
system.local_allocator_memory.port = system.membus.mem_side_ports
local_bench_range = AddrRange(LOCAL_BENCH_BASE, size=LOCAL_BENCH_CAPACITY)
if args.local_media == "simple":
    system.local_benchmark_memory = SimpleMemory(
        range=local_bench_range, latency=args.local_memory_latency,
        latency_var="0ns", conf_table_reported=False,
    )
    system.local_benchmark_memory.port = system.membus.mem_side_ports
else:
    from gem5.components.memory.single_channel import DIMM_DDR5_4400

    system.local_benchmark_memory = DIMM_DDR5_4400(size="512MiB")
    system.local_benchmark_memory.set_memory_range([local_bench_range])
    for controller in system.local_benchmark_memory.get_memory_controllers():
        controller.dram.conf_table_reported = False
        controller.dram.enable_dram_powerdown = False
    for _address_range, port in system.local_benchmark_memory.get_mem_ports():
        system.membus.mem_side_ports = port

common = dict(
    link_latency=f'{transport["link_latency_ps"]}ps',
    sync_interval=f'{transport["sync_interval_ps"]}ps',
    send_latency=f'{transport["send_latency_ps"]}ps',
    flit_mode=transport.get("slot_mode", "legacy"),
    flit_latency=f'{transport["send_latency_ps"]}ps',
    pack_timeout=f'{transport.get("pack_timeout_ps", 0)}ps',
    pack_policy=transport.get("pack_policy", "fifo"),
    rx_dispatch=transport.get("rx_dispatch", "slot-order"),
    queue_depth=transport["queue_depth"], ring_entries=transport["ring_entries"],
    sync=True, trace_path=str(output / "fabric.jsonl") if args.trace else "",
    stop_file=str(args.stop_file.resolve()),
    wall_timeout_ms=transport["wall_timeout_ms"],
)
system.fabric = THLinkPbrHostAdapter(**node["params"], host_id=node["test"]["host_id"], **common)
remote_range = AddrRange(windows[0]["base"],
                         size=windows[-1]["base"] + windows[-1]["size"] - windows[0]["base"])
system.THLink_bridge = THLinkBridge(
    bridge_lat=args.bridge_latency, proto_proc_lat=args.bridge_protocol_latency,
    req_fifo_depth=128, resp_fifo_depth=128, ranges=[remote_range],
)
system.THLink_bridge.cpu_side_port = system.membus.mem_side_ports
system.THLink_bridge.mem_side_port = system.fabric.port

system.workload = SEWorkload.init_compatible(str(args.binary.resolve()))
process = Process(executable=str(args.binary.resolve()), cmd=command,
                  cwd=str(output), output=str(output / "benchmark.stdout"),
                  errout=str(output / "benchmark.stderr"))
system.cpu.workload = process
system.cpu.createThreads()
root = Root(full_system=False, system=system)
m5.instantiate()
if not process.map(args.mapped_base, mapped_hpa, args.mapped_size, cacheable=True):
    raise RuntimeError("benchmark VA-to-physical mapping failed")

mapping = {
    "virtual": byte_range(args.mapped_base, args.mapped_size),
    "physical": byte_range(mapped_hpa, args.mapped_size),
    "cacheable": True, "explicit_process_map": True,
    "placement": args.placement, "selected_window": selected_window,
    "se_allocator": byte_range(0, LOCAL_ALLOC_BYTES),
    "local_benchmark_reservation": byte_range(LOCAL_BENCH_BASE, LOCAL_BENCH_CAPACITY),
    "local_benchmark_conf_table_reported": False,
    "remote_has_local_backing": False,
}
hardware = {
    "cpu": args.cpu, "cpu_class": "X86TimingSimpleCPU" if args.cpu == "timing" else "DerivO3CPU",
    "cores": 1, "clock": args.clock, "cache_line_bytes": 64,
    "l1i": {"size": args.l1i_size, "assoc": 2, "tag_latency_cycles": 2,
            "data_latency_cycles": 2, "response_latency_cycles": 2, "mshrs": 4},
    "l1d": {"size": args.l1d_size, "assoc": 4, "tag_latency_cycles": 2,
            "data_latency_cycles": 2, "response_latency_cycles": 2, "mshrs": 16},
    "l2": {"size": args.l2_size, "assoc": 8, "tag_latency_cycles": 12,
           "data_latency_cycles": 12, "response_latency_cycles": 12, "mshrs": 32},
    "prefetcher": "none", "local_media": args.local_media,
    "local_simple_memory_latency": args.local_memory_latency if args.local_media == "simple" else None,
    "local_ddr_model": "DIMM_DDR5_4400" if args.local_media == "ddr" else None,
    "local_benchmark_capacity_bytes": LOCAL_BENCH_CAPACITY,
    "host_bridge_latency": args.bridge_latency,
    "host_bridge_protocol_latency": args.bridge_protocol_latency,
    "syscall_emulation": True, "guest_os": False,
    "gem5_configuration": str(output / "config.ini"),
}
if args.cpu == "o3":
    hardware["o3_parameters"] = {
        name: int(getattr(system.cpu, name))
        for name in ("numROBEntries", "LQEntries", "SQEntries", "fetchWidth",
                     "decodeWidth", "renameWidth", "dispatchWidth", "issueWidth",
                     "wbWidth", "commitWidth")
    }
program_done = False
cpu_switched_out = False
exit_cause = None
program_exit_code = None
rois = []
active_roi = None
benchmark_records = []
shutdown = {"method": "bounded-native-drain-after-se-exit", "phase": "running",
            "program_exit_tick": None, "settle_end_tick": None,
            "drain_end_tick": None, "cpu_drain_complete": False}


def fabric_result():
    return json.loads(system.fabric.result())


def roi_snap():
    return {"tick": int(m5.curTick()), "instructions": int(system.cpu.totalInsts()),
            "fabric": fabric_result()}


def write_status():
    write_json(output / "status.json", {
        "node": args.node, "kind": "host", "tick": int(m5.curTick()),
        "program_done": program_done, "cpu_switched_out": cpu_switched_out,
        "fabric": fabric_result(), "exit_cause": exit_cause,
        "program_exit_code": program_exit_code,
        "roi_start_tick": rois[0]["start"]["tick"] if rois else (
            active_roi["start"]["tick"] if active_roi else None),
        "roi_end_tick": rois[-1]["end"]["tick"] if rois else None,
        "benchmark": benchmark_records, "mapping": mapping,
        "shutdown": shutdown,
    })


def drain_exited_cpu():
    """Retain synchronization and bounds while completing native CPU drain.

    m5.drain() runs unbounded simulations and hides intervening exit events.
    Drive the same native drain manager with bounded timing intervals instead,
    and require its completed CPU/cache drain before switching the CPU out.
    O3 is rejected at entry because its deferred SE exit leaves Fetch/IEW
    undrained even after additional normal timing execution.
    """
    shutdown["program_exit_tick"] = int(m5.curTick())
    shutdown["settle_end_tick"] = int(m5.curTick())
    shutdown["phase"] = "native-drain"
    write_status()
    manager = DrainManager.instance()
    deadline = min(args.max_ticks, int(m5.curTick()) + 100_000_000)
    while not manager.isDrained():
        if manager.tryDrain():
            break
        while True:
            remaining = deadline - int(m5.curTick())
            if remaining <= 0:
                write_status()
                raise RuntimeError("native CPU/cache drain exceeded its 100us simulated budget")
            event = m5.simulate(min(args.status_interval_ticks, remaining))
            write_status()
            if event.getCause() == "Finished drain":
                break
            if event.getCause() != "simulate() limit reached":
                raise RuntimeError(f"unexpected event during native drain: {event.getCause()}")
    if system.cpu.getCCObject().drainState() != DrainState.Drained:
        raise RuntimeError("native CPU did not report a completed drain")
    shutdown["cpu_drain_complete"] = True
    shutdown["drain_end_tick"] = int(m5.curTick())
    shutdown["phase"] = "drained"


write_json(output / "host-configuration.json", {
    "node": args.node, "command": command, "hardware": hardware,
    "mapping": mapping, "snapshot": str(args.snapshot.resolve()),
})
write_status()
while True:
    remaining = args.max_ticks - int(m5.curTick())
    if remaining <= 0:
        raise RuntimeError("SE benchmark exhausted its absolute simulated-tick budget")
    event = m5.simulate(min(args.status_interval_ticks, remaining))
    exit_cause = event.getCause()
    if exit_cause == "workbegin":
        if active_roi is not None or program_done:
            raise RuntimeError("nested or post-exit benchmark ROI")
        active_roi = {"index": len(rois), "work_id": int(event.getCode()), "start": roi_snap()}
        m5.stats.reset()
    elif exit_cause == "workend":
        if active_roi is None:
            raise RuntimeError("benchmark workend without workbegin")
        if int(event.getCode()) != active_roi["work_id"]:
            raise RuntimeError("benchmark ROI work ID mismatch")
        active_roi["end"] = roi_snap()
        active_roi["elapsed_ticks"] = active_roi["end"]["tick"] - active_roi["start"]["tick"]
        if active_roi["elapsed_ticks"] <= 0:
            raise RuntimeError("benchmark ROI has no positive simulated duration")
        active_roi["instructions"] = active_roi["end"]["instructions"] - active_roi["start"]["instructions"]
        active_roi["fabric_delta"] = {
            name: active_roi["end"]["fabric"][name] - active_roi["start"]["fabric"][name]
            for name in ("accepted", "completed", "reads", "writes", "flits_sent")
        }
        rois.append(active_roi)
        write_json(output / "roi.json", rois)
        active_roi = None
        m5.stats.dump()
    elif exit_cause == "exiting with last active thread context":
        program_exit_code = int(event.getCode())
        if program_done or program_exit_code or active_roi is not None or not rois:
            write_status()
            raise RuntimeError(f"benchmark exited unsuccessfully: rc={program_exit_code}, rois={len(rois)}")
        stdout = (output / "benchmark.stdout").read_text(errors="replace")
        for line in stdout.splitlines():
            if line.startswith("THLink_BENCH_RESULT "):
                benchmark_records.append(json.loads(line[len("THLink_BENCH_RESULT "):]))
        if not benchmark_records or any(record.get("validation") is not True for record in benchmark_records):
            raise RuntimeError("benchmark did not provide checked result JSON")
        # Drain CPU/cache timing requests before preventing any new requests.
        # Switched-out CPUs stay stopped while Fabric continues its sync events.
        drain_exited_cpu()
        system.cpu.switchOut()
        cpu_switched_out = bool(system.cpu.switchedOut())
        system.fabric.freeze()
        program_done = True
        shutdown["phase"] = "frozen"
        print(stdout, end="", flush=True)
    elif exit_cause == "THLink fabric coordinated stop":
        if not program_done or not cpu_switched_out or not fabric_result()["idle"]:
            raise RuntimeError("coordinated stop before benchmark and fabric drained")
        write_status()
        break
    elif exit_cause != "simulate() limit reached":
        write_status()
        raise RuntimeError(f"unexpected SE benchmark simulation exit: {exit_cause}")
    write_status()

m5.stats.dump()
result = {
    "node": args.node, "kind": "host", "passed": True,
    "command": command, "hardware": hardware, "mapping": mapping,
    "program_done": program_done, "cpu_switched_out": cpu_switched_out,
    "program_exit_code": program_exit_code, "benchmark": benchmark_records,
    "roi": rois, "roi_start_tick": rois[0]["start"]["tick"],
    "roi_end_tick": rois[-1]["end"]["tick"],
    "stop_tick": int(m5.curTick()), "stop_cause": exit_cause,
    "fabric": fabric_result(), "scope": "cpu-se-static-private-hdm-h-pbr",
    "shutdown": shutdown,
}
write_json(output / "result.json", result)
print(PREFIX + json.dumps(result, sort_keys=True), flush=True)
print(PASS, flush=True)
