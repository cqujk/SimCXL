#!/usr/bin/env python3
"""Run two Linux hosts through an independent THLink switch and memory process.

Default TIMING + synchronization models virtual time conservatively from
startup.  --cpu KVM --no-sync is an optional, separate functional check.
The kernel and disk must be this project's custom Linux/parsec resources.
The default device reuses SimTHLink's native Type-3 controller and DDR5 media;
--device-backend simple selects the original direct-SimpleMemory baseline.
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


def write_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    temporary.replace(path)


def stop_processes(processes):
    for process in processes:
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGINT)
            except ProcessLookupError:
                pass
    deadline = time.monotonic() + 3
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


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gem5", type=Path, default=REPO / "build/X86/gem5.opt")
    parser.add_argument("--kernel", type=Path, default=REPO / "vmlinux")
    parser.add_argument("--disk-image", type=Path, default=REPO / "parsec.img")
    parser.add_argument("--outdir", type=Path)
    parser.add_argument("--timeout", type=positive_number, default=600)
    parser.add_argument("--cpu", choices=("TIMING", "KVM"), default="TIMING")
    parser.add_argument("--no-sync", dest="sync", action="store_false")
    parser.set_defaults(sync=True)
    parser.add_argument("--dram-size", default="512MiB")
    parser.add_argument("--THLink-size", default="32MiB")
    parser.add_argument("--device-backend", choices=("simTHLink", "simple"), default="simTHLink")
    parser.add_argument("--native-media", choices=("ddr", "simple"), default="ddr")
    parser.add_argument("--native-mode", choices=("asic", "fpga"), default="asic")
    parser.add_argument("--native-queue-size", type=int)
    parser.add_argument("--native-protocol-latency")
    parser.add_argument("--memory-latency", default="30ns",
                        help="SimpleMemory latency for the baseline or --native-media simple")
    parser.add_argument("--small-probe", action="store_true")
    parser.add_argument("--probe-binary", type=Path)
    parser.add_argument("--cc", default="cc")
    parser.add_argument("--no-trace", action="store_true")
    parser.add_argument("--link-latency", default="10ns")
    parser.add_argument("--sync-interval", default="10ns")
    parser.add_argument("--send-latency", default="10ns")
    parser.add_argument("--queue-depth", type=int, default=8)
    parser.add_argument("--ring-entries", type=int, default=64)
    parser.add_argument("--max-ticks", type=int, default=300000000000000)
    parser.add_argument("--boot-exits", type=int, default=1)
    parser.add_argument("--status-interval-ticks", type=int, default=0)
    parser.add_argument("--kernel-arg", action="append", default=[])
    options = parser.parse_args()
    if options.status_interval_ticks == 0:
        options.status_interval_ticks = 100000000 if options.sync else 10000000000
    if options.cpu == "KVM" and options.sync:
        parser.error("KVM is functional only; use --cpu KVM --no-sync")
    if min(options.queue_depth, options.ring_entries, options.max_ticks,
           options.status_interval_ticks) <= 0:
        parser.error("queue/ring/time limits must be positive")
    if options.ring_entries < 4 * options.queue_depth + 8:
        parser.error("ring-entries must be >= 4*queue-depth+8")
    if options.boot_exits < 0:
        parser.error("boot-exits must be nonnegative")
    if options.native_queue_size is not None and options.native_queue_size <= 0:
        parser.error("native-queue-size must be positive")
    if options.probe_binary and not options.small_probe:
        parser.error("--probe-binary requires --small-probe")
    if options.probe_binary and not options.probe_binary.is_file():
        parser.error(f"missing probe binary: {options.probe_binary}")
    for resource in (options.gem5, options.kernel, options.disk_image):
        if not resource.is_file():
            parser.error(f"missing resource: {resource}")
    if options.cpu == "KVM" and not os.access("/dev/kvm", os.R_OK | os.W_OK):
        parser.error("KVM requires read/write access to /dev/kvm")
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    outdir = (options.outdir or REPO / f"output/validation/THLink-fs-{stamp}-{os.getpid()}").resolve()
    outdir.mkdir(parents=True, exist_ok=False)
    roles = ("device", "switch", "host0", "host1")
    directories = {role: outdir / role for role in roles}
    for directory in directories.values():
        directory.mkdir()
    report = {
        "passed": False,
        "topology": "gem5 Linux host0 + host1 -> gem5 THLinkSwitch -> gem5 THLinkMemoryDevice",
        "cpu": options.cpu, "synchronized": options.sync,
        "functional_only": not options.sync,
        "dram_per_host": options.dram_size, "THLink_per_host": options.THLink_size,
        "device_backend": options.device_backend,
        "native_media": options.native_media if options.device_backend == "simTHLink" else None,
        "native_mode": options.native_mode if options.device_backend == "simTHLink" else None,
        "native_queue_size_override": options.native_queue_size,
        "native_protocol_latency_override": options.native_protocol_latency,
        "simple_media_latency": options.memory_latency,
        "small_probe": options.small_probe,
        "trace_enabled": not options.no_trace,
        "gem5_binary_stat": {
            "size": options.gem5.stat().st_size,
            "mtime_ns": options.gem5.stat().st_mtime_ns,
            "inode": options.gem5.stat().st_ino,
        },
        "commands": [],
    }
    processes = []
    logs = []
    start = time.monotonic()
    deadline = start + options.timeout
    previous_sigterm = signal.getsignal(signal.SIGTERM)

    def interrupted(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupted)
    print(f"THLink full-system topology output: {outdir}", flush=True)
    if not options.sync:
        print("Unsynchronized functional experiment: latency/throughput are not timing results.", flush=True)
    try:
        if options.small_probe:
            if options.probe_binary:
                options.probe_binary = options.probe_binary.resolve()
            else:
                options.probe_binary = outdir / "THLink-fabric-guest-probe"
                compile_command = [
                    options.cc, "-O2", "-static", "-std=c11", "-Wall", "-Wextra",
                    "-Werror", "-s", "-o", str(options.probe_binary),
                    str(REPO / "tests/THLink_tests/THLink_fabric_guest_probe.c"),
                ]
                report["guest_probe_compile_command"] = compile_command
                with (outdir / "guest-probe-build.log").open("w") as build_log:
                    subprocess.run(
                        compile_command, cwd=REPO, stdout=build_log,
                        stderr=subprocess.STDOUT, check=True,
                        timeout=min(60, options.timeout),
                    )
            probe_bytes = options.probe_binary.read_bytes()
            require(probe_bytes[:5] == b"\x7fELF\x02", "probe binary is not an ELF64 executable")
            report["guest_probe_binary"] = str(options.probe_binary)
            report["guest_probe_sha256"] = hashlib.sha256(probe_bytes).hexdigest()
        with tempfile.TemporaryDirectory(prefix="simTHLink-fs-fabric-") as temporary:
            channel_dir = Path(temporary)
            stop_file = outdir / "stop.tick"
            report["transport_directory"] = temporary
            common = [
                "--stop-file", str(stop_file), "--THLink-size", options.THLink_size,
                "--link-latency", options.link_latency,
                "--sync-interval", options.sync_interval,
                "--send-latency", options.send_latency,
                "--queue-depth", str(options.queue_depth),
                "--ring-entries", str(options.ring_entries),
                "--wall-timeout-ms", str(max(30000, int(options.timeout * 1000))),
                "--status-interval-ticks", str(options.status_interval_ticks),
            ]
            if not options.sync:
                common.append("--no-sync")
            if options.no_trace:
                common.append("--no-trace")
            for role in roles:
                command = [
                    str(options.gem5.resolve()), "--listener-mode=off",
                    "-d", str(directories[role]),
                ]
                if role in ("device", "switch"):
                    command += [
                        str(REPO / "configs/simbricks/THLink_fs_endpoint.py"),
                        "--role", role, "--channel-dir", str(channel_dir),
                    ]
                    if role == "device":
                        command += [
                            "--device-backend", options.device_backend,
                            "--native-media", options.native_media,
                            "--native-mode", options.native_mode,
                            "--memory-latency", options.memory_latency,
                        ]
                        if options.native_queue_size is not None:
                            command += ["--native-queue-size", str(options.native_queue_size)]
                        if options.native_protocol_latency is not None:
                            command += ["--native-protocol-latency", options.native_protocol_latency]
                else:
                    host_id = int(role[-1])
                    command += [
                        str(REPO / "configs/simbricks/THLink_fs_host.py"),
                        "--host-id", str(host_id),
                        "--socket", str(channel_dir / f"host{host_id}.sock"),
                        "--kernel", str(options.kernel.resolve()),
                        "--disk-image", str(options.disk_image.resolve()),
                        "--cpu", options.cpu, "--dram-size", options.dram_size,
                        "--max-ticks", str(options.max_ticks),
                        "--boot-exits", str(options.boot_exits),
                    ]
                    for argument in options.kernel_arg:
                        command.append(f"--kernel-arg={argument}")
                    if options.small_probe:
                        command += ["--small-probe", "--probe-binary", str(options.probe_binary)]
                command += common
                report["commands"].append({"role": role, "argv": command})
                log = (directories[role] / "host.log").open("w")
                logs.append(log)
                processes.append(subprocess.Popen(
                    command, cwd=REPO, stdout=log, stderr=subprocess.STDOUT,
                    start_new_session=True,
                ))
                # SimBricks connect() does not retry ENOENT.  Start every
                # connector only after its listener has created the socket;
                # a created socket may still be waiting for its handshake.
                listeners = (
                    [channel_dir / "device.sock"] if role == "device" else
                    [channel_dir / f"host{i}.sock" for i in range(2)] if role == "switch" else []
                )
                while listeners and not all(path.exists() for path in listeners):
                    require(time.monotonic() < deadline, f"{role} did not create listening sockets before timeout")
                    require(processes[-1].poll() is None, f"{role} failed before creating its sockets; inspect host.log")
                    time.sleep(0.01)
            while True:
                if time.monotonic() >= deadline:
                    raise TimeoutError("full-system fabric did not finish before the wall-clock deadline")
                for role, process in zip(roles, processes):
                    if process.poll() is not None:
                        raise RuntimeError(f"{role} exited before coordinated stop (rc={process.returncode}); inspect its host.log")
                guests = [load_json(directories[f"host{i}"] / "guest-result.json") for i in range(2)]
                statuses = {role: load_json(directories[role] / "status.json") for role in roles}
                if all(guest and guest.get("passed") and guest.get("frozen")
                       and guest.get("cpu_switched_out") for guest in guests):
                    if all(status and status.get("fabric", {}).get("idle") for status in statuses.values()):
                        # All sources are frozen and all business traffic is
                        # drained. Leave ample virtual-time slack for every
                        # synchronized endpoint to observe the stop file.
                        stop_tick = (
                            max(int(status["tick"]) for status in statuses.values())
                            + max(10000000000, 10 * options.status_interval_ticks)
                        ) if options.sync else 0
                        temporary_stop = stop_file.with_suffix(".tmp")
                        temporary_stop.write_text(str(stop_tick) + "\n")
                        temporary_stop.replace(stop_file)
                        report["coordinated_stop_tick"] = stop_tick
                        report["drain_status"] = statuses
                        break
                time.sleep(0.05)
            for role, process in zip(roles, processes):
                process.wait(timeout=max(0.01, deadline - time.monotonic()))
                require(process.returncode == 0, f"{role} failed after coordinated stop (rc={process.returncode})")
            results = {role: load_json(directories[role] / "result.json") for role in roles}
            require(all(results.values()), "a process did not produce final result.json")
            hosts = [results[f"host{i}"] for i in range(2)]
            switch = results["switch"]["fabric"]
            device = results["device"]["fabric"]
            for index, host in enumerate(hosts):
                require(host.get("passed") and host.get("frozen") and host.get("cpu_switched_out"), f"host{index} guest/freeze checks failed")
                require(not host.get("local_THLink_backing"), f"host{index} has local THLink backing")
                require(all(host.get(field, 0) > 0 for field in (
                    "roi_accepted", "roi_completed", "roi_reads", "roi_writes",
                )), f"host{index} ROI lacked remote reads/writes")
                fabric = host["fabric"]
                require(fabric.get("idle") and fabric.get("accepted", 0) == fabric.get("completed", -1), f"host{index} has outstanding requests")
            total = sum(host["fabric"]["accepted"] for host in hosts)
            require(total > 0, "the fabric saw no requests")
            require(switch.get("idle") and switch.get("requests") == switch.get("responses") == total, "switch request/response accounting mismatch")
            require(device.get("idle") and device.get("accepted") == device.get("completed") == total, "device request/response accounting mismatch")
            if options.device_backend == "simTHLink":
                native = results["device"].get("native")
                require(isinstance(native, dict) and native.get("backend") == "simTHLink",
                        "device did not report its native SimTHLink backend")
                require(native.get("cpu_count") == 0 and native.get("guest_os") is False,
                        "native memory device must not contain a CPU or guest OS")
                require(native.get("native_drain_complete") is True
                        and native.get("transport_quiesced") is True
                        and native.get("native_drain_method") == "m5.drain",
                        "native memory device did not finish its post-stop local media drain")
                require(native.get("native_drain_start_tick") == results["device"]["tick"]
                        and native.get("native_drain_end_tick", -1) >= results["device"]["tick"],
                        "native drain timing is inconsistent with the common fabric stop")
                counters = native.get("controller", {})
                require(counters.get("reqSendSucceed") == counters.get("rspSendSucceed")
                        == device.get("backend_requests") == device.get("backend_responses")
                        == total, "native Type-3 controller did not process every fabric transaction")
                channels = native.get("channels", [])
                expected_channels = 2 if options.native_media == "ddr" and options.native_mode == "asic" else 1
                require(len(channels) == expected_channels,
                        "native media channel count differs from its SimTHLink configuration")
                require(sum(channel.get("read_requests", 0) + channel.get("write_requests", 0)
                            for channel in channels) == total,
                        "native media request accounting mismatch")
                require(all(channel.get("read_requests", 0) + channel.get("write_requests", 0) > 0
                            for channel in channels), "a native media channel saw no traffic")
                if options.native_media == "ddr":
                    require(all(channel.get("media_read_bursts", 0)
                                + channel.get("media_write_bursts", 0) > 0
                                for channel in channels),
                            "a native DDR channel issued no real DRAM commands")
            for field in ("partition_reads", "partition_writes"):
                values = device.get(field, [])
                require(len(values) == 2 and all(value > 0 for value in values), f"both isolated partitions need nonzero {field}")
            require(all(result.get("stop_cause") == "THLink fabric coordinated stop" for result in results.values()), "a process missed the common stop")
            report["results"] = results
            report["passed"] = True
    except (Exception, KeyboardInterrupt) as error:
        report["error"] = f"{type(error).__name__}: {error}"
        print(report["error"], file=sys.stderr, flush=True)
    finally:
        stop_processes(processes)
        for log in logs:
            log.close()
        report["returncodes"] = {role: process.returncode for role, process in zip(roles, processes)}
        report["elapsed_seconds"] = time.monotonic() - start
        # Preserve partial evidence too: a timed-out Timing boot is not a
        # successful full-system integration result.
        report["partial_guest_results"] = {
            role: load_json(directories[role] / "guest-result.json")
            for role in ("host0", "host1")
        }
        report["partial_statuses"] = {
            role: load_json(directories[role] / "status.json") for role in roles
        }
        write_json(outdir / "summary.json", report)
        signal.signal(signal.SIGTERM, previous_sigterm)
    print("SIMBRICKS_THLink_FS_TOPOLOGY_RESULT " + json.dumps({
        "passed": report["passed"], "outdir": str(outdir),
        "elapsed_seconds": report["elapsed_seconds"],
        "error": report.get("error"),
    }, sort_keys=True), flush=True)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
