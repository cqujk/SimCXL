"""A Linux host whose THLink NUMA memory lives behind the external fabric.

Use scripts/run_simbricks_THLink_fs.py to launch the complete four-process
topology.  TIMING + synchronization is the timing model.  KVM + --no-sync
is a separate functional experiment and must not produce timing claims.

--fabric-protocol=pbr selects the version-3 adapter for an externally
preconfigured pooled PBR fabric.  The guest still sees this board's fixed
remote aperture; complete MLD/PCIe discovery and FM setup are not simulated
by this frontend.  The legacy launcher continues to select legacy by default.
"""

import argparse
import base64
from decimal import Decimal
import json
import re
import sys
from pathlib import Path

import m5
from gem5.components.cachehierarchies.classic.private_l1_private_l2_shared_l3_cache_hierarchy import (
    PrivateL1PrivateL2SharedL3CacheHierarchy,
)
from gem5.components.memory.single_channel import DIMM_DDR5_4400
from gem5.components.processors.cpu_types import CPUTypes
from gem5.components.processors.simple_processor import SimpleProcessor
from gem5.isas import ISA
from gem5.resources.resource import DiskImageResource, KernelResource
from gem5.simulate.simulator import Simulator
from gem5.utils.requires import requires
from m5.util.convert import toMemorySize

sys.path.insert(0, str(Path(__file__).resolve().parent))
from THLink_fs_board import RemoteTHLinkX86Board


REPO = Path(__file__).resolve().parents[2]


def write_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    temporary.replace(path)


def guest_script(options):
    if options.small_probe:
        encoded = base64.b64encode(options.probe_binary.read_bytes()).decode("ascii")
        install = (
            "command -v base64 >/dev/null 2>&1 || fail 'base64 unavailable'\n"
            "base64 -d > /tmp/THLink-fabric-probe <<'THLink_PROBE_ELF'\n"
            + "\n".join(encoded[i:i + 76] for i in range(0, len(encoded), 76))
            + "\nTHLink_PROBE_ELF\nchmod 700 /tmp/THLink-fabric-probe || fail 'chmod probe failed'"
        )
        command = f"/tmp/THLink-fabric-probe {options.host_id}"
        assertion = (
            "grep -Fq 'SIMBRICKS_THLink_PROBE_PASS host=HOST_ID ' /tmp/simbricks-THLink-fs-smoke.log || fail 'probe did not verify its pattern'\n"
            "grep -Fq 'SIMBRICKS_THLink_PROBE_PLACEMENT host=HOST_ID node=1 ' /tmp/simbricks-THLink-fs-smoke.log || fail 'probe did not verify NUMA placement'"
        )
    else:
        install = ":"
        command = "numactl -N 0 -m 1 /home/test_code/simple_test"
        assertion = "grep -Eq '^Final idx:[[:space:]]*36864[[:space:]]*$' /tmp/simbricks-THLink-fs-smoke.log || fail 'unexpected pointer chase result'"
    return r"""#!/bin/sh
export PATH=/sbin:/usr/sbin:/bin:/usr/bin:/usr/local/bin
REPORT=/tmp/simbricks-THLink-fs-report.log
: > "$REPORT"
exec > "$REPORT" 2>&1
finish() {
    m5 writefile "$REPORT" guest-report.log > /dev/null 2>&1
    cat "$REPORT" > /dev/ttyS0
    m5 exit
    # Keep the thread active until the host drains and switches out the CPU.
    # A suspended/quiesced thread could otherwise be reactivated by a timer
    # interrupt after switchOut while fabric events continue to run.
    while :; do :; done
}
fail() {
    printf 'SIMBRICKS_THLink_FS_FAIL host=HOST_ID: %s\n' "$*"
    finish
}
command -v m5 >/dev/null 2>&1 || exit 1
command -v numactl >/dev/null 2>&1 || fail 'numactl unavailable'
uname -a
numactl -H || fail 'NUMA enumeration failed'
[ -r /sys/devices/system/node/node1/meminfo ] || fail 'no remote NUMA node 1'
PROBE_INSTALL
printf 'SIMBRICKS_THLink_FS_ROI host=HOST_ID\n'
m5 writefile "$REPORT" guest-ready.log > /dev/null 2>&1
m5 exit
TEST_COMMAND > /tmp/simbricks-THLink-fs-smoke.log 2>&1
status=$?
cat /tmp/simbricks-THLink-fs-smoke.log
[ "$status" -eq 0 ] || fail 'remote THLink test failed'
TEST_ASSERT
printf 'SIMBRICKS_THLink_FS_PASS host=HOST_ID\n'
finish
""".replace("PROBE_INSTALL", install).replace("TEST_COMMAND", command).replace(
        "TEST_ASSERT", assertion
    ).replace("HOST_ID", str(options.host_id))


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--host-id", type=int, choices=(0, 1), required=True)
parser.add_argument("--fabric-protocol", choices=("legacy", "pbr"), default="legacy",
                    help="Data-plane adapter; pbr needs a preconfigured protocol-v3 fabric")
