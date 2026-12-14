#!/usr/bin/env python3
"""Launch and verify a declarative, static pooled CXL/PBR co-simulation.

Every host, switch and Type-3 device is a separate gem5 process, joined by
timestamped SimBricks shared-memory links. This Python process only compiles,
launches and checks the experiment; it is not an FM or a timed model node.
"""

import argparse
from collections import Counter, defaultdict
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time


REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "configs/simbricks"))
from cxl_pbr_config import compile_topology, load_topology


PASS = "SIMBRICKS CXL PBR NODE PASS"


def _tail(path, lines=35):
    if not path.exists():
        return "(log not created)"
    return "\n".join(path.read_text(errors="replace").splitlines()[-lines:])


def _terminate(processes):
    for process in processes.values():
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    for process in processes.values():
        process.wait()


def _wait(predicate, processes, deadline, label):
    while not predicate():
        failed = [name for name, process in processes.items() if process.poll() is not None]
        if failed:
            raise RuntimeError(f"model process exited while waiting for {label}: {failed}")
        if time.monotonic() >= deadline:
            raise RuntimeError(f"timeout waiting for {label}")
        time.sleep(0.005)


def _events(result, kind):
    return [event for event in result["tester"]["events"] if event["kind"] == kind]


def verify(snapshot, results, output, args):
    """Check payload correctness evidence, accounting, routes, and native drain."""
    expected_req, expected_rsp = Counter(), Counter()
    expected_reads, expected_writes = Counter(), Counter()
    expected_device_ld = defaultdict(Counter)
    observed_device_ld = {}
    path_coverage = Counter()
    for name, node in snapshot["nodes"].items():
        result = results[name]
        if result.get("stop_tick") != args.stop_tick or result.get("cause") != "simulate() limit reached":
            raise RuntimeError(f"{name}: processes did not stop at the same simulated tick")
        model = result.get("model", {})
        if model.get("idle") is not True:
            raise RuntimeError(f"{name}: transactions or transport resources remain in flight")
        if node["kind"] != "host":
            continue
        tester = result.get("tester", {})
        expected = {"host": node["test"]["host_id"], "initial_completed": 1,
                    "writes_completed": args.transactions, "reads_completed": args.transactions,
                    "outstanding": 0, "sent": 1 + 2 * args.transactions,
                    "response_rejects": 1, "response_retries": 1}
        if any(tester.get(key) != value for key, value in expected.items()):
            raise RuntimeError(f"{name}: missing checked test completion: {tester}")
        if tester.get("rejected") != tester.get("retries"):
            raise RuntimeError(f"{name}: unmatched gem5 request retries")
        if args.transactions > model.get("pending_limit", snapshot["transport"]["queue_depth"]) and not tester.get("retries", 0):
            raise RuntimeError(f"{name}: bounded outstanding/retry path was not exercised")
        tx_events, rx_events = _events(result, "tx"), _events(result, "rx")
        if len(tx_events) != expected["sent"] or len(rx_events) != expected["sent"]:
            raise RuntimeError(f"{name}: missing or duplicate test events")
        if any(event.get("length") != getattr(args, "access_size", 64)
               for event in tx_events + rx_events):
            raise RuntimeError(f"{name}: observed access length differs from --access-size")
        for phase, number in (("initial", 1), ("write", args.transactions), ("read", args.transactions)):
            for events in (tx_events, rx_events):
                indices = [event["index"] for event in events if event["phase"] == phase]
                if sorted(indices) != list(range(number)):
                    raise RuntimeError(f"{name}: incomplete {phase} event set")
        for event in tx_events:
            paths = [path for path in snapshot["paths"] if path["host"] == name
                     and path["base"] <= event["address"]
                     and event["address"] + event["length"] <= path["base"] + path["size"]]
            if len(paths) != 1:
                raise RuntimeError(f"{name}: test access has no unique configured destination")
            path = paths[0]
            path_coverage[(name, path["base"], path["size"])] += 1
            expected_req[name] += 1; expected_rsp[name] += 1
            expected_req[path["device"]] += 1; expected_rsp[path["device"]] += 1
            for switch in path["request_switches"]:
                expected_req[switch] += 1
            for switch in path["response_switches"]:
                expected_rsp[switch] += 1
            mode = "writes" if event["phase"] == "write" else "reads"
            expected_device_ld[path["device"]][(path["ld_id"], mode)] += 1
            (expected_writes if mode == "writes" else expected_reads)[path["device"]] += 1
    if any(not path_coverage[(path["host"], path["base"], path["size"])] for path in snapshot["paths"]):
        raise RuntimeError("test source did not cover every host HDM window; provide a covering workload")
    for name, node in snapshot["nodes"].items():
        model = results[name]["model"]
        counts = ("requests", "responses") if node["kind"] == "switch" else ("accepted", "completed")
        for key, expected in zip(counts, (expected_req[name], expected_rsp[name])):
            if model.get(key) != expected:
                raise RuntimeError(f"{name}: {key}={model.get(key)}, expected {expected}")
        if node["kind"] == "host" and (
                model.get("flits_sent") != model.get("accepted")
                or model.get("flits_sent") != expected_req[name]):
            raise RuntimeError(f"{name}: actual transmitted Flits do not match accepted/test transactions")
        if (model.get("decode_errors", 0) or model.get("access_errors", 0)
                or model.get("error_responses", 0) or model.get("errors", 0)):
            raise RuntimeError(f"{name}: unexpected protocol/decode errors")
        transport = model.get("transport", {})
        expected_links = len(node.get("ports", [])) if node["kind"] == "switch" else 1
        if (transport.get("sync") is not True or transport.get("protocol_version") != 3
                or transport.get("credit_channels") != 6
                or len(transport.get("links", [])) != expected_links):
            raise RuntimeError(f"{name}: synchronized physical links do not match topology")
        for link in transport["links"]:
            if link.get("rx_used") != 0 or link.get("reserved") != 0:
                raise RuntimeError(f"{name}: link credit/buffer occupancy did not drain")
            if link.get("tx_credits") != 6 * snapshot["transport"]["queue_depth"]:
                raise RuntimeError(f"{name}: one of the six channel credit pools did not drain")
            channels = link.get("channels", [])
            if (len(channels) != 6
                    or sorted(channel.get("channel", -1) for channel in channels) != list(range(6))):
                raise RuntimeError(f"{name}: missing or duplicate per-channel credit state")
            for channel in channels:
                if (channel.get("tx_credits") != snapshot["transport"]["queue_depth"]
                        or channel.get("rx_used") != 0 or channel.get("reserved") != 0):
                    raise RuntimeError(f"{name}: message class {channel.get('channel')} did not return all credits")
        if node["kind"] != "device":
            continue
        count = expected_req[name]
        if model.get("backend_requests") != count or model.get("backend_responses") != count:
            raise RuntimeError(f"{name}: backend was bypassed or did not complete")
        if model.get("require_cxl_response") is not True:
            raise RuntimeError(f"{name}: native CXL response markers were not checked")
        ld_results = model.get("logical_devices", [])
        configured = defaultdict(list)
        for decoder in node["ld_decoders"]:
            configured[decoder["ld_id"]].append(decoder)
        observed = {ld.get("ld_id"): ld for ld in ld_results}
        if len(observed) != len(ld_results) or set(observed) != set(configured):
            raise RuntimeError(f"{name}: logical device identities differ from the configured pool")
        observed_device_ld[name] = {}
        for ld_id, decoders in configured.items():
            ld = observed[ld_id]
            reads = expected_device_ld[name][(ld_id, "reads")]
            writes = expected_device_ld[name][(ld_id, "writes")]
            checks = {"reads": reads, "writes": writes, "completed": reads + writes,
                      "decode_errors": 0, "backing_base": decoders[0]["backing_base"]}
            if any(ld.get(key) != value for key, value in checks.items()):
                raise RuntimeError(f"{name}.LD{ld_id}: actual traffic/allocation differs from private binding: {ld}")
            observed_device_ld[name][f"LD{ld_id}.reads"] = ld["reads"]
            observed_device_ld[name][f"LD{ld_id}.writes"] = ld["writes"]
            observed_device_ld[name][f"LD{ld_id}.completed"] = ld["completed"]
            dpa_base, expected_decoders = 0, []
            for decoder in sorted(decoders, key=lambda item: item["base"]):
                dpa_base += decoder["dpa_skip"]
                expected_decoders.append({"hpa_base": decoder["base"], "size": decoder["size"],
                                          "dpa_skip": decoder["dpa_skip"], "dpa_base": dpa_base,
                                          "coherent": decoder.get("coherent", False)})
                dpa_base += decoder["size"]
            if ld.get("dpa_limit") != dpa_base or ld.get("decoders") != expected_decoders:
                raise RuntimeError(f"{name}.LD{ld_id}: installed HPA-to-DPA state differs from snapshot")
        native = results[name].get("native_backend", {})
        checks = {"backend": "simcxl", "mode": args.native_mode, "media": args.native_media,
                  "cpu_count": 0, "guest_os": False, "system_context_only": True,
                  "native_drain_complete": True, "transport_quiesced": True,
                  "native_drain_method": "m5.drain", "capacity_bytes": node["backend"]["capacity_bytes"]}
        if any(native.get(key) != value for key, value in checks.items()):
            raise RuntimeError(f"{name}: missing original Type-3 backend/drain evidence: {native}")
        if native.get("native_drain_start_tick") != args.stop_tick or native.get("native_drain_end_tick", -1) < args.stop_tick:
            raise RuntimeError(f"{name}: native drain did not follow the common stop")
        controller = native.get("controller", {})
        if controller.get("reqSendSucceed") != count or controller.get("rspSendSucceed") != count:
            raise RuntimeError(f"{name}: original CXLMemCtrl counters do not match traffic")
        channels = native.get("channels", [])
        channel_count = 2 if args.native_media == "ddr" and args.native_mode == "asic" else 1
        if (native.get("channel_count") != channel_count or len(channels) != channel_count
                or sorted(channel.get("index") for channel in channels) != list(range(channel_count))
                or any(channel.get("reads", 0) + channel.get("writes", 0) <= 0 for channel in channels)):
            raise RuntimeError(f"{name}: native media channels are missing or did not execute traffic")
        if (sum(c.get("read_requests", 0) for c in channels) != expected_reads[name]
                or sum(c.get("write_requests", 0) for c in channels) != expected_writes[name]):
            raise RuntimeError(f"{name}: original memory media counters do not match traffic")
        rejects, retries = model.get("backend_request_rejects", 0), model.get("backend_retry_callbacks", 0)
        if rejects != retries:
            raise RuntimeError(f"{name}: native backend request retries did not balance")

    def port_result(endpoint):
        name, port = endpoint.split(".")
        node = snapshot["nodes"][name]
        index = next(i for i, item in enumerate(node["ports"]) if item["name"] == port) if node["kind"] == "switch" else 0
        return results[name]["model"]["transport"]["links"][index]

    for link in snapshot["links"]:
        left, right = port_result(link["a"]), port_result(link["b"])
        for a, b in ((left, right), (right, left)):
            if a.get("sent") != b.get("received") or a.get("credit_sent") != b.get("credit_received"):
                raise RuntimeError(f"{link['a']} <-> {link['b']}: wire/credit accounting mismatch")
        if not left.get("sent") or not right.get("sent"):
            raise RuntimeError(f"{link['a']} <-> {link['b']}: link was not exercised bidirectionally")
    # All switches and devices must appear in exercised paths in this validation
    # run. The config compiler itself accepts larger general static topologies.
    if any(not expected_req[name] for name in snapshot["nodes"]):
        raise RuntimeError("test source did not cover every configured node; provide a covering workload")
    return {"verified": True, "process_count": len(results),
            "scope": "static-private-hdm-h-pbr", "native_mode": args.native_mode,
            "native_media": args.native_media, "stop_tick": args.stop_tick,
            "access_size": getattr(args, "access_size", 64),
            "queue_depth": snapshot["transport"]["queue_depth"],
            "request_counts": dict(expected_req), "response_counts": dict(expected_rsp),
            "device_reads": dict(expected_reads), "device_writes": dict(expected_writes),
            "device_ld_counts": observed_device_ld,
            "results": results}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--topology", type=Path, default=REPO / "configs/simbricks/topologies/pbr_pool.json")
    parser.add_argument("--gem5", type=Path, default=REPO / "build/X86/gem5.opt")
    parser.add_argument("--output", type=Path, default=REPO / "output/validation/cxl-pbr")
    parser.add_argument("--queue-depth", type=int)
    parser.add_argument("--ring-entries", type=int)
    parser.add_argument("--sync-interval-ps", type=int)
    parser.add_argument("--transactions", type=int, default=16)
    parser.add_argument("--access-size", type=int, choices=(1, 2, 4, 8, 16, 32, 64), default=64)
    parser.add_argument("--stop-tick", type=int, default=50000000)
    parser.add_argument("--native-mode", choices=("asic", "fpga"), default="asic")
    parser.add_argument("--native-media", choices=("simple", "ddr"), default="simple")
    parser.add_argument("--native-queue-size", type=int)
    parser.add_argument("--timeout", type=float, default=180.0)
    parser.add_argument("--parallel-start", action="store_true",
                        help="Start all model processes before waiting for listeners")
    parser.add_argument("--late-start-ms", type=int, default=0)
    parser.add_argument("--pause-wall-ms", type=int, default=0)
    parser.add_argument("--validate-only", action="store_true")
    args = parser.parse_args(argv)
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("timeout must be finite and positive")
    if not 2 <= args.transactions <= 1024 or args.transactions % 2:
        parser.error("transactions must be an even integer in [2,1024]")
    if args.native_mode == "asic" and args.native_media == "ddr" and args.transactions < 4:
        parser.error("DDR5 channel coverage requires at least 4 transactions")
    if args.stop_tick < 10000000 or min(args.late_start_ms, args.pause_wall_ms) < 0:
        parser.error("stop-tick must be >=10us and wall delays nonnegative")
    if max(args.late_start_ms, args.pause_wall_ms) > 60000:
        parser.error("wall delays must not exceed 60000ms")
    if args.native_queue_size is not None and args.native_queue_size < 1:
        parser.error("native-queue-size must be positive")
    source = load_topology(args.topology)
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    for stale in ("summary.json", "failure.json", "commands.json", "snapshot.json"):
        (output / stale).unlink(missing_ok=True)
    (output / "invocation.json").write_text(json.dumps([sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]], indent=2) + "\n")
    binary = args.gem5.resolve()
    if not args.validate_only and (not binary.is_file() or not os.access(binary, os.X_OK)):
        parser.error(f"gem5 executable missing: {binary}; run scripts/build_simbricks.sh")
    processes, logs, commands = {}, {}, {}
    try:
        with tempfile.TemporaryDirectory(prefix="sb-pbr-") as private:
            snapshot = compile_topology(source, private, queue_depth=args.queue_depth,
                                        ring_entries=args.ring_entries, sync_interval_ps=args.sync_interval_ps)
            snapshot_path = output / "snapshot.json"
            snapshot_path.write_text(json.dumps(snapshot, indent=2, sort_keys=True) + "\n")
            if args.validate_only:
                print(f"STATIC PBR CONFIG PASS: {len(snapshot['nodes'])} processes; {snapshot_path}")
                return 0
            deadline = time.monotonic() + args.timeout
            hosts = [name for name in snapshot["launch_order"] if snapshot["nodes"][name]["kind"] == "host"]
            for name in snapshot["launch_order"]:
                node = snapshot["nodes"][name]
                connectors = [Path(link["socket"]) for link in snapshot["links"]
                              if (link["a"].split(".")[0] == name or link["b"].split(".")[0] == name)
                              and link["listen"].split(".")[0] != name]
                if not args.parallel_start:
                    _wait(lambda: all(path.exists() for path in connectors), processes,
                          deadline, f"{name} peer listeners")
                if hosts and name == hosts[-1] and args.late_start_ms:
                    ready = time.monotonic() + args.late_start_ms / 1000.0
                    _wait(lambda: time.monotonic() >= ready, processes, deadline, "delayed host start")
                node_output = output / name
                node_output.mkdir(parents=True, exist_ok=True)
                for stale in ("result.json", "fabric.jsonl"):
                    (node_output / stale).unlink(missing_ok=True)
                command = [str(binary), "--outdir", str(node_output),
                           str(REPO / "configs/simbricks/cxl_pbr_node.py"),
                           "--snapshot", str(snapshot_path), "--node", name,
                           "--transactions", str(args.transactions), "--access-size", str(args.access_size),
                           "--stop-tick", str(args.stop_tick),
                           "--native-mode", args.native_mode, "--native-media", args.native_media]
                if args.parallel_start:
                    command.append("--parallel-start")
                if args.native_queue_size is not None:
                    command += ["--native-queue-size", str(args.native_queue_size)]
                if hosts and name == hosts[0] and args.pause_wall_ms:
                    command += ["--pause-wall-ms", str(args.pause_wall_ms)]
                log = (node_output / "process.log").open("w")
                logs[name] = log
                commands[name] = command
                processes[name] = subprocess.Popen(command, cwd=REPO, stdout=log, stderr=subprocess.STDOUT,
                                                   start_new_session=True)
            (output / "commands.json").write_text(json.dumps(commands, indent=2) + "\n")
            while any(process.poll() is None for process in processes.values()):
                failed = [name for name, process in processes.items() if process.poll() not in (None, 0)]
                if failed:
                    raise RuntimeError(f"model processes failed: {failed}")
                if time.monotonic() >= deadline:
                    raise RuntimeError("co-simulation timed out")
                time.sleep(0.01)
            results = {}
            for name, process in processes.items():
                logs[name].flush()
                log_path = output / name / "process.log"
                if process.returncode != 0 or PASS not in log_path.read_text(errors="replace"):
                    raise RuntimeError(f"{name}: no successful node completion")
                results[name] = json.loads((output / name / "result.json").read_text())
            summary = verify(snapshot, results, output, args)
            summary["commands"] = commands
            (output / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
            print(f"SIMBRICKS STATIC PBR POOL PASS: {len(results)} model processes; {output / 'summary.json'}")
            return 0
    except Exception as error:
        _terminate(processes)
        failure = {"error": str(error), "commands": commands,
                   "returncodes": {name: process.poll() for name, process in processes.items()}}
        (output / "failure.json").write_text(json.dumps(failure, indent=2) + "\n")
        tails = "\n\n".join(f"{name}:\n{_tail(output / name / 'process.log')}" for name in processes)
        raise RuntimeError(f"{error}\n{tails}") from error
    finally:
        _terminate(processes)
        for log in logs.values():
            log.close()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
