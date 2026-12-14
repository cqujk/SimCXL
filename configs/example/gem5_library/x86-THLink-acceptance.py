"""Run the six big-node acceptance cases on the THLink Type-2 board.

The guest executable is injected through readfile while using the KVM boot
CPU. Both CPU and device operations run after switching to a timing CPU.
The raw disk remains read-only beneath the board's copy-on-write overlay.
Use scripts/run_THLink_acceptance.py for a wall-clock timeout and a report.
"""

import argparse
import base64
import hashlib
import json
import re
import shlex
from pathlib import Path

import m5
from m5.objects import Root
from gem5.coherence_protocol import CoherenceProtocol
from gem5.components.boards.x86_board_THLink_type2 import X86BoardTHLinkType2
from gem5.components.cachehierarchies.ruby.THLink_mesi_two_level_cache_hierarchy import (
    THLinkMESITwoLevelCacheHierarchy,
)
from gem5.components.memory.single_channel import DIMM_DDR5_4400
from gem5.components.processors.cpu_types import CPUTypes
from gem5.components.processors.simple_switchable_processor import SimpleSwitchableProcessor
from gem5.isas import ISA
from gem5.resources.resource import DiskImageResource, KernelResource
from gem5.simulate.exit_event import ExitEvent
from gem5.simulate.simulator import Simulator
from gem5.utils.requires import requires


CASES = (
    "load-store", "atomics", "dma-read", "dma-write",
    "coherence-host", "coherence-device",
)
class SerialProcessor(SimpleSwitchableProcessor):
    def incorporate_processor(self, board):
        super().incorporate_processor(board)
        # A single event queue makes the ROI exit immediate, so no device
        # transaction can start under KVM while waiting for a sync quantum.
        for core in self._all_cores():
            for child in core.core.descendants():
                child.eventq_index = 0
            core.core.eventq_index = 0


class SerialSimulator(Simulator):
    def _instantiate(self):
        if self._instantiated:
            return
        self._board._pre_instantiate()
        self._root = Root(full_system=True, board=self._board, sim_quantum=0)
        m5.instantiate()
        self._instantiated = True
        self._board._post_instantiate()


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--kernel", type=Path, required=True)
parser.add_argument("--disk-image", type=Path, required=True)
parser.add_argument("--guest-binary", type=Path, required=True)
parser.add_argument("--case", choices=("all",) + CASES, default="all")
parser.add_argument("--host-node", type=int, default=0)
parser.add_argument("--device-node", type=int, default=1)
parser.add_argument("--boot-cpu", choices=("KVM", "ATOMIC"), default="KVM")
parser.add_argument("--test-cpu", choices=("TIMING", "O3"), default="TIMING")
parser.add_argument("--cores", type=int, default=1)
parser.add_argument("--host-memory", default="3GiB")
parser.add_argument("--device-memory", default="2GiB")
parser.add_argument("--clock", default="2.4GHz")
parser.add_argument("--boot-exits", type=int, default=0,
                    help="extra exit instructions issued by the image before readfile")
parser.add_argument("--max-ticks", type=int, default=300000000000000,
                    help="maximum simulated ticks between exit events")
parser.add_argument("--kernel-arg", action="append", default=[])
args = parser.parse_args()
if args.cores < 1 or args.max_ticks < 1 or args.boot_exits < 0:
    parser.error("cores and max-ticks must be positive; boot-exits must be nonnegative")
if min(args.host_node, args.device_node) < 0 or args.host_node == args.device_node:
    parser.error("host and device nodes must be distinct nonnegative node IDs")
for path in (args.kernel, args.disk_image, args.guest_binary):
    if not path.is_file():
        parser.error(f"file does not exist: {path}")
requires(
    isa_required=ISA.X86,
    coherence_protocol_required=CoherenceProtocol.THLink_MESI_TWO_LEVEL,
    kvm_required=args.boot_cpu == "KVM",
)
processor = SerialProcessor(
    starting_core_type=getattr(CPUTypes, args.boot_cpu),
    switch_core_type=getattr(CPUTypes, args.test_cpu),
    isa=ISA.X86,
    num_cores=args.cores,
)
if args.boot_cpu == "KVM":
    for core in processor.start:
        core.core.usePerf = False