parser.add_argument("--host-pid", type=lambda value: int(value, 0), default=None,
                    help="PBR Host Edge USP PID (default: 0x10 + host-id); statistics/validation only on the host adapter")
parser.add_argument("--socket", type=Path, required=True)
parser.add_argument("--stop-file", type=Path, required=True)
parser.add_argument("--trace", type=Path)
parser.add_argument("--no-trace", action="store_true")
parser.add_argument("--kernel", type=Path, default=REPO / "vmlinux")
parser.add_argument("--disk-image", type=Path, default=REPO / "parsec.img")
parser.add_argument("--cpu", choices=("TIMING", "KVM"), default="TIMING")
parser.add_argument("--no-sync", dest="sync", action="store_false")
parser.set_defaults(sync=True)
parser.add_argument("--dram-size", default="512MiB")
parser.add_argument("--THLink-size", default="32MiB")
parser.add_argument("--small-probe", action="store_true")
parser.add_argument("--probe-binary", type=Path)
parser.add_argument("--THLink-base", type=lambda value: int(value, 0), default=0x100000000)
parser.add_argument("--link-latency", default="10ns")
parser.add_argument("--sync-interval", default="10ns")
parser.add_argument("--send-latency", default="10ns")
parser.add_argument("--queue-depth", type=int, default=8)
parser.add_argument("--ring-entries", type=int, default=64)
parser.add_argument("--wall-timeout-ms", type=int, default=30000)
parser.add_argument("--max-ticks", type=int, default=300000000000000)
parser.add_argument("--boot-exits", type=int, default=1)
parser.add_argument("--status-interval-ticks", type=int, default=100000000)
parser.add_argument("--kernel-arg", action="append", default=[])
options = parser.parse_args()
if options.sync and options.cpu != "TIMING":
    parser.error("synchronized remote THLink memory requires --cpu TIMING from startup")
if min(options.queue_depth, options.ring_entries, options.wall_timeout_ms,
       options.max_ticks, options.status_interval_ticks) <= 0:
    parser.error("queue/ring/time limits must be positive")
if options.boot_exits < 0:
    parser.error("boot-exits must be nonnegative")
if options.fabric_protocol == "pbr":
    if options.host_pid is None:
        options.host_pid = 0x10 + options.host_id
    if not 0 <= options.host_pid < 0xFFF:
        parser.error("PBR --host-pid must be a 12-bit PID other than FFFh")
    try:
        THLink_bytes = toMemorySize(options.THLink_size)
    except (ValueError, TypeError) as error:
        parser.error(f"invalid PBR --THLink-size: {error}")
    granularity = 256 * 1024 * 1024
    if (THLink_bytes <= 0 or options.THLink_base < 0
            or options.THLink_base % granularity or THLink_bytes % granularity
            or options.THLink_base + THLink_bytes >= 1 << 64):
        parser.error("PBR --THLink-base/--THLink-size must form a nonoverflowing window "
                     "with 256MiB-aligned base and size (for example --THLink-size=512MiB)")
    if THLink_bytes & (THLink_bytes - 1):
        parser.error("this fixed-aperture PCI frontend requires a power-of-two --THLink-size")

    def picoseconds(value, label):
        match = re.fullmatch(r"(\d+(?:\.\d*)?|\.\d+)\s*(ps|ns|us|ms|s)", value)
        if not match:
            parser.error(f"PBR {label} must use a ps/ns/us/ms/s time unit")
        scales = {"ps": 1, "ns": 1000, "us": 1000000,
                  "ms": 1000000000, "s": 1000000000000}
        ticks = Decimal(match[1]) * scales[match[2]]
        if ticks <= 0 or ticks != ticks.to_integral_value():
            parser.error(f"PBR {label} must be a positive integer number of picoseconds")
        return int(ticks)

    link_ticks = picoseconds(options.link_latency, "--link-latency")
    interval_ticks = picoseconds(options.sync_interval, "--sync-interval")
    picoseconds(options.send_latency, "--send-latency")
    if options.sync and interval_ticks > link_ticks:
        parser.error("PBR synchronized --sync-interval must not exceed --link-latency")
    minimum_ring = 24 * options.queue_depth + 8 + (link_ticks - 1) // interval_ticks
    if options.ring_entries < minimum_ring:
        parser.error(f"PBR --ring-entries must be >= {minimum_ring} for six credit classes "
                     f"and --queue-depth={options.queue_depth}")
