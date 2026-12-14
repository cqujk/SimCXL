#!/usr/bin/env python3
"""Run two independent SimTHLink Linux nodes and verify bidirectional ARP/ping.

Default: KVM, unsynchronized, 512 MiB local + 128 MiB THLink memory per node.
This checks functionality. For timing semantics use --cpu TIMING --sync;
booting a complete operating system with a timing CPU takes substantially longer.
"""

import argparse
import datetime
import json
import math
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]


def positive_number(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def load_json(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None


def stop_processes(processes):
    for process in processes:
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGINT)
            except ProcessLookupError:
                pass
    deadline = time.monotonic() + 5
    for process in processes:
        if process.poll() is None:
            try:
                process.wait(timeout=max(0.01, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
    for process in processes:
        process.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gem5", type=Path, default=REPO / "build/X86/gem5.opt")
    parser.add_argument("--kernel", type=Path, default=REPO / "vmlinux")
    parser.add_argument("--disk-image", type=Path, default=REPO / "parsec.img")
    parser.add_argument("--outdir", type=Path)
    parser.add_argument("--timeout", type=positive_number, default=600)
    parser.add_argument("--cpu", choices=("KVM", "TIMING"), default="KVM")
    parser.add_argument("--sync", action="store_true")
    parser.add_argument("--dram-size", default="512MiB")
    parser.add_argument("--THLink-size", default="128MiB")
    parser.add_argument("--is-asic", choices=("True", "False"), default="True")
    parser.add_argument("--link-latency", default="500ns")
    parser.add_argument("--sync-interval", default="500ns")
    parser.add_argument("--poll-interval", default="10us")
    parser.add_argument("--ping-attempts", type=int, default=30)
    parser.add_argument("--ping-count", type=int, default=3)
    parser.add_argument("--max-ticks", type=int, default=300000000000000)
    parser.add_argument("--THLink-smoke", action="store_true")
    parser.add_argument("--boot-exits", type=int, default=1)
    parser.add_argument("--kernel-arg", action="append", default=[])
    options = parser.parse_args()
    if options.sync and options.cpu != "TIMING":
        parser.error("--sync requires --cpu TIMING; KVM is functional only")
    if min(options.ping_attempts, options.ping_count, options.max_ticks) <= 0:
        parser.error("ping attempts, ping count, and max ticks must be positive")
    if options.boot_exits < 0:
        parser.error("--boot-exits must be nonnegative")
    for resource in (options.gem5, options.kernel, options.disk_image):
        if not resource.is_file():
            parser.error(f"resource does not exist: {resource}")
    if options.cpu == "KVM" and not os.access("/dev/kvm", os.R_OK | os.W_OK):
        parser.error("KVM requires read/write access to /dev/kvm; choose --cpu TIMING")
    timestamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    outdir = (
        options.outdir
        or REPO / f"output/validation/simbricks-fs-{timestamp}-{os.getpid()}"
    ).resolve()
    outdir.mkdir(parents=True, exist_ok=False)
    node_dirs = [outdir / f"node{node}" for node in range(2)]
    for node_dir in node_dirs:
        node_dir.mkdir()
    barrier = outdir / "release.json"
    ready_barrier = outdir / "ready-release.json"
    processes = []
    logs = []
    report = {
        "passed": False,
        "cpu": options.cpu,
        "synchronized": options.sync,
        "functional_test": True,
        "dram_per_node": options.dram_size,
        "THLink_per_node": options.THLink_size,
        "commands": [],
    }
    start = time.monotonic()
    deadline = start + options.timeout
    print(f"SimBricks full-system test output: {outdir}", flush=True)
    if options.cpu == "KVM":
        print(
            "KVM is an unsynchronized functional test. "
            "Guest latency and throughput are not timing measurements.",
            flush=True,
        )
    previous_sigterm = signal.getsignal(signal.SIGTERM)

    def interrupted(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupted)
    try:
        # Unix socket paths are limited to about 108 bytes. A short private
        # temporary directory also makes cleanup specific to this invocation.
        with tempfile.TemporaryDirectory(prefix="simTHLink-net-") as transport:
            socket = Path(transport) / "eth.sock"
            shm = Path(transport) / "eth.shm"
            report["transport_directory"] = transport
            for node in range(2):
                peer = 1 - node
                command = [
                    str(options.gem5.resolve()),
                    "--listener-mode=off",
                    "-d", str(node_dirs[node]),
                    str(REPO / "configs/simbricks/simTHLink_fs.py"),
                    "--node-id", str(node),
                    "--role", "listen" if node == 0 else "connect",
                    "--socket", str(socket),
                    "--shm", str(shm),
                    "--mac", f"02:00:00:00:00:{node + 1:02x}",
                    "--peer-mac", f"02:00:00:00:00:{peer + 1:02x}",
                    "--ip", f"192.0.2.{node + 1}/24",
                    "--peer-ip", f"192.0.2.{peer + 1}",
                    "--kernel", str(options.kernel.resolve()),
                    "--disk-image", str(options.disk_image.resolve()),
                    "--cpu", options.cpu,
                    "--dram-size", options.dram_size,
                    "--THLink-size", options.THLink_size,
                    "--is-asic", options.is_asic,
                    "--link-latency", options.link_latency,
                    "--sync-interval", options.sync_interval,
                    "--poll-interval", options.poll_interval,
                    "--ping-attempts", str(options.ping_attempts),
                    "--ping-count", str(options.ping_count),
                    "--max-ticks", str(options.max_ticks),
                    "--boot-exits", str(options.boot_exits),
                    "--completion-barrier", str(barrier),
                    "--barrier-timeout", str(options.timeout),
                ]
                if options.sync:
                    command.append("--sync")
                else:
                    command.extend(["--ready-barrier", str(ready_barrier)])
                if options.THLink_smoke:
                    command.append("--THLink-smoke")
                for argument in options.kernel_arg:
                    command.append(f"--kernel-arg={argument}")
                report["commands"].append(command)
                log = (node_dirs[node] / "host.log").open("w")
                logs.append(log)
                process = subprocess.Popen(
                    command,
                    cwd=REPO,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
                processes.append(process)
                if node == 0:
                    # The connector expects the listener's socket to exist.
                    while not socket.exists():
                        if process.poll() is not None:
                            raise RuntimeError("listener failed before creating its socket")
                        if time.monotonic() >= deadline:
                            raise TimeoutError("listener did not become ready")
                        time.sleep(0.05)

            released = False
            ready_released = options.sync
            while True:
                results = [load_json(path / "fs-result.json") for path in node_dirs]
                for node, process in enumerate(processes):
                    result = results[node]
                    if result is not None and not result.get("passed"):
                        raise RuntimeError(f"node {node} reported a failed guest test")
                    status = process.poll()
                    if status is not None and result is None:
                        # A process can publish its atomic result and exit
                        # between this iteration's read and poll calls.
                        result = load_json(node_dirs[node] / "fs-result.json")
                        results[node] = result
                    if status is not None and (status != 0 or result is None):
                        raise RuntimeError(f"node {node} exited before a successful result: {status}")
                if not ready_released:
                    ready_states = [load_json(path / "ready-status.json") for path in node_dirs]
                    if all(state and state.get("guest_ready") for state in ready_states):
                        temporary = ready_barrier.with_suffix(".tmp")
                        temporary.write_text(json.dumps({"nodes_ready": [0, 1]}) + "\n")
                        temporary.replace(ready_barrier)
                        ready_released = True
                if not released and all(result and result.get("passed") for result in results):
                    states = [load_json(path / "barrier-status.json") for path in node_dirs]
                    if not options.sync or all(states):
                        # Heartbeats are refreshed every 100 us of simulated
                        # time. Leave 10 ms before the common synchronized
                        # stop tick so both nodes observe the release first.
                        stop_tick = max(
                            int(state["tick"]) for state in states if state
                        ) + 10000000000 if options.sync else None
                        temporary = barrier.with_suffix(".tmp")
                        temporary.write_text(json.dumps({"stop_tick": stop_tick}) + "\n")
                        temporary.replace(barrier)
                        released = True
                if all(process.poll() is not None for process in processes):
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"two-node simulation exceeded {options.timeout:g} seconds")
                time.sleep(0.05)

            report["nodes"] = [load_json(path / "fs-result.json") for path in node_dirs]
            report["returncodes"] = [process.returncode for process in processes]
            if not released or not all(result and result.get("passed") for result in report["nodes"]):
                raise RuntimeError("both nodes must complete the ARP and ICMP checks")
            if not all(result.get("barrier_completed") for result in report["nodes"]):
                raise RuntimeError("both nodes must leave the completion barrier successfully")
            if any(code != 0 for code in report["returncodes"]):
                raise RuntimeError("one or more gem5 processes exited unsuccessfully")
            report["passed"] = True
    except KeyboardInterrupt:
        report["error"] = "interrupted"
    except Exception as error:
        report["error"] = f"{type(error).__name__}: {error}"
    finally:
        stop_processes(processes)
        signal.signal(signal.SIGTERM, previous_sigterm)
        for log in logs:
            log.close()
        report["returncodes"] = [process.returncode for process in processes]
        report["nodes"] = [load_json(path / "fs-result.json") for path in node_dirs]
        report["elapsed_seconds"] = round(time.monotonic() - start, 3)
        (outdir / "result.json").write_text(json.dumps(report, indent=2) + "\n")
    if report["passed"]:
        print(f"PASS: both Linux nodes resolved ARP and received ping replies; {outdir / 'result.json'}")
        return 0
    print(f"FAIL: {report.get('error', 'incomplete test')}; inspect {outdir}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
