"""Launch and verify two gem5 hosts -> gem5 THLink switch -> gem5 memory device.

The default device uses real gem5 SimpleMemory; an optional native backend
uses the original SimTHLink Type-3 controller with simple or DDR media. Each host
writes different bytes to the same HPAs, then checks every returned byte.
Depth-one and depth-two runs force native timing-port retries and credit
backpressure. Delayed startup and a live wall-clock pause must not change
virtual traces or results.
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


PREFIX = "SIMBRICKS_THLink_FABRIC_RESULT "
PASS = "SIMBRICKS THLink FABRIC NODE PASS"
BASE = 0x100000000
ROLES = ("device", "switch", "host0", "host1")
MODEL_EVENTS = ("host_", "switch_", "device_")
LINK_LATENCY_PS = 10000


def add_backend_arguments(parser):
    parser.add_argument("--device-backend", choices=("simple", "simTHLink"), default="simple")
    parser.add_argument("--native-mode", choices=("asic", "fpga"), default="asic")
    parser.add_argument("--native-media", choices=("simple", "ddr"), default="simple")
    parser.add_argument("--native-queue-size", type=int, default=None)
    parser.add_argument("--require-backend-retry", action="store_true")


def backend_arguments(args):
    flags = [f"--device-backend={args.device_backend}",
             f"--native-mode={args.native_mode}", f"--native-media={args.native_media}"]
    if args.native_queue_size is not None:
        flags.append(f"--native-queue-size={args.native_queue_size}")
    return flags


def is_native(args):
    return args is not None and args.device_backend == "simTHLink"


def first_read_events(depth, args=None):
    """Analytic first-read oracle, derived from the 1GHz native port pipeline.

    Native SimpleMemory adds P before media issue and P after its response.
    A native response queue of one reserves its slot until the native response
    is handed back, so B cannot enter that controller before A returns.
    DDR has scheduling/row/refresh timing; its exact response is not guessed.
    """
    if is_native(args) and args.native_media == "ddr":
        return None
    protocol = (15000 if args.native_mode == "asic" else 60000) if is_native(args) else 0
    result = []
    first_backend_response = 170000 + 2 * protocol
    for host in range(2):
        request_start = 120000 if host == 0 else (
            130000 if depth >= 2 else first_backend_response + 20000
        )
        device_receive = request_start + 20000
        backend_send = device_receive
        if host and depth >= 2 and is_native(args) and args.native_queue_size == 1:
            backend_send = first_backend_response
        backend_response = backend_send + 30000 + 2 * protocol
        result.append({
            "host_accept": [100000], "host_tx_start": [100000],
            "host_request_send": [100000], "switch_request_recv": [110000],
            "switch_tx_start": [request_start, backend_response + 30000],
            "switch_request_send": [request_start + 10000],
            "device_request_recv": [device_receive], "device_backend_send": [backend_send],
            "device_backend_response": [backend_response], "device_tx_start": [backend_response],
            "device_response_send": [backend_response + 10000],
            "switch_response_recv": [backend_response + 20000],
            "switch_response_send": [backend_response + 40000],
            "host_response_recv": [backend_response + 50000],
            "host_complete": [backend_response + 50000],
        })
    return result


def expected_first_response(depth, host, args=None):
    # Keep the legacy depth-one timing policy unchanged. New native-simple
    # scenarios have their own explicitly derived depth-one oracle.
    if not is_native(args) and depth < 2:
        return None
    events = first_read_events(depth, args)
    return events[host]["host_complete"][0] if events is not None else None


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


def validate_tester(result, host, transactions, stop_tick, depth, args=None):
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
    first = expected_first_response(depth, host, args)
    if first is not None and result.get("first_response") != first:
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


def validate_initial_trace(traces, depth, args=None):
    if depth < 2 and not is_native(args):
        return
    exact = first_read_events(depth, args)
    for host in range(2):
        if exact is None:
            validate_native_ddr_causality(traces, depth, host, args)
            continue
        for event, ticks in exact[host].items():
            role = f"host{host}" if event.startswith("host_") else event.split("_")[0]
            actual = [r["tick"] for r in traces[role]
                      if r.get("event") == event and r.get("host") == host
                      and r.get("address") == BASE]
            if actual != ticks:
                raise RuntimeError(
                    f"initial host{host} {event}: ticks={actual}, expected={ticks}"
                )


def validate_native_ddr_causality(traces, depth, host, args):
    def one(role, event):
        matches = [r["tick"] for r in traces[role] if r["host"] == host
                   and r["address"] == BASE and r["event"] == event]
        if len(matches) != 1:
            raise RuntimeError(f"native DDR host{host} {event}: expected one event, got {matches}")
        return matches[0]

    host_role = f"host{host}"
    tx = one(host_role, "host_request_send")
    sw_rx = one("switch", "switch_request_recv")
    sw_send = one("switch", "switch_request_send")
    dev_rx = one("device", "device_request_recv")
    backend_send = one("device", "device_backend_send")
    backend_response = one("device", "device_backend_response")
    dev_tx = one("device", "device_tx_start")
    dev_send = one("device", "device_response_send")
    sw_response = one("switch", "switch_response_recv")
    sw_response_send = one("switch", "switch_response_send")
    received = one(host_role, "host_response_recv")
    complete = one(host_role, "host_complete")
    starts = [r["tick"] for r in traces["switch"] if r["host"] == host
              and r["address"] == BASE and r["event"] == "switch_tx_start"]
    p = 15000 if args.native_mode == "asic" else 60000
    if (tx != 100000 or sw_rx != tx + 10000 or len(starts) != 2
            or starts[0] < sw_rx + 10000 or sw_send != starts[0] + 10000
            or dev_rx != sw_send + 10000 or backend_send < dev_rx
            or backend_response < backend_send + 2 * p
            or dev_tx < backend_response or dev_send != dev_tx + 10000
            or sw_response != dev_send + 10000
            or starts[1] < sw_response + 10000 or sw_response_send != starts[1] + 10000
            or received != sw_response_send + 10000 or complete != received):
        raise RuntimeError(f"native DDR host{host}: first-read causality/serialization violated")


def validate_native_backend(results, transactions, args, *, final=True):
    if not is_native(args):
        return
    device = results["device"]
    model = device["model"]
    native = device.get("native_backend", {})
    total, reads, writes = 2 * (1 + 2 * transactions), 2 * (1 + transactions), 2 * transactions
    channels = 2 if args.native_media == "ddr" and args.native_mode == "asic" else 1
    metadata = {"backend": "simTHLink", "mode": args.native_mode, "media": args.native_media,
                "channel_count": channels, "cpu_count": 0, "guest_os": False,
                "system_context_only": True, "THLink_bridge": False,
                "backend_base": 0, "capacity_bytes": 32 * 1024 * 1024}
    if any(native.get(k) != v for k, v in metadata.items()):
        raise RuntimeError(f"native backend metadata mismatch: {native}")
    if model.get("require_THLink_response") is not True:
        raise RuntimeError("native backend did not enable strict THLink response validation")
    ctrl = native.get("controller", {})
    if ctrl.get("reqSendSucceed") != total or ctrl.get("rspSendSucceed") != total:
        raise RuntimeError(f"native controller was bypassed or did not drain: {ctrl}")
    rejects, callbacks = model.get("backend_request_rejects"), model.get("backend_retry_callbacks")
    if not isinstance(rejects, int) or rejects != callbacks:
        raise RuntimeError(f"native backend rejection/retry accounting mismatch: {model}")
    if getattr(args, "require_backend_retry", False) and (
        rejects < 1 or ctrl.get("reqRetryCounts", 0) < 1
        or ctrl.get("reqQueFullEvents", 0) + ctrl.get("rspQueFullEvents", 0) < 1
    ):
        raise RuntimeError(f"native controller retry path was not exercised: {ctrl}, {model}")
    observed = native.get("channels", [])
    if len(observed) != channels or sorted(c.get("index") for c in observed) != list(range(channels)):
        raise RuntimeError(f"native media channel topology mismatch: {observed}")
    if (sum(c.get("read_requests", 0) for c in observed) != reads
            or sum(c.get("write_requests", 0) for c in observed) != writes):
        raise RuntimeError(f"native media requests do not match controller/fabric: {observed}")
    for channel in observed:
        if (channel.get("read_requests", 0) <= 0 or channel.get("write_requests", 0) <= 0
                or channel.get("reads", 0) + channel.get("writes", 0) <= 0):
            raise RuntimeError(f"native media channel never executed real traffic: {channel}")
    if final:
        start, end = native.get("native_drain_start_tick"), native.get("native_drain_end_tick")
        if (native.get("native_drain_complete") is not True
                or native.get("transport_quiesced") is not True
                or model.get("transport", {}).get("quiesced") is not True
                or native.get("native_drain_method") != "m5.drain"
                or native.get("native_drain_stop_cause") != device.get("cause")
                or not isinstance(start, int) or not isinstance(end, int) or end < start
                or start != device.get("stop_tick") or end != device.get("drain_end_tick")):
            raise RuntimeError(f"native backend lacks final media-drain evidence: {native}")
        if args.native_media == "ddr":
            if any(type(c.get(key)) is not int or c[key] < 0 for c in observed
                   for key in ("media_read_bursts", "media_write_bursts")):
                raise RuntimeError(f"native DDR command counters are missing or invalid: {observed}")
            if sum(c["media_write_bursts"] for c in observed) != writes:
                raise RuntimeError(f"not all unique 64B writes reached DDR column commands: {observed}")
            if any(c["media_read_bursts"] + c["media_write_bursts"] <= 0 for c in observed):
                raise RuntimeError(f"a native DDR channel executed no media burst: {observed}")
    path = native.get("data_path", [])
    if (not path or not path[0].endswith("fabric.mem_side")
            or not any(p.endswith("THLink_device.THLink_rsp_port") for p in path)
            or not any(p.endswith("THLink_device.mem_req_port") for p in path)
            or (args.native_media == "ddr" and not any(p.endswith("THLink_mem_bus") for p in path))):
        raise RuntimeError(f"native data path is not the original controller/media chain: {path}")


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
    with tempfile.TemporaryDirectory(prefix="sb-THLink-") as private_dir:
        channel = Path(private_dir)
        topology = {
            "nodes": list(ROLES),
            "edges": [["host0", "switch"], ["host1", "switch"], ["switch", "device"]],
            "channel_dir": str(channel),
            "one_way_latency_ps": LINK_LATENCY_PS,
            "sync_interval_ps": args.sync_interval_ps,
            "window_base": BASE,
            "window_size_per_host": 16 * 1024 * 1024,
            "backend": args.device_backend,
            "native_mode": args.native_mode if is_native(args) else None,
            "native_media": args.native_media if is_native(args) else None,
            "native_queue_size": args.native_queue_size,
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
                command.extend(backend_arguments(args))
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
                    raise RuntimeError("four-process THLink fabric wall timeout")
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
                    "outside-window": ("host0", "outside THLink window or larger than 64B"),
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
                            args.transactions, args.stop_tick, depth, args)
        results[role] = result
        traces[role] = read_trace(output / role / "fabric.jsonl")
    validate_models(results, args.transactions, depth)
    validate_native_backend(results, args.transactions, args)
    validate_initial_trace(traces, depth, args)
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
    with tempfile.TemporaryDirectory(prefix="sb-THLink-invalid-") as channel:
        socket = Path(channel) / "never-created.sock"
        code = (
            "import m5; from m5.objects import Root,THLinkHostAdapter; "
            "m5.ticks.setGlobalFrequency('1ps'); root=Root(full_system=False); "
            f"root.fabric=THLinkHostAdapter(socket={str(socket)!r},link_latency='1us',"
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
    parser.add_argument("--output", type=Path, default=repo / "output/simbricks-THLink-fabric")
    parser.add_argument("--depths", default="2,1")
    parser.add_argument("--cases", default="baseline,late-start,pause")
    parser.add_argument("--sync-interval", default="10ns")
    parser.add_argument("--transactions", type=int, default=16)
    parser.add_argument("--stop-tick", type=int, default=None)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--late-start-seconds", type=float, default=0.2)
    parser.add_argument("--pause-wall-ms", type=int, default=200)
    parser.add_argument("--skip-negative-tests", action="store_true")
    add_backend_arguments(parser)
    args = parser.parse_args()
    if args.stop_tick is None:
        args.stop_tick = 50000000 if is_native(args) else 20000000
    if args.native_queue_size is not None and args.native_queue_size < 1:
        parser.error("native-queue-size must be positive")
    if is_native(args) and args.native_media == "ddr" and args.native_mode == "asic" and args.transactions < 3:
        parser.error("native DDR5 channel coverage requires at least 3 transactions")
    if args.require_backend_retry and not is_native(args):
        parser.error("require-backend-retry requires device-backend=simTHLink")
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
    config = Path(__file__).with_name("THLink_fabric.py").resolve()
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
                            "verified": True,
                            "device_backend": args.device_backend,
                            "native_mode": args.native_mode if is_native(args) else None,
                            "native_media": args.native_media if is_native(args) else None,
                            "initial_exact_timing_checked": first_read_events(depth, args) is not None
                            and (depth >= 2 or is_native(args))})
            print(f"THLink FABRIC depth={depth} case={case} PASS", flush=True)
    if not args.skip_negative_tests:
        for fault in ("wrong-host", "outside-window"):
            result = run_case(binary, config, args.output.resolve() / "negative" / fault,
                              2, minimum_ring(2, args.sync_interval_ps), args, "negative", fault=fault)
            summary.append(result)
            print(f"THLink FABRIC rejects {fault} PASS", flush=True)
        summary.append(run_ring_rejection(binary, args.output.resolve() / "negative" / "lookahead-ring",
                                          args.timeout))
        print("THLink FABRIC rejects undersized SYNC-lookahead ring PASS", flush=True)
    (args.output.resolve() / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print("SIMBRICKS THLink FABRIC FOUR-PROCESS PASS", flush=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
