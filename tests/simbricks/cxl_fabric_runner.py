"""Launch and verify two gem5 hosts -> gem5 CXL switch -> gem5 memory device.

The device uses real gem5 SimpleMemory. Each host writes different bytes to the
same HPAs, then checks every returned byte. Depth-one and depth-two runs force
native timing-port retries and credit backpressure. Delayed startup and a live
wall-clock pause must not change virtual traces or results.
"""

import argparse
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time


PREFIX = "SIMBRICKS_CXL_FABRIC_RESULT "
PASS = "SIMBRICKS CXL FABRIC NODE PASS"
BASE = 0x100000000
ROLES = ("device", "switch", "host0", "host1")
MODEL_EVENTS = ("host_", "switch_", "device_")
LINK_LATENCY_PS = 10000


def latency_ps(value):
    """Parse a CLI latency exactly, without depending on gem5's Python module."""
    match = re.fullmatch(r"(\d+(?:\.\d*)?|\.\d+)\s*(ps|ns|us|ms|s)", value)
    if not match:
        raise ValueError("sync-interval must include a ps/ns/us/ms/s unit")
    scales = {"ps": 1, "ns": 1000, "us": 1000000, "ms": 1000000000, "s": 1000000000000}
    ticks = Decimal(match[1]) * scales[match[2]]
    if ticks != ticks.to_integral_value():
        raise ValueError("sync-interval must be an integer number of picoseconds")
    return int(ticks)


def minimum_ring(depth, interval):
    return 4 * depth + 8 + (LINK_LATENCY_PS - 1) // interval


def tail(path, lines=30):
    return "\n".join(path.read_text(errors="replace").splitlines()[-lines:])


def wait_until(ready, processes, deadline, description):
    while not ready():
        if any(p.poll() is not None for p in processes):
            raise RuntimeError(f"process exited while waiting for {description}")
        if time.monotonic() >= deadline:
            raise RuntimeError(f"timed out waiting for {description}")
        time.sleep(0.005)


def validate_tester(result, host, transactions, stop_tick, depth):
    expected = {
        "host": host,
        "start_tick": 0,
        "stop_tick": stop_tick,
        "sent": 1 + 2 * transactions,
        "initial_completed": 1,
        "writes_completed": transactions,
        "reads_completed": transactions,
        "outstanding": 0,
        "response_rejects": 1,
        "response_retries": 1,
    }
    for key, value in expected.items():
        if result.get(key) != value:
            raise RuntimeError(f"host{host}: {key}={result.get(key)}, expected {value}")
    if depth >= 2 and result.get("first_response") != 220000 + host * 10000:
        raise RuntimeError(f"host{host}: incorrect first response time")
    if not 1 <= result.get("max_outstanding", 0) <= depth:
        raise RuntimeError(f"host{host}: invalid outstanding-request bound")
    if transactions > depth and (
        result.get("rejected", 0) < 1 or result.get("retries", 0) < 1
    ):
        raise RuntimeError(f"host{host}: timing request retry path was not exercised")
    events = result.get("events", [])
    for phase, count in (("initial", 1), ("write", transactions), ("read", transactions)):
        for kind in ("tx", "rx"):
            found = [e for e in events if e.get("kind") == kind and e.get("phase") == phase]
            if len(found) != count or sorted(e["index"] for e in found) != list(range(count)):
                raise RuntimeError(f"host{host}: missing/duplicated {phase} {kind} events")
    if any(e.get("length") != 64 for e in events):
        raise RuntimeError(f"host{host}: incorrect test transaction length")


def read_trace(path):
    records = []
    for line in path.read_text().splitlines():
        record = json.loads(line)
        if record.get("event", "").startswith(MODEL_EVENTS):
            records.append(record)
    if not records:
        raise RuntimeError(f"missing model events in {path}")
    return records