elif options.host_pid is not None:
    parser.error("--host-pid requires --fabric-protocol=pbr")
if options.small_probe and (not options.probe_binary or not options.probe_binary.is_file()):
    parser.error("--small-probe requires an existing --probe-binary static x86-64 ELF")
if not options.small_probe and toMemorySize(options.THLink_size) < 16 * 1024 * 1024:
    parser.error("guest pointer chase requires at least a 16MiB THLink NUMA node")
if options.small_probe and toMemorySize(options.THLink_size) < 2 * 1024 * 1024:
    parser.error("small probe requires at least a 2MiB aligned THLink NUMA node")
if options.THLink_base != 0x100000000:
    parser.error("the bundled custom Linux kernel supports its THLink window at 4GiB")
for resource in (options.kernel, options.disk_image):
    if not resource.is_file():
        parser.error(f"missing resource: {resource}")
requires(isa_required=ISA.X86, kvm_required=options.cpu == "KVM")
outdir = Path(m5.options.outdir).resolve()
outdir.mkdir(parents=True, exist_ok=True)
options.trace = options.trace or outdir / "fabric.jsonl"
processor = SimpleProcessor(
    cpu_type=CPUTypes.KVM if options.cpu == "KVM" else CPUTypes.TIMING,
    num_cores=1, isa=ISA.X86,
)
if options.cpu == "KVM":
    for core in processor.get_cores():
        core.core.usePerf = False
cache = PrivateL1PrivateL2SharedL3CacheHierarchy(
    l1d_size="32KiB", l1d_assoc=8, l1i_size="32KiB", l1i_assoc=8,
    l2_size="256KiB", l2_assoc=8, l3_size="2MiB", l3_assoc=8,
)
board = RemoteTHLinkX86Board(
    options, clk_freq="2.4GHz", processor=processor,
    memory=DIMM_DDR5_4400(size=options.dram_size), cache_hierarchy=cache,
)
local_memory_ranges = [
    {"start": int(memory.range.start), "end": int(memory.range.end)}
    for memory in board.memories
]
THLink_end = options.THLink_base + toMemorySize(options.THLink_size) - 1
local_THLink_backing = any(
    memory["start"] <= THLink_end and memory["end"] >= options.THLink_base
    for memory in local_memory_ranges
)
if local_THLink_backing:
    raise RuntimeError("remote THLink aperture unexpectedly has local AbstractMemory backing")
board.set_kernel_disk_workload(
    kernel=KernelResource(local_path=str(options.kernel.resolve())),
    disk_image=DiskImageResource(local_path=str(options.disk_image.resolve())),
    readfile_contents=guest_script(options),
    kernel_args=board.get_default_kernel_args() + ["idle=nomwait"] + options.kernel_arg,
)
board.pc.south_bridge.ide.disks[0].image.image_file = str(outdir / "disk.cow")
simulator = Simulator(board=board)
boot_exits = 0
roi_start = None
guest_report = outdir / "guest-report.log"
guest_ready = outdir / "guest-ready.log"
print(f"SIMBRICKS_THLink_FS_BEGIN host={options.host_id} cpu={options.cpu} sync={options.sync}", flush=True)
while True:
    remaining = options.max_ticks - int(m5.curTick())
    if remaining <= 0:
        raise RuntimeError("absolute simulation budget exhausted")
    simulator.run(max_ticks=remaining)
    cause = simulator.get_last_exit_event_cause()
    if cause != "m5_exit instruction encountered":
        raise RuntimeError(f"Linux exited unexpectedly: {cause}")
    log = guest_report.read_text(errors="replace") if guest_report.exists() else ""
    if "SIMBRICKS_THLink_FS_FAIL" in log:
        raise RuntimeError(f"guest failed; inspect {guest_report}")
    if f"SIMBRICKS_THLink_FS_PASS host={options.host_id}" in log:
        break
    if roi_start is None and guest_ready.exists():
        ready = guest_ready.read_text(errors="replace")
        if f"SIMBRICKS_THLink_FS_ROI host={options.host_id}" not in ready:
            raise RuntimeError("guest ROI marker has wrong host ID")
        roi_start = json.loads(board.THLink_adapter.result())
        write_json(outdir / "roi-start.json", {"tick": int(m5.curTick()), "fabric": roi_start})
        continue
    if boot_exits < options.boot_exits:
        boot_exits += 1
        continue
    raise RuntimeError("unexpected unmarked guest m5 exit")

