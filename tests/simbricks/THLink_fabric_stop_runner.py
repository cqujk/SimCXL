"""Verify a common future stop Tick across four synchronized THLink gem5 processes.

The existing deterministic traffic finishes first. Once every process reports
an idle fabric after 20us, this runner publishes a plain-text absolute Tick one
millisecond beyond the largest observed Tick. Every process must complete its
test and exit at exactly that Tick with the coordinated-stop cause.
"""

import argparse
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

from THLink_fabric_runner import (
    BASE,
    PASS,
    PREFIX,
    ROLES,
    add_backend_arguments,
    backend_arguments,
    is_native,
    minimum_ring,
    read_trace,
    tail,
    validate_initial_trace,
    validate_models,
    validate_native_backend,
    validate_tester,
    wait_until,
)


def terminate(processes):
    for process in processes.values():
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    for process in processes.values():
        process.wait()


def main(argv=None):
    repo = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gem5", type=Path, default=repo / "build/X86/gem5.opt")
    parser.add_argument("--output", type=Path,
                        default=repo / "output/validation/THLink-fabric-coordinated-stop")
    parser.add_argument("--queue-depth", type=int, default=2)
    parser.add_argument("--transactions", type=int, default=16)
    parser.add_argument("--minimum-tick", type=int, default=None)
    parser.add_argument("--stop-lead-ticks", type=int, default=1000000000)
    parser.add_argument("--timeout", type=float, default=120.0)
    add_backend_arguments(parser)
    args = parser.parse_args(argv)
    if args.minimum_tick is None:
        args.minimum_tick = 50000000 if is_native(args) else 20000000
    if args.native_queue_size is not None and args.native_queue_size < 1:
        parser.error("native-queue-size must be positive")
    if is_native(args) and args.native_media == "ddr" and args.native_mode == "asic" and args.transactions < 3:
        parser.error("native DDR5 channel coverage requires at least 3 transactions")
    if not 1 <= args.queue_depth <= 256 or not 1 <= args.transactions <= 1024:
        parser.error("queue-depth must be [1,256]; transactions must be [1,1024]")
    if args.minimum_tick < 20000000 or args.stop_lead_ticks < 1000000000:
        parser.error("minimum-tick must be >=20us and stop-lead-ticks must be >=1ms")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("timeout must be finite and positive")
    binary = args.gem5.resolve()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        parser.error(f"gem5 executable is missing or not executable: {binary}")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    stop_file = output / "common.stop"
    stop_file.unlink(missing_ok=True)
    for role in ROLES:
        for name in ("status.json", "result.json"):
            (output / role / name).unlink(missing_ok=True)
    config = Path(__file__).with_name("THLink_fabric.py").resolve()
    ring = minimum_ring(args.queue_depth, 10000)
    commands, logs, processes = {}, {}, {}
    deadline = time.monotonic() + args.timeout
    with tempfile.TemporaryDirectory(prefix="sb-THLink-stop-") as private:
        channel = Path(private)
        topology = {
            "nodes": list(ROLES),
            "edges": [["host0", "switch"], ["host1", "switch"], ["switch", "device"]],
            "window_base": BASE,
            "window_size_per_host": 16 * 1024 * 1024,
            "queue_depth": args.queue_depth,
            "ring_entries": ring,
            "link_latency_ps": 10000,
            "sync_interval_ps": 10000,
            "minimum_observed_tick": args.minimum_tick,
            "stop_lead_ticks": args.stop_lead_ticks,
            "stop_file": str(stop_file),
            "device_backend": args.device_backend,
            "native_mode": args.native_mode if is_native(args) else None,
            "native_media": args.native_media if is_native(args) else None,
        }
        (output / "topology.json").write_text(json.dumps(topology, indent=2) + "\n")
        try:
            for role in ROLES:
                if role == "switch":
                    wait_until(lambda: (channel / "device.sock").exists(),
                               list(processes.values()), deadline, "device listener")
                elif role == "host0":
                    wait_until(lambda: all((channel / f"host{i}.sock").exists() for i in range(2)),
                               list(processes.values()), deadline, "switch listeners")
                command = [str(binary), f"--outdir={output / role}", str(config),
                           f"--role={'host' if role.startswith('host') else role}",
                           f"--channel-dir={channel}", f"--queue-depth={args.queue_depth}",
                           f"--ring-entries={ring}", f"--transactions={args.transactions}",
                           f"--stop-file={stop_file}", "--external-stop",
                           "--status-interval-ticks=1000000",
                           f"--wall-timeout-ms={int(args.timeout * 1000)}"]
                command.extend(backend_arguments(args))
                if role.startswith("host"):
                    command.append(f"--host-id={role[-1]}")
                commands[role] = command
                (output / "commands.json").write_text(json.dumps(commands, indent=2) + "\n")
                logs[role] = (output / f"{role}.log").open("w")
                processes[role] = subprocess.Popen(command, stdout=logs[role],
                                                    stderr=subprocess.STDOUT,
                                                    start_new_session=True)

            while True:
                if any(p.poll() is not None for p in processes.values()):
                    raise RuntimeError("gem5 process exited before coordinated stop was published")
                if time.monotonic() >= deadline:
                    raise RuntimeError("timed out waiting for all four idle status snapshots")
                statuses = {}
                for role in ROLES:
                    try:
                        statuses[role] = json.loads((output / role / "status.json").read_text())
                    except FileNotFoundError:
                        pass
                if len(statuses) == len(ROLES) and all(
                    status.get("tick", 0) >= args.minimum_tick
                    and status.get("fabric", {}).get("idle") is True
                    for status in statuses.values()
                ):
                    snapshots = {role: {"model": value["fabric"]} for role, value in statuses.items()}
                    if "native_backend" in statuses["device"]:
                        snapshots["device"]["native_backend"] = statuses["device"]["native_backend"]
                    validate_models(snapshots, args.transactions, args.queue_depth)
                    validate_native_backend(snapshots, args.transactions, args, final=False)
                    stop_tick = max(status["tick"] for status in statuses.values()) + args.stop_lead_ticks
                    (output / "pre-stop-status.json").write_text(json.dumps(statuses, indent=2) + "\n")
                    temporary = output / "common.stop.tmp"
                    temporary.write_text(str(stop_tick) + "\n")
                    temporary.replace(stop_file)
                    break
                time.sleep(0.005)

            while any(p.poll() is None for p in processes.values()):
                failed = {role: p.returncode for role, p in processes.items()
                          if p.poll() not in (None, 0)}
                if failed:
                    raise RuntimeError(f"gem5 process failed after stop publication: {failed}")
                if time.monotonic() >= deadline:
                    raise RuntimeError("timed out waiting for the common future stop Tick")
                time.sleep(0.005)
            if any(p.returncode for p in processes.values()):
                raise RuntimeError("a gem5 process did not exit cleanly")
        except BaseException as error:
            terminate(processes)
            for log in logs.values():
                log.flush()
            detail = "\n".join(f"{role}:\n{tail(output / (role + '.log'))}" for role in logs)
            raise RuntimeError(f"coordinated-stop test failed: {error}\n{detail}") from error
        finally:
            for log in logs.values():
                log.close()

    results, traces = {}, {}
    for role in ROLES:
        path = output / f"{role}.log"
        lines = path.read_text(errors="replace").splitlines()
        payloads = [line[len(PREFIX):] for line in lines if line.startswith(PREFIX)]
        if len(payloads) != 1 or PASS not in lines:
            raise RuntimeError(f"{role}: missing unique result/PASS\n{tail(path)}")
        result = json.loads(payloads[0])
        if result.get("stop_tick") != stop_tick or result.get("cause") != "THLink fabric coordinated stop":
            raise RuntimeError(f"{role}: did not stop at the agreed Tick/cause: {result}")
        if role.startswith("host"):
            validate_tester(result.get("tester", {}), int(role[-1]), args.transactions,
                            stop_tick, args.queue_depth, args)
        results[role] = result
        traces[role] = read_trace(output / role / "fabric.jsonl")
    validate_models(results, args.transactions, args.queue_depth)
    validate_native_backend(results, args.transactions, args)
    validate_initial_trace(traces, args.queue_depth, args)
    verified = {
        "verified": True,
        "common_stop_tick": stop_tick,
        "cause": "THLink fabric coordinated stop",
        "pre_stop_status": statuses,
        "results": results,
    }
    (output / "verified.json").write_text(json.dumps(verified, indent=2, sort_keys=True) + "\n")
    print(json.dumps({"stop_tick": stop_tick, "roles": list(ROLES), "verified": True}))
    print("SIMBRICKS THLink FABRIC COORDINATED STOP PASS")
    return verified


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