def validate_initial_trace(traces, depth):
    if depth < 2:
        return
    for host in range(2):
        shift = host * 10000
        expectations = {
            "host_accept": (f"host{host}", [100000]),
            "host_request_send": (f"host{host}", [100000]),
            "switch_request_recv": ("switch", [110000]),
            "switch_tx_start": ("switch", [120000 + shift, 200000 + shift]),
            "switch_request_send": ("switch", [130000 + shift]),
            "device_request_recv": ("device", [140000 + shift]),
            "device_backend_send": ("device", [140000 + shift]),
            "device_backend_response": ("device", [170000 + shift]),
            "device_response_send": ("device", [180000 + shift]),
            "switch_response_recv": ("switch", [190000 + shift]),
            "switch_response_send": ("switch", [210000 + shift]),
            "host_response_recv": (f"host{host}", [220000 + shift]),
            "host_complete": (f"host{host}", [220000 + shift]),
        }
        for event, (role, ticks) in expectations.items():
            actual = [r["tick"] for r in traces[role]
                      if r.get("event") == event and r.get("host") == host
                      and r.get("address") == BASE]
            if actual != ticks:
                raise RuntimeError(
                    f"initial host{host} {event}: ticks={actual}, expected={ticks}"
                )


def validate_models(results, transactions, depth):
    per_host = 1 + 2 * transactions
    for role, result in results.items():
        if not isinstance(result.get("model"), dict):
            raise RuntimeError(f"{role}: missing model result")
        model = result["model"]
        # Every model exposes an explicit idle summary; finishing the gem5
        # process by itself is insufficient evidence of a completed test.
        if model.get("idle") is not True:
            raise RuntimeError(f"{role}: model is not drained: {model}")
        expected = per_host if role.startswith("host") else 2 * per_host
        counts = ("requests", "responses") if role == "switch" else ("accepted", "completed")
        if any(model.get(counter) != expected for counter in counts):
            raise RuntimeError(f"{role}: transaction accounting mismatch: {model}")
        if model.get("reads") is not None and model["reads"] != (1 + transactions) * (1 if role.startswith("host") else 2):
            raise RuntimeError(f"{role}: incorrect read count: {model}")
        if model.get("writes") is not None and model["writes"] != transactions * (1 if role.startswith("host") else 2):
            raise RuntimeError(f"{role}: incorrect write count: {model}")
        if role == "device" and (
            model.get("backend_requests") != expected or model.get("backend_responses") != expected
            or model.get("partition_reads") != [1 + transactions] * 2
            or model.get("partition_writes") != [transactions] * 2
        ):
            raise RuntimeError(f"device: backend/partition accounting mismatch: {model}")
        transport = model.get("transport", {})
        links = transport.get("links", [])
        expected_links = [per_host, per_host, 2 * per_host] if role == "switch" else [expected]
        if transport.get("sync") is not True or len(links) != len(expected_links):
            raise RuntimeError(f"{role}: incorrect synchronized transport topology: {transport}")
        for index, (link, count) in enumerate(zip(links, expected_links)):
            checks = {
                "sent": count,
                "received": count,
                "credit_sent": count,
                "credit_received": count,
                "tx_credits": depth,
                "rx_used": 0,
                "reserved": 0,
            }
            if any(link.get(key) != value for key, value in checks.items()):
                raise RuntimeError(f"{role} link{index}: wire/credit accounting mismatch: {link}")


