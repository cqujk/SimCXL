#!/usr/bin/env python3
"""Run the six THLink big-node guest acceptance tests with bounded execution.

Requires a gem5 X86 build using THLink_MESI_TWO_LEVEL, a bootable guest image,
and the static tests/THLink_tests/THLink_acceptance executable. The image must
execute m5 readfile during startup and expose host/device memory as NUMA nodes.
"""

import argparse
import datetime
import hashlib
import json
import math
import os
import signal
import subprocess
import sys
import time
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
CASES = (
    "load-store", "atomics", "dma-read", "dma-write",
    "coherence-host", "coherence-device",
)


def positive_seconds(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be a finite positive number")
    return number


def stop_process(process):
    if process is None or process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGINT)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def read_console(outdir):
    for name in ("board.pc.com_1.device", "system.pc.com_1.device"):
        path = outdir / name
        if path.exists():
            return path.read_text(errors="replace")
    return ""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gem5", type=Path, default=REPO / "build/THLink/gem5.opt")
    parser.add_argument("--kernel", type=Path, default=REPO / "vmlinux")
    parser.add_argument("--disk-image", type=Path, default=REPO / "parsec.img")
    parser.add_argument("--guest-binary", type=Path,
                        default=REPO / "tests/THLink_tests/THLink_acceptance")
    parser.add_argument("--outdir", type=Path)
    parser.add_argument("--case", choices=("all",) + CASES, default="all")
    parser.add_argument("--host-node", type=int, default=0)
    parser.add_argument("--device-node", type=int, default=1)
    parser.add_argument("--boot-cpu", choices=("KVM", "ATOMIC"), default="KVM")
    parser.add_argument("--test-cpu", choices=("TIMING", "O3"), default="TIMING")
    parser.add_argument("--cores", type=int, default=1)
    parser.add_argument("--host-memory", default="3GiB")
    parser.add_argument("--device-memory", default="2GiB")
    parser.add_argument("--clock", default="2.4GHz")
    parser.add_argument("--boot-exits", type=int, default=0)
    parser.add_argument("--max-ticks", type=int, default=300000000000000)
    parser.add_argument("--boot-timeout", type=positive_seconds, default=600)
    parser.add_argument("--test-timeout", type=positive_seconds, default=1200)
    parser.add_argument("--kernel-arg", action="append", default=[])
    args = parser.parse_args()
    for name in ("gem5", "kernel", "disk_image", "guest_binary"):
        path = getattr(args, name).resolve()
        if not path.is_file():
            parser.error(f"{name.replace('_', '-')} file does not exist: {path}")
        setattr(args, name, path)
    if not os.access(args.gem5, os.X_OK):
        parser.error(f"gem5 is not executable: {args.gem5}")
    if args.boot_cpu == "KVM" and not os.access("/dev/kvm", os.R_OK | os.W_OK):
        parser.error("KVM boot requires read/write access to /dev/kvm; --boot-cpu ATOMIC is available")
    if args.cores < 1 or args.max_ticks < 1 or args.boot_exits < 0:
        parser.error("cores and max-ticks must be positive; boot-exits must be nonnegative")
    if min(args.host_node, args.device_node) < 0 or args.host_node == args.device_node:
        parser.error("host and device nodes must be distinct nonnegative node IDs")
    timestamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    outdir = (args.outdir or REPO / f"output/validation/THLink-acceptance-{timestamp}-{os.getpid()}").resolve()
    try:
        outdir.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        parser.error(f"output directory already exists; choose a new path: {outdir}")
    command = [
        str(args.gem5), "--listener-mode=off", "-d", str(outdir),
        str(REPO / "configs/example/gem5_library/x86-THLink-acceptance.py"),
        "--kernel", str(args.kernel), "--disk-image", str(args.disk_image),
        "--guest-binary", str(args.guest_binary), "--case", args.case,
        "--host-node", str(args.host_node), "--device-node", str(args.device_node),
        "--boot-cpu", args.boot_cpu, "--test-cpu", args.test_cpu,
        "--cores", str(args.cores), "--host-memory", args.host_memory,
        "--device-memory", args.device_memory, "--clock", args.clock,
        "--boot-exits", str(args.boot_exits), "--max-ticks", str(args.max_ticks),
    ]
    for argument in args.kernel_arg:
        command.append(f"--kernel-arg={argument}")
    report = {
        "passed": False,
        "case": args.case,
        "command": command,
        "boot_timeout_seconds": args.boot_timeout,
        "test_timeout_seconds": args.test_timeout,
        "guest_sha256": hashlib.sha256(args.guest_binary.read_bytes()).hexdigest(),
        "resources": {name: {"path": str(getattr(args, name)),
                             "bytes": getattr(args, name).stat().st_size}
                      for name in ("gem5", "kernel", "disk_image", "guest_binary")},
    }
    start = time.monotonic()
    timing_start = None
    process = None
    previous_handler = signal.getsignal(signal.SIGTERM)

    def interrupted(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupted)
    print(f"THLink acceptance output: {outdir}", flush=True)
    try:
        with (outdir / "host.log").open("w") as log:
            process = subprocess.Popen(
                command, cwd=REPO, stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
            )
            while process.poll() is None:
                now = time.monotonic()
                console = read_console(outdir)
                if timing_start is None and "THLINK_ACCEPTANCE_STAGE=timing" in console:
                    timing_start = now
                    print(f"Guest switched to {args.test_cpu}; running {args.case}", flush=True)
                if timing_start is None and now - start > args.boot_timeout:
                    raise TimeoutError(f"guest did not start timing tests within {args.boot_timeout:g} seconds")
                if timing_start is not None and now - timing_start > args.test_timeout:
                    raise TimeoutError(f"guest timing tests exceeded {args.test_timeout:g} seconds")
                time.sleep(0.2)
            report["returncode"] = process.returncode
            result_path = outdir / "acceptance-result.json"
            if result_path.exists():
                report["guest_result"] = json.loads(result_path.read_text())
            if process.returncode != 0:
                raise RuntimeError(f"gem5 exited with status {process.returncode}; inspect host.log and guest console")
            result = report.get("guest_result")
            if not result or not result.get("passed"):
                raise RuntimeError("gem5 did not publish a successful acceptance result")
            if result.get("guest_sha256") != report["guest_sha256"] or result.get("case") != args.case:
                raise RuntimeError("result does not identify the requested executable and cases")
            report["passed"] = True
    except KeyboardInterrupt:
        report["error"] = "interrupted"
    except Exception as error:
        report["error"] = f"{type(error).__name__}: {error}"
    finally:
        stop_process(process)
        signal.signal(signal.SIGTERM, previous_handler)
        report["returncode"] = process.returncode if process is not None else None
        report["elapsed_seconds"] = round(time.monotonic() - start, 3)
        report["timing_started"] = timing_start is not None
        (outdir / "result.json").write_text(json.dumps(report, indent=2) + "\n")
    if report["passed"]:
        print(f"PASS: THLink {args.case}; report: {outdir / 'result.json'}")
        return 0
    print(f"FAIL: {report.get('error', 'unknown failure')}; report: {outdir / 'result.json'}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