roi_end = json.loads(board.THLink_adapter.result())
console = outdir / "board.pc.com_1.device"
console_log = console.read_text(errors="replace") if console.exists() else ""
indices = re.findall(r"^Final idx:\s*(\d+)\s*$", log, re.MULTILINE)
result = {
    "host_id": options.host_id, "cpu": options.cpu, "synchronized": options.sync,
    "fabric_protocol": options.fabric_protocol,
    "host_pid": options.host_pid,
    "functional_only": not options.sync, "tick": int(m5.curTick()),
    "guest_pass": f"SIMBRICKS_THLink_FS_PASS host={options.host_id}" in log,
    "guest_numa1": bool(re.search(r"^node 1 size:\s*[1-9]\d* MB", log, re.MULTILINE)),
    "guest_driver": "The THLink_mem driver module has been initialized successfully!" in console_log,
    "final_index": int(indices[-1]) if indices else None,
    "expected_final_index": None if options.small_probe else 36864,
    "small_probe": options.small_probe,
    "probe_pattern_pass": f"SIMBRICKS_THLink_PROBE_PASS host={options.host_id} " in log,
    "probe_placement_pass": f"SIMBRICKS_THLink_PROBE_PLACEMENT host={options.host_id} node=1 " in log,
    "roi_start": roi_start, "roi_end": roi_end,
    "local_THLink_backing": local_THLink_backing,
    "local_memory_ranges": local_memory_ranges,
    "pci_data_mmap_supported": False,
    "cow_image": str(outdir / "disk.cow"),
    "boot_exits": boot_exits,
}
test_pass = (
    result["probe_pattern_pass"] and result["probe_placement_pass"]
) if options.small_probe else result["final_index"] == 36864
result["passed"] = all((result["guest_pass"], result["guest_numa1"],
                        result["guest_driver"], test_pass, roi_start is not None))
result["roi_accepted"] = (
    int(roi_end.get("accepted", 0)) - int((roi_start or {}).get("accepted", 0))
)
result["roi_completed"] = (
    int(roi_end.get("completed", 0)) - int((roi_start or {}).get("completed", 0))
)
for field in ("reads", "writes"):
    result[f"roi_{field}"] = (
        int(roi_end.get(field, 0)) - int((roi_start or {}).get(field, 0))
    )
result["passed"] = result["passed"] and min(
    result["roi_accepted"], result["roi_completed"],
    result["roi_reads"], result["roi_writes"],
) > 0
write_json(outdir / "guest-result.json", result)
if not result["passed"]:
    raise RuntimeError("Linux guest did not satisfy the NUMA THLink checks")

# Finish the CPU before freezing the adapter.  KVM switchOut explicitly
# requires a drained CPU; the standard m5.drain() API meets that contract.
# m5.simulate() later resumes drainable devices, while switched-out CPUs
# remain stopped.  Peer synchronization therefore stays alive without any
# guest issuing further requests after successful completion.
m5.drain()
for core in processor.get_cores():
    core.core.switchOut()
board.THLink_adapter.freeze()
result["cpu_switched_out"] = all(core.core.switchedOut() for core in processor.get_cores())
result["frozen"] = True
write_json(outdir / "guest-result.json", result)
while True:
    fabric = json.loads(board.THLink_adapter.result())
    write_json(outdir / "status.json", {
        "tick": int(m5.curTick()), "frozen": True,
        "guest_pass": result["passed"], "fabric": fabric,
    })
    event = m5.simulate(options.status_interval_ticks)
    if event.getCause() == "THLink fabric coordinated stop":
        break
    if event.getCause() != "simulate() limit reached":
        raise RuntimeError(f"unexpected event after CPU stop: {event.getCause()}")
result["final_tick"] = int(m5.curTick())
result["fabric"] = json.loads(board.THLink_adapter.result())
result["stop_cause"] = event.getCause()
m5.stats.dump()
write_json(outdir / "result.json", result)
print("SIMBRICKS_THLink_FS_RESULT " + json.dumps(result, sort_keys=True), flush=True)
