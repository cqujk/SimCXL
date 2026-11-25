"""Validate SimBricksMem against a real, external BasicMem process.

Example from the repository root::

    python3 tests/simbricks/memory_runner.py --gem5 build/X86/gem5.opt

The gem5 MemTest validates returned bytes against its reference data. Both
simulated time and real elapsed time are bounded, and all child processes are
reaped on success, failure, timeout, or interruption.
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


MEMORY_SIZE = 16 * 1024 * 1024
RESULT_PREFIX = "SIMBRICKS_MEMORY_RESULT "
ENDPOINT_PASS = "SIMBRICKS MEMORY ENDPOINT PASS"


def tail(path):
    return "\n".join(path.read_text(errors="replace").splitlines()[-24:])


def signal_group(process, number):
    if process.poll() is None:
        try:
            os.killpg(process.pid, number)
        except ProcessLookupError:
            pass


def main():
    repo = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gem5", type=Path, default=repo / "build/X86/gem5.opt")
    parser.add_argument(
        "--basicmem", type=Path,
        default=repo.parent / "simbricks/.simulators/mem/bin/simb_mem_basicmem",
    )
    parser.add_argument("--output", type=Path, default=repo / "output/simbricks-memory")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--latency-ps", type=int, default=500000)
    parser.add_argument("--loads", type=int, default=10000)
    parser.add_argument("--interval-cycles", type=int, default=50)
    parser.add_argument("--max-ticks", type=int, default=10000000000)
    args = parser.parse_args()
    if not math.isfinite(args.timeout) or min(
        args.timeout, args.latency_ps, args.loads, args.max_ticks
    ) <= 0:
        parser.error("timeout, latency, loads, and tick limit must be positive")
    if args.interval_cycles < 20:
        parser.error("use an injection interval of at least 20 cycles")
    gem5 = args.gem5.resolve()
    basicmem = args.basicmem.resolve()
    for binary in (gem5, basicmem):
        if not binary.is_file() or not os.access(binary, os.X_OK):
            parser.error(f"executable does not exist or is not executable: {binary}")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    log_paths = [output / "basicmem.log", output / "gem5.log"]
    processes = []
    logs = []
    deadline = time.monotonic() + args.timeout
    cleanup = "peer-termination"
    with tempfile.TemporaryDirectory(prefix="sb-mem-") as channel_dir:
        socket_path = Path(channel_dir) / "mem.sock"
        shm_path = Path(channel_dir) / "mem.shm"
        try:
            memory_log = log_paths[0].open("w")
            logs.append(memory_log)
            memory = subprocess.Popen(
                [
                    str(basicmem), str(MEMORY_SIZE), "0", "0",
                    str(socket_path), str(shm_path), "1", "0",
                    str(args.latency_ps), str(args.latency_ps),
                ],
                stdout=memory_log, stderr=subprocess.STDOUT, start_new_session=True,
            )
            processes.append(memory)
            while not socket_path.exists():
                if memory.poll() is not None:
                    raise RuntimeError("BasicMem exited before creating its socket")
                if time.monotonic() >= deadline:
                    raise RuntimeError("BasicMem socket readiness timed out")
                time.sleep(0.01)
            gem5_log = log_paths[1].open("w")
            logs.append(gem5_log)
            endpoint = subprocess.Popen(
                [
                    str(gem5), "--outdir=" + str(output / "gem5"),
                    str(Path(__file__).with_name("memory.py").resolve()),
                    "--socket=" + str(socket_path),
                    "--latency-ps=" + str(args.latency_ps),
                    "--loads=" + str(args.loads),
                    "--interval-cycles=" + str(args.interval_cycles),
                    "--max-ticks=" + str(args.max_ticks),
                ],
                stdout=gem5_log, stderr=subprocess.STDOUT, start_new_session=True,
            )
            processes.append(endpoint)
            while endpoint.poll() is None:
                if memory.poll() is not None:
                    # A clean memory shutdown may race with gem5's final exit.
                    # Allow that only after the endpoint has printed its PASS.
                    gem5_log.flush()
                    if ENDPOINT_PASS not in log_paths[1].read_text(errors="replace"):
                        raise RuntimeError("BasicMem exited while gem5 was still testing")
                    if memory.returncode != 0:
                        raise RuntimeError(f"BasicMem failed: exit code {memory.returncode}")
                if time.monotonic() >= deadline:
                    raise RuntimeError("synchronized memory test timed out")
                time.sleep(0.01)
            if endpoint.returncode != 0:
                raise RuntimeError(f"gem5 failed: exit code {endpoint.returncode}")
            gem5_log.flush()
            lines = log_paths[1].read_text(errors="replace").splitlines()
            payloads = [line[len(RESULT_PREFIX):] for line in lines if line.startswith(RESULT_PREFIX)]
            if len(payloads) != 1 or ENDPOINT_PASS not in lines:
                raise RuntimeError("gem5 did not report exactly one verified result and PASS")
            result = json.loads(payloads[0])
            counts = result.get("counts", {})
            if (
                result.get("cause") != "maximum number of loads reached"
                or result.get("expected_loads") != args.loads
                or result.get("memory_size") != MEMORY_SIZE
                or result.get("latency_ps") != args.latency_ps
                or result.get("synchronized") is not True
                or counts.get("reads", 0) < args.loads
                or counts.get("writes", 0) <= 0
                or counts.get("atomics") != 0
                or not 0 < result.get("stop_tick", 0) < args.max_ticks
            ):
                raise RuntimeError(f"Incomplete memory validation: {result}")
            # Current BasicMem versions exit when the peer closes. Also support
            # a long-running service version, but require a clean controlled
            # shutdown rather than silently abandoning it in the background.
            grace = min(1.0, max(0.01, deadline - time.monotonic()))
            try:
                memory.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                cleanup = "sigint-after-verified-result"
                signal_group(memory, signal.SIGINT)
                try:
                    memory.wait(timeout=min(2.0, max(0.01, deadline - time.monotonic())))
                except subprocess.TimeoutExpired as error:
                    raise RuntimeError("BasicMem did not stop after SIGINT") from error
            allowed = (0, -signal.SIGINT) if cleanup.startswith("sigint") else (0,)
            if memory.returncode not in allowed:
                raise RuntimeError(f"BasicMem failed during shutdown: exit code {memory.returncode}")
            result["basicmem_exit_code"] = memory.returncode
            result["basicmem_shutdown"] = cleanup
        except BaseException as error:
            for process in processes:
                signal_group(process, signal.SIGKILL)
            for process in processes:
                process.wait()
            for log in logs:
                log.flush()
            details = "\n".join(f"{path}:\n{tail(path)}" for path in log_paths if path.exists())
            raise RuntimeError(f"Memory test failed: {error}\n{details}") from error
        finally:
            for log in logs:
                log.close()
    (output / "result.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(json.dumps(result, sort_keys=True))
    print("SIMBRICKS MEMORY TWO-PROCESS PASS")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
