"""Run deterministic Ethernet tests using two real gem5 processes.

Example from the repository root::

    python3 tests/simbricks/ethernet_runner.py --gem5 build/X86/gem5.opt

No guest kernel, disk image, or network simulator is needed. Each latency is
tested normally, with a late connector, and with a pause inside one simulated
endpoint. Event logs must match exactly across these real-time variations.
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


PREFIX = "SIMBRICKS_ETHERNET_RESULT "
ENDPOINT_PASS = "SIMBRICKS ETHERNET ENDPOINT PASS"
MAX_LATENCY_PS = ((1 << 64) - 1) // 12


def send_ticks(latency):
    return [latency, latency, latency, latency + 1,
            3 * latency - 1, 3 * latency + 1, 7 * latency + 3]


def packet_length(index):
    return (1514, 1536)[index - 5] if index >= 5 else 64 + index * 17


def validate_result(result, role, latency, path):
    """Check the endpoint manifest independently of its printed PASS."""
    counts = {"role": role, "sent": 7, "received": 7, "send_completions": 7,
              "start_tick": 0, "stop_tick": 12 * latency, "latency_ps": latency}
    if not isinstance(result, dict) or any(result.get(k) != v for k, v in counts.items()):
        raise RuntimeError(f"incomplete endpoint result in {path}: {result}")
    events = result.get("events")
    if not isinstance(events, list) or len(events) != 14:
        raise RuntimeError(f"incomplete event log in {path}")
    for kind in ("tx", "rx"):
        selected = [event for event in events if isinstance(event, dict)
                    and event.get("kind") == kind]
        if len(selected) != 7:
            raise RuntimeError(f"missing {kind} events in {path}")
        for index, (event, sent_at) in enumerate(zip(selected, send_ticks(latency))):
            expected_tick = sent_at + (latency if kind == "rx" else 0)
            if (event.get("index") != index or event.get("tick") != expected_tick
                    or event.get("length") != packet_length(index)
                    or not isinstance(event.get("checksum"), int)):
                raise RuntimeError(f"incorrect {kind} event in {path}: {event}")
    ticks = [event["tick"] for event in events]
    if ticks != sorted(ticks):
        raise RuntimeError(f"event log moved backwards in time in {path}")


def validate_pair(results):
    for role in (0, 1):
        sent = [event for event in results[role]["events"] if event["kind"] == "tx"]
        received = [event for event in results[1 - role]["events"] if event["kind"] == "rx"]
        if any(a["checksum"] != b["checksum"] for a, b in zip(sent, received)):
            raise RuntimeError(f"peer payload checksums disagree for role {role}")


def tail(path):
    return "\n".join(path.read_text(errors="replace").splitlines()[-18:])


def run_pair(binary, config, output, latency, case, timeout, late_delay, pause_ms):
    output.mkdir(parents=True, exist_ok=True)
    log_paths = [output / f"role{role}.log" for role in (0, 1)]
    processes = []
    logs = []
    deadline = time.monotonic() + timeout
    # Short /tmp paths stay below the AF_UNIX pathname limit.
    with tempfile.TemporaryDirectory(prefix="sb-eth-") as channel_dir:
        socket_path = Path(channel_dir) / "eth.sock"
        shm_path = Path(channel_dir) / "eth.shm"
        try:
            # Truncate both logs even if the listener fails before role 1 is
            # spawned, so diagnostics cannot include a stale previous result.
            for path in log_paths:
                logs.append(path.open("w"))
            for role in (0, 1):
                if role == 1:
                    while not socket_path.exists():
                        if processes[0].poll() is not None:
                            raise RuntimeError("listener exited before creating its socket")
                        if time.monotonic() >= deadline:
                            raise RuntimeError("listener socket readiness timed out")
                        time.sleep(0.01)
                    if case == "late-start":
                        start_after = time.monotonic() + late_delay
                        while time.monotonic() < start_after:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise RuntimeError("late connector start timed out")
                            if processes[0].poll() is not None:
                                raise RuntimeError("listener exited before connector start")
                            time.sleep(min(0.01, remaining,
                                           max(0, start_after - time.monotonic())))
                command = [
                    str(binary),
                    "--outdir=" + str(output / f"role{role}"),
                    str(config),
                    "--role=" + str(role),
                    "--socket=" + str(socket_path),
                    "--shm=" + str(shm_path),
                    "--latency-ps=" + str(latency),
                ]
                if case == "pause" and role == 1:
                    command.append("--pause-wall-ms=" + str(pause_ms))
                processes.append(
                    subprocess.Popen(
                        command, stdout=logs[role], stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
                )
            while any(process.poll() is None for process in processes):
                failed = [p.returncode for p in processes if p.poll() not in (None, 0)]
                if failed:
                    raise RuntimeError(f"gem5 endpoint failed: exit codes {failed}")
                if time.monotonic() >= deadline:
                    raise RuntimeError("two-process Ethernet test timed out")
                time.sleep(0.01)
            if any(process.returncode != 0 for process in processes):
                raise RuntimeError("gem5 endpoint exited unsuccessfully")
        except BaseException as error:
            for process in processes:
                if process.poll() is None:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            for process in processes:
                process.wait()
            for log in logs:
                log.flush()
            details = "\n".join(
                f"{path}:\n{tail(path)}" for path in log_paths if path.exists()
            )
            raise RuntimeError(f"{case}, latency={latency}: {error}\n{details}") from error
        finally:
            for log in logs:
                log.close()

    results = []
    for role, path in enumerate(log_paths):
        lines = path.read_text(errors="replace").splitlines()
        payloads = [line[len(PREFIX):] for line in lines if line.startswith(PREFIX)]
        if len(payloads) != 1 or ENDPOINT_PASS not in lines:
            raise RuntimeError(f"missing endpoint result/PASS in {path}\n{tail(path)}")
        result = json.loads(payloads[0])
        validate_result(result, role, latency, path)
        results.append(result)
    validate_pair(results)
    return results


def main():
    repo = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gem5", type=Path, default=repo / "build/X86/gem5.opt")
    parser.add_argument("--output", type=Path, default=repo / "output/simbricks-ethernet")
    parser.add_argument("--latencies-ps", default="1000,500000")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--late-start-seconds", type=float, default=0.2)
    parser.add_argument("--pause-wall-ms", type=int, default=200)
    args = parser.parse_args()
    try:
        latencies = [int(value) for value in args.latencies_ps.split(",")]
    except ValueError:
        parser.error("latencies must be comma-separated integers in picoseconds")
    if not latencies or any(not 16 <= value <= MAX_LATENCY_PS for value in latencies):
        parser.error("latency must be at least 16 ps and 12 * latency must fit in Tick")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("timeout must be finite and positive")
    if not math.isfinite(args.late_start_seconds) or args.late_start_seconds < 0:
        parser.error("late-start delay must be finite and nonnegative")
    if not 0 <= args.pause_wall_ms < (1 << 32):
        parser.error("pause must fit in an unsigned 32-bit millisecond count")
    binary = args.gem5.resolve()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        parser.error(f"gem5 executable does not exist or is not executable: {binary}")
    output = args.output.resolve()
    config = Path(__file__).with_name("ethernet.py").resolve()
    summary = []
    for latency in latencies:
        baseline = None
        for case in ("baseline", "late-start", "pause"):
            results = run_pair(
                binary, config, output / str(latency) / case, latency, case,
                args.timeout, args.late_start_seconds, args.pause_wall_ms,
            )
            if baseline is None:
                baseline = results
            elif results != baseline:
                raise RuntimeError(
                    f"simulated event logs changed under {case}, latency={latency}"
                )
            summary.append({"latency_ps": latency, "case": case, "endpoints": results})
    print(json.dumps({"tests": summary}, sort_keys=True))
    print("SIMBRICKS ETHERNET TWO-PROCESS PASS")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