board = X86BoardTHLinkType2(
    clk_freq=args.clock,
    processor=processor,
    memory=DIMM_DDR5_4400(size=args.host_memory),
    THLink_memory=DIMM_DDR5_4400(size=args.device_memory),
    cache_hierarchy=THLinkMESITwoLevelCacheHierarchy(
        l1d_size="128KiB", l1d_assoc=8,
        l1i_size="32KiB", l1i_assoc=8,
        l2_size="512KiB", l2_assoc=16, num_l2_banks=1,
    ),
    lsu_mode=2, lsu_num=1, load_store=1,
)
# Leave CPU execution time between repeated device atomics.  At 2.4 GHz the
# 10,000-cycle gap is about 4.17 us, making the concurrency check independent
# of guest compiler instruction selection while retaining all 100 operations.
board.pc.south_bridge.THLink_device.acceptance_atomic_gap = 10000
payload = args.guest_binary.read_bytes()
digest = hashlib.sha256(payload).hexdigest()
encoded = base64.encodebytes(payload).decode("ascii")
guest_command = shlex.join([
    "/tmp/THLink_acceptance", "--case", args.case,
    "--host-node", str(args.host_node), "--device-node", str(args.device_node),
])
# The image's startup service executes m5 readfile as a shell script. Decode
# before switching CPUs so injection does not consume simulated timing cycles.
script = """#!/bin/bash
export PATH=/sbin:/usr/sbin:/bin:/usr/bin:/usr/local/bin
ulimit -c 0
printf '\\nTHLINK_ACCEPTANCE_STAGE=boot\\n'
setup_status=0
base64 -d > /tmp/THLink_acceptance <<'THLINK_BINARY_BASE64'
""" + encoded + """THLINK_BINARY_BASE64
if [ "$?" -ne 0 ]; then setup_status=2; fi
chmod 700 /tmp/THLink_acceptance || setup_status=2
""" + f"printf '%s  %s\\n' {shlex.quote(digest)} /tmp/THLink_acceptance | sha256sum -c - || setup_status=2\n" + """uname -a
numactl -H || setup_status=2
printf 'THLINK_ACCEPTANCE_READY\\n'
/tmp/THLink_acceptance --m5-exit
printf 'THLINK_ACCEPTANCE_STAGE=timing\\n'
if [ "$setup_status" -eq 0 ]; then
""" + "    " + guest_command + "\n    test_status=$?\n" + """else
    printf 'THLINK_ACCEPTANCE_SETUP_FAIL\\n'
    test_status=$setup_status
fi
printf 'THLINK_ACCEPTANCE_GUEST_RC=%s\\n' "$test_status"
/tmp/THLink_acceptance --m5-exit
exit "$test_status"
"""
board.set_kernel_disk_workload(
    kernel=KernelResource(local_path=str(args.kernel.resolve())),
    disk_image=DiskImageResource(local_path=str(args.disk_image.resolve())),
    readfile_contents=script,
    kernel_args=board.get_default_kernel_args() + ["idle=nomwait"] + args.kernel_arg,
)
phase = {"exits": 0, "switch_tick": None, "completion_tick": None}


def on_exit():
    for _ in range(args.boot_exits):
        phase["exits"] += 1
        yield False
    phase["exits"] += 1
    phase["switch_tick"] = int(m5.curTick())
    print(f"THLINK_ACCEPTANCE: switching {args.boot_cpu} to {args.test_cpu}", flush=True)
    processor.switch()
    m5.stats.reset()
    yield False
    phase["exits"] += 1
    phase["completion_tick"] = int(m5.curTick())
    yield True


simulator = SerialSimulator(board=board, on_exit_event={ExitEvent.EXIT: on_exit()})
print(f"THLINK_ACCEPTANCE: case={args.case} guest_sha256={digest}", flush=True)
simulator.run(max_ticks=args.max_ticks)
m5.stats.dump()
outdir = Path(m5.options.outdir)
console_paths = (outdir / "board.pc.com_1.device", outdir / "system.pc.com_1.device")
console = next((path for path in console_paths if path.exists()), console_paths[0])
text = console.read_text(errors="replace") if console.exists() else ""
case_passes = re.findall(r"^THLINK_CASE_PASS case=(\S+)(?:\s|$)", text, re.MULTILINE)
atomic_passes = re.findall(
    r"^THLINK_ATOMIC_PASS op=(ADD|AND|OR|XOR|CSWAP) width=(32|64)(?:\s|$)",
    text, re.MULTILINE,
)
expected_cases = list(CASES) if args.case == "all" else [args.case]
expected_atomics = {(operation, width) for operation in ("ADD", "AND", "OR", "XOR", "CSWAP")
                    for width in ("32", "64")} if "atomics" in expected_cases else set()
errors = []
if phase["exits"] != args.boot_exits + 2:
    errors.append("guest did not complete the boot/switch/test exit sequence")
if simulator.get_last_exit_event_cause() != "m5_exit instruction encountered":
    errors.append("simulation stopped before the guest completion exit")
if "THLINK_ACCEPTANCE_READY" not in text or "THLINK_ACCEPTANCE_STAGE=timing" not in text:
    errors.append("guest did not reach both boot and timing phases")
if re.findall(r"^THLINK_ACCEPTANCE_GUEST_RC=(\d+)\s*$", text, re.MULTILINE) != ["0"]:
    errors.append("guest executable or setup failed, or its exit status is missing")
if sorted(case_passes) != sorted(expected_cases):
    errors.append("guest case passes do not match the requested cases")
if set(atomic_passes) != expected_atomics or len(atomic_passes) != len(expected_atomics):
    errors.append("guest did not verify all requested atomic variants exactly once")
if "THLINK_CASE_FAIL" in text or "THLINK_ACCEPTANCE_SETUP_FAIL" in text:
    errors.append("guest reported a failed case or setup")
if args.case == "all" and "THLINK_SUITE_PASS cases=6 atomic_variants=10" not in text:
    errors.append("six-case suite completion marker is missing")
result = {
    "passed": not errors,
    "errors": errors,
    "case": args.case,
    "cases_passed": case_passes,
    "atomic_variants_passed": [f"{operation}{width}" for operation, width in atomic_passes],
    "guest_sha256": digest,
    "guest_console": str(console),
    "boot_cpu": args.boot_cpu,
    "test_cpu": args.test_cpu,
    "host_node": args.host_node,
    "device_node": args.device_node,
    "host_memory": args.host_memory,
    "device_memory": args.device_memory,
    "cause": simulator.get_last_exit_event_cause(),
    "tick": int(m5.curTick()),
    **phase,
}
(outdir / "acceptance-result.json").write_text(json.dumps(result, indent=2) + "\n")
print("THLINK_ACCEPTANCE_RESULT " + json.dumps(result, sort_keys=True), flush=True)
if errors:
    raise RuntimeError(f"Acceptance failed: {'; '.join(errors)}. See {console}")