def run_case(binary, config, output, depth, ring, args, case, fault=None):
    output.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + args.timeout
    logs, processes, commands = {}, {}, {}
    with tempfile.TemporaryDirectory(prefix="sb-cxl-") as private_dir:
        channel = Path(private_dir)
        topology = {
            "nodes": list(ROLES),
            "edges": [["host0", "switch"], ["host1", "switch"], ["switch", "device"]],
            "channel_dir": str(channel),
            "one_way_latency_ps": LINK_LATENCY_PS,
            "sync_interval_ps": args.sync_interval_ps,
            "window_base": BASE,
            "window_size_per_host": 16 * 1024 * 1024,
            "backend": "gem5 SimpleMemory, 30ns",
            "queue_depth": depth,
            "ring_entries": ring,
            "stop_tick": args.stop_tick,
            "case": case,
            "fault": fault,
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
                elif role == "host1" and case == "late-start":
                    ready = time.monotonic() + args.late_start_seconds
                    wait_until(lambda: time.monotonic() >= ready, list(processes.values()),
                               deadline, "delayed second host startup")
                command = [str(binary), f"--outdir={output / role}", str(config),
                           f"--role={'host' if role.startswith('host') else role}",
                           f"--channel-dir={channel}", f"--queue-depth={depth}",
                           f"--ring-entries={ring}", f"--transactions={args.transactions}",
                           f"--sync-interval={args.sync_interval}",
                           f"--stop-tick={args.stop_tick}",
                           f"--wall-timeout-ms={int(args.timeout * 1000)}"]
                if role.startswith("host"):
                    command.append(f"--host-id={role[-1]}")
                if role == "host1" and case == "pause":
                    command.append(f"--pause-wall-ms={args.pause_wall_ms}")
                if role == "host0" and fault:
                    command.append(f"--fault={fault}")
                commands[role] = command
                (output / "commands.json").write_text(json.dumps(commands, indent=2) + "\n")
                logs[role] = (output / f"{role}.log").open("w")
                processes[role] = subprocess.Popen(
                    command, stdout=logs[role], stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            while any(p.poll() is None for p in processes.values()):
                failed = {role: p.returncode for role, p in processes.items()
                          if p.poll() not in (None, 0)}
                if failed:
                    raise RuntimeError(f"gem5 process failed: {failed}")
                if time.monotonic() >= deadline:
                    raise RuntimeError("four-process CXL fabric wall timeout")
                time.sleep(0.005)
            if any(p.returncode for p in processes.values()):
                raise RuntimeError("a gem5 role exited unsuccessfully")
            if fault:
                raise RuntimeError("fault-injected topology unexpectedly succeeded")
        except BaseException as error:
            for p in processes.values():
                if p.poll() is None:
                    try:
                        os.killpg(p.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            for p in processes.values():
                p.wait()
            for log in logs.values():
                log.flush()
            if fault and len(processes) == len(ROLES):
                expected_role, diagnostic = {
                    "wrong-host": ("switch", "invalid request on upstream port 0"),
                    "outside-window": ("host0", "outside CXL window or larger than 64B"),
                }[fault]
                failed = processes[expected_role].returncode not in (None, 0)
                message = (output / f"{expected_role}.log").read_text(errors="replace")
                if failed and diagnostic in message:
                    verified = {"fault": fault, "rejected_by": expected_role,
                                "diagnostic": diagnostic, "verified": True}
                    (output / "verified.json").write_text(json.dumps(verified, indent=2) + "\n")
                    return verified
            detail = "\n".join(f"{role}:\n{tail(output / (role + '.log'))}"
                               for role in logs)
            raise RuntimeError(f"{case}, depth={depth}: {error}\n{detail}") from error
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
        if result.get("stop_tick") != args.stop_tick or result.get("cause") != "simulate() limit reached":
            raise RuntimeError(f"{role}: early or unexpected simulation stop: {result}")
        if role.startswith("host"):
            validate_tester(result.get("tester", {}), int(role[-1]),
                            args.transactions, args.stop_tick, depth)
        results[role] = result
        traces[role] = read_trace(output / role / "fabric.jsonl")
    validate_models(results, args.transactions, depth)
    validate_initial_trace(traces, depth)
    # Transport busy-poll counts and opportunistic synchronization messages
    # can depend on wall-clock interleaving. Compare all model counters and
    # semantic traces, while retaining raw transport statistics in result.json.
    semantic_results = json.loads(json.dumps(results))
    for result in semantic_results.values():
        result["model"].pop("transport", None)
    result = {"results": semantic_results, "traces": traces}
    (output / "verified.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return result


def run_ring_rejection(binary, output, timeout):
    """An undersized SYNC-lookahead ring must fail before any connection."""
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="sb-cxl-invalid-") as channel:
        socket = Path(channel) / "never-created.sock"
        code = (
            "import m5; from m5.objects import Root,CXLHostAdapter; "
            "m5.ticks.setGlobalFrequency('1ps'); root=Root(full_system=False); "
            f"root.fabric=CXLHostAdapter(socket={str(socket)!r},link_latency='1us',"
            "sync_interval='1ps',queue_depth=2,ring_entries=16); m5.instantiate()"
        )
        command = [str(binary), f"--outdir={output / 'gem5'}", "-c", code]
        (output / "command.json").write_text(json.dumps(command, indent=2) + "\n")
        with (output / "gem5.log").open("w") as log:
            process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT,
                                       start_new_session=True)
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired as error:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                raise RuntimeError("undersized lookahead ring hung instead of being rejected") from error
        diagnostic = "ring_entries must be >= 1000015 (credits plus SYNC lookahead)"
        if process.returncode == 0 or diagnostic not in (output / "gem5.log").read_text(errors="replace"):
            raise RuntimeError(f"undersized lookahead ring was not explicitly rejected:\n{tail(output / 'gem5.log')}")
        if socket.exists():
            raise RuntimeError("undersized ring attempted a connection before validation")
    verified = {"fault": "undersized-sync-lookahead-ring", "link_latency_ps": 1000000,
                "sync_interval_ps": 1, "ring_entries": 16, "minimum_ring_entries": 1000015,
                "diagnostic": diagnostic, "verified": True}
    (output / "verified.json").write_text(json.dumps(verified, indent=2) + "\n")
    return verified


def main():
    repo = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gem5", type=Path, default=repo / "build/X86/gem5.opt")
    parser.add_argument("--output", type=Path, default=repo / "output/simbricks-cxl-fabric")
    parser.add_argument("--depths", default="2,1")
    parser.add_argument("--cases", default="baseline,late-start,pause")
    parser.add_argument("--sync-interval", default="10ns")
    parser.add_argument("--transactions", type=int, default=16)
    parser.add_argument("--stop-tick", type=int, default=20000000)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--late-start-seconds", type=float, default=0.2)
    parser.add_argument("--pause-wall-ms", type=int, default=200)
    parser.add_argument("--skip-negative-tests", action="store_true")
    args = parser.parse_args()
    try:
        args.sync_interval_ps = latency_ps(args.sync_interval)
    except ValueError as error:
        parser.error(str(error))
    if not 0 < args.sync_interval_ps <= LINK_LATENCY_PS:
        parser.error("sync-interval must be positive and no greater than the 10ns link latency")
    try:
        depths = [int(value) for value in args.depths.split(",")]
    except ValueError:
        parser.error("depths must be comma-separated positive integers")
    cases = args.cases.split(",")
    if not depths or any(d < 1 or d > 256 for d in depths):
        parser.error("depths must be in [1,256]")
    if not cases or cases[0] != "baseline" or any(c not in ("baseline", "late-start", "pause") for c in cases):
        parser.error("cases must start with baseline and contain baseline/late-start/pause")
    if not 1 <= args.transactions <= 1024 or args.stop_tick <= 500000:
        parser.error("transactions must be [1,1024]; stop-tick must exceed 500ns")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("timeout must be finite and positive")
    if not math.isfinite(args.late_start_seconds) or args.late_start_seconds < 0:
        parser.error("late-start delay must be finite and nonnegative")
    if not 0 <= args.pause_wall_ms < 2**32:
        parser.error("pause-wall-ms must fit an unsigned 32-bit integer")
    binary = args.gem5.resolve()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        parser.error(f"gem5 executable is missing or not executable: {binary}")
    config = Path(__file__).with_name("cxl_fabric.py").resolve()
    summary = []
    for depth in depths:
        # Small legal transport rings intentionally exercise bounded capacity.
        ring = minimum_ring(depth, args.sync_interval_ps)
        baseline = None
        for case in cases:
            result = run_case(binary, config, args.output.resolve() / f"depth{depth}" / case,
                              depth, ring, args, case)
            if baseline is None:
                baseline = result
            elif result != baseline:
                raise RuntimeError(f"virtual results/traces changed in {case}, depth={depth}")
            summary.append({"depth": depth, "ring_entries": ring, "case": case,
                            "sync_interval_ps": args.sync_interval_ps,
                            "verified": True, "initial_exact_timing_checked": depth >= 2})
            print(f"CXL FABRIC depth={depth} case={case} PASS", flush=True)
    if not args.skip_negative_tests:
        for fault in ("wrong-host", "outside-window"):
            result = run_case(binary, config, args.output.resolve() / "negative" / fault,
                              2, minimum_ring(2, args.sync_interval_ps), args, "negative", fault=fault)
            summary.append(result)
            print(f"CXL FABRIC rejects {fault} PASS", flush=True)
        summary.append(run_ring_rejection(binary, args.output.resolve() / "negative" / "lookahead-ring",
                                          args.timeout))
        print("CXL FABRIC rejects undersized SYNC-lookahead ring PASS", flush=True)
    (args.output.resolve() / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print("SIMBRICKS CXL FABRIC FOUR-PROCESS PASS", flush=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
