"""Validate a triangle of three gem5 processes with two adapters per process.

Run from the repository root::

    python3 tests/simbricks/multi_ethernet_runner.py --gem5 build/X86/gem5.opt

The six adapter endpoints must all pass the Ethernet byte/order/timing checks.
The connector dependencies are satisfied before each process is started; the
adapter InitManager must then complete all handshakes without deadlock. A late
third node and a pause during simulation must leave the event logs unchanged.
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

from ethernet_runner import MAX_LATENCY_PS, tail, validate_pair, validate_result


PREFIX = "SIMBRICKS_MULTI_ETHERNET_RESULT "
NODE_PASS = "SIMBRICKS MULTI ETHERNET NODE PASS"
EDGES = {"01": (0, 1), "02": (0, 2), "12": (1, 2)}


def wait_for_sockets(paths, processes, deadline):
    while not all(path.exists() for path in paths):
        if any(process.poll() is not None for process in processes):
            raise RuntimeError("node exited before dependent sockets were ready")
        if time.monotonic() >= deadline:
            raise RuntimeError("socket readiness timed out")
        time.sleep(0.01)


def run_triangle(binary, config, output, latency, case, timeout, late_delay, pause_ms):
    output.mkdir(parents=True, exist_ok=True)
    paths = [output / f"node{node}.log" for node in range(3)]
    logs = []
    processes = []
    deadline = time.monotonic() + timeout
    # Keeping AF_UNIX paths in /tmp also permits long output directory names.
    with tempfile.TemporaryDirectory(prefix="sb-triangle-") as channel_dir:
        channel_dir = Path(channel_dir)
        try:
            for path in paths:
                logs.append(path.open("w"))
            for node in range(3):
                if node == 1:
                    wait_for_sockets(
                        [channel_dir / "edge01.sock", channel_dir / "edge02.sock"],
                        processes, deadline,
                    )
                elif node == 2:
                    wait_for_sockets([channel_dir / "edge12.sock"], processes, deadline)
                    if case == "late-start":
                        start_after = time.monotonic() + late_delay
                        while time.monotonic() < start_after:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise RuntimeError("late third-node start timed out")
                            if any(p.poll() is not None for p in processes):
                                raise RuntimeError("node exited before third-node start")
                            time.sleep(min(0.01, remaining,
                                           max(0, start_after - time.monotonic())))
                command = [
                    str(binary), "--outdir=" + str(output / f"node{node}"),
                    str(config), "--node=" + str(node),
                    "--channel-dir=" + str(channel_dir),
                    "--latency-ps=" + str(latency),
                ]
                if node == 2 and case == "pause":
                    command.append("--pause-wall-ms=" + str(pause_ms))
                processes.append(subprocess.Popen(
                    command, stdout=logs[node], stderr=subprocess.STDOUT,
                    start_new_session=True,
                ))
            while any(process.poll() is None for process in processes):
                failed = [p.returncode for p in processes if p.poll() not in (None, 0)]
                if failed:
                    raise RuntimeError(f"gem5 node failed: exit codes {failed}")
                if time.monotonic() >= deadline:
                    raise RuntimeError("three-process Ethernet test timed out")
                time.sleep(0.01)
            if any(process.returncode != 0 for process in processes):
                raise RuntimeError("gem5 node exited unsuccessfully")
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
            details = "\n".join(f"{path}:\n{tail(path)}" for path in paths if path.exists())
            raise RuntimeError(f"{case}, latency={latency}: {error}\n{details}") from error
        finally:
            for log in logs:
                log.close()

    results = []
    for node, path in enumerate(paths):
        lines = path.read_text(errors="replace").splitlines()
        payloads = [line[len(PREFIX):] for line in lines if line.startswith(PREFIX)]
        if len(payloads) != 1 or NODE_PASS not in lines:
            raise RuntimeError(f"missing node result/PASS in {path}\n{tail(path)}")
        result = json.loads(payloads[0])
        expected_edges = {edge for edge, nodes in EDGES.items() if node in nodes}
        if (not isinstance(result, dict) or result.get("node") != node
                or not isinstance(result.get("edges"), dict)
                or set(result["edges"]) != expected_edges):
            raise RuntimeError(f"incorrect node/edge manifest in {path}: {result}")
        for edge, endpoint in result["edges"].items():
            role = EDGES[edge].index(node)
            validate_result(endpoint, role, latency, f"{path}, edge {edge}")
        results.append(result)
    for edge, nodes in EDGES.items():
        validate_pair([results[node]["edges"][edge] for node in nodes])
    return results


def main():
    repo = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gem5", type=Path, default=repo / "build/X86/gem5.opt")
    parser.add_argument("--output", type=Path, default=repo / "output/simbricks-multi-ethernet")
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
    config = Path(__file__).with_name("multi_ethernet.py").resolve()
    summary = []
    for latency in latencies:
        baseline = None
        for case in ("baseline", "late-start", "pause"):
            results = run_triangle(
                binary, config, output / str(latency) / case, latency, case,
                args.timeout, args.late_start_seconds, args.pause_wall_ms,
            )
            if baseline is None:
                baseline = results
            elif results != baseline:
                raise RuntimeError(
                    f"simulated event logs changed under {case}, latency={latency}"
                )
            summary.append({"latency_ps": latency, "case": case, "nodes": results})
    print(json.dumps({"tests": summary}, sort_keys=True))
    print("SIMBRICKS ETHERNET THREE-PROCESS PASS")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
