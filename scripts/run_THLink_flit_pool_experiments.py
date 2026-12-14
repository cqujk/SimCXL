#!/usr/bin/env python3
"""Actual gem5/SimBricks FLIT experiments with high outstanding private traffic.

Two hosts alternate requests across two Type-3 devices through two switches.
The deterministic timing source bypasses caches/CPU instruction execution;
native Type-3 backend and all transport/router paths execute in gem5.
"""

import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict, deque
from types import SimpleNamespace

from run_simbricks_THLink_pbr import (
    PASS, REPO, _tail, _terminate, _wait, compile_topology, load_topology, verify,
)


POLICIES = {
    "legacy": ("legacy", 0, "fifo"),
    "immediate": ("packed", 0, "fifo"),
    "wait8": ("packed", 8000, "fifo"),
    "wait32": ("packed", 32000, "fifo"),
    "slot-aware32": ("packed", 32000, "slot-aware"),
}


def sha(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for data in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(data)
    return digest.hexdigest()


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def quantile(values, q):
    values = sorted(values)
    return values[max(0, min(len(values) - 1, int((len(values) - 1) * q + .5)))]


def trace_phase_accounting(out, case, snapshot, results):
    """Observer-only tag mapping; raw DATA itself remains untagged on links."""
    all_counts = Counter()
    ports = {}
    for name in results:
        counts = defaultdict(Counter)
        pending = defaultdict(deque)
        expected = 0
        for line in (out / name / "fabric.jsonl").open():
            event = json.loads(line)
            wanted = "wire_send" if case["policy"] == "legacy" else "flit_send"
            if event["event"] != wanted:
                continue
            link = event["link"]
            phases = set()

            def phase(tag):
                if tag == 1:
                    return "initial"
                if 2 <= tag <= case["transactions"] + 1:
                    return "write"
                assert case["transactions"] + 2 <= tag <= 2 * case["transactions"] + 1
                return "read"

            if case["policy"] == "legacy":
                phases.add(phase(event["txn"]))
            else:
                for index, slot in enumerate(event["slots"]):
                    if slot["kind"] == 2:
                        assert index and pending[link], "raw slot without observer context"
                        context = pending[link][0]
                        phases.add(context[0])
                        context[1] -= 1
                        if not context[1]:
                            pending[link].popleft()
                    elif slot["kind"] == 1:
                        for header in slot["messages"]:
                            label = phase(header["tag"])
                            phases.add(label)
                            if header["channel"] in (1, 2):
                                pending[link].append([label, 5 if header["opcode"] == 2 else 4])
            key = "+".join(sorted(phases)) or "empty"
            counts[link][key] += 1
            all_counts[key] += 1
            expected += 1
        assert not any(pending.values()), "observer payload not drained"
        observed = sum(p["actual_flits_sent"] for p in results[name]["model"]["transport"]["links"])
        assert expected == observed, (name, expected, observed)
        ports[name] = {str(k): dict(v) for k, v in counts.items()}
    return {"all_hop_flit_phase_sets": dict(all_counts), "per_node_port": ports,
            "mixed_phase_flits_are_counted_once": True,
            "method": "observer reconstructs raw-slot ownership from prior headers; no wire DATA tag"}


def metrics(case, snapshot, results, out):
    rows = []
    phases = {phase: [] for phase in ("initial", "write", "read")}
    ports = []
    for name, result in results.items():
        model = result["model"]
        for index, port in enumerate(model["transport"]["links"]):
            if snapshot["nodes"][name]["kind"] == "switch":
                port_name = snapshot["nodes"][name]["ports"][index]["name"]
            else:
                port_name = "link"
            ports.append({"node": name, "port": port_name, "index": index,
                          **port})
        if result["kind"] != "host":
            continue
        tester = result["tester"]
        tx = {(e["phase"], e["index"]): e for e in tester["events"] if e["kind"] == "tx"}
        rx = {(e["phase"], e["index"]): e for e in tester["events"] if e["kind"] == "rx"}
        assert tx.keys() == rx.keys()
        for phase in phases:
            keys = [key for key in tx if key[0] == phase]
            latency = [(rx[key]["tick"] - tx[key]["tick"]) / 1000 for key in keys]
            first = min(tx[key]["tick"] for key in keys)
            last = max(rx[key]["tick"] for key in keys)
            interval = (last - first) / 1000
            useful = sum(tx[key]["length"] for key in keys)
            phases[phase].append((first, last, useful))
            rows.append({**case, "host": name, "phase": phase,
                         "messages": len(keys), "useful_bytes": useful,
                         "mean_latency_ns": sum(latency) / len(latency),
                         "p95_latency_ns": quantile(latency, .95),
                         "max_latency_ns": max(latency),
                         "first_send_tick": first, "last_response_tick": last,
                         "makespan_ns": interval,
                         "useful_GBps": useful / interval,
                         "max_outstanding": tester["max_outstanding"],
                         "request_retries": tester["retries"],
                         "measurement": "accepted_packet_to_complete_response"})
    aggregate = []
    for phase, entries in phases.items():
        first = min(x[0] for x in entries)
        last = max(x[1] for x in entries)
        useful = sum(x[2] for x in entries)
        duration = (last - first) / 1000
        aggregate.append({**case, "phase": phase, "useful_bytes": useful,
                          "makespan_ns": duration, "useful_GBps": useful / duration})
    return {"per_host_phase": rows, "aggregate_phase": aggregate, "ports": ports,
            "phase_wire_accounting": trace_phase_accounting(out, case, snapshot, results),
            "actual_flits_all_hops": sum(p["actual_flits_sent"] for p in ports),
            "actual_wire_bytes_all_hops": sum(p["flit_wire_bytes"] for p in ports),
            "semantic_messages_all_hops": sum(p["sent"] for p in ports),
            "occupied_slots": sum(p.get("occupied_slots", 0) for p in ports),
            "carry_flits": sum(p.get("carry_flits", 0) for p in ports),
            "scope": "gem5_native_Type3_high_outstanding_packets_not_CPU_application"}


def verify_actual_links(snapshot, results, mode):
    def endpoint(text):
        name, port = text.split(".")
        node = snapshot["nodes"][name]
        index = 0 if node["kind"] != "switch" else next(
            i for i, p in enumerate(node["ports"]) if p["name"] == port)
        return results[name]["model"]["transport"]["links"][index]
    for link in snapshot["links"]:
        a, b = endpoint(link["a"]), endpoint(link["b"])
        for tx, rx in ((a, b), (b, a)):
            assert tx["actual_flits_sent"] == rx["actual_flits_received"]
            assert tx["flit_wire_bytes"] == tx["actual_flits_sent"] * 256
            assert tx["sent"] == rx["received"]
            if mode == "legacy":
                assert tx["actual_flits_sent"] == tx["sent"]
            assert tx["actual_flits_sent"] > 0


def run_case(args, case):
    out = args.output / case["name"]
    out.mkdir(parents=True, exist_ok=True)
    for f in ("summary.json", "failure.json", "metrics.json"):
        (out / f).unlink(missing_ok=True)
    source = load_topology(args.topology)
    # Equal serializer bandwidth for legacy and packed; only pack behavior changes.
    source["transport"]["send_latency_ps"] = 8000
    source["transport"]["wall_timeout_ms"] = int(args.timeout * 1000)
    processes, logs, commands = {}, {}, {}
    started = time.monotonic()
    mode, timeout, policy = POLICIES[case["policy"]]
    check_args = SimpleNamespace(stop_tick=10000000,
        transactions=case["transactions"], access_size=case["access_size"],
        native_mode="asic", native_media="simple")
    try:
        with tempfile.TemporaryDirectory(prefix="THLink-flit-pool-") as runtime:
            snapshot = compile_topology(source, runtime, queue_depth=case["depth"],
                                        ring_entries=1024, sync_interval_ps=10000)
            write_json(out / "snapshot.json", snapshot)
            deadline = time.monotonic() + args.timeout
            for name in snapshot["launch_order"]:
                connectors = [Path(link["socket"]) for link in snapshot["links"]
                    if (link["a"].split(".")[0] == name or link["b"].split(".")[0] == name)
                    and link["listen"].split(".")[0] != name]
                _wait(lambda: all(p.exists() for p in connectors), processes, deadline, name)
                node_out = out / name
                node_out.mkdir(parents=True, exist_ok=True)
                command = [str(args.gem5), "--outdir", str(node_out),
                    str(REPO / "configs/simbricks/THLink_flit_pool_node.py"),
                    "--snapshot", str(out / "snapshot.json"), "--node", name,
                    "--transactions", str(case["transactions"]),
                    "--access-size", str(case["access_size"]),
                    "--stop-tick", str(check_args.stop_tick),
                    "--native-mode", "asic", "--native-media", "simple",
                    "--native-queue-size", "64", "--flit-mode", mode,
                    "--pack-timeout-ps", str(timeout), "--pack-policy", policy,
                    "--flit-latency-ps", "8000"]
                log = (node_out / "process.log").open("w")
                logs[name] = log
                commands[name] = command
                processes[name] = subprocess.Popen(command, cwd=REPO, stdout=log,
                    stderr=subprocess.STDOUT, start_new_session=True)
            write_json(out / "commands.json", commands)
            while any(p.poll() is None for p in processes.values()):
                failed = [name for name, p in processes.items() if p.poll() not in (0, None)]
                if failed:
                    raise RuntimeError(f"failed model nodes: {failed}")
                if time.monotonic() > deadline:
                    raise RuntimeError("co-simulation timeout")
                time.sleep(.01)
            results = {}
            for name, p in processes.items():
                logs[name].flush()
                assert p.returncode == 0
                assert PASS in (out / name / "process.log").read_text()
                results[name] = json.loads((out / name / "result.json").read_text())
            summary = verify(snapshot, results, out, check_args)
            verify_actual_links(snapshot, results, mode)
            measured = metrics(case, snapshot, results, out)
            write_json(out / "summary.json", {**summary, "case": case,
                "actual_flit_conservation": "PASS", "wall_seconds": time.monotonic() - started})
            write_json(out / "metrics.json", measured)
            print(f"PASS {case['name']}: {measured['actual_flits_all_hops']} actual hop-FLITs", flush=True)
            return measured
    except Exception as error:
        _terminate(processes)
        write_json(out / "failure.json", {"case": case, "error": str(error),
            "commands": commands, "logs": {n: _tail(out / n / "process.log") for n in processes}})
        raise
    finally:
        _terminate(processes)
        for log in logs.values():
            log.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gem5", type=Path, default=REPO / "build/X86/gem5.opt")
    parser.add_argument("--topology", type=Path, default=REPO / "configs/simbricks/topologies/pbr_pool.json")
    parser.add_argument("--output", type=Path, default=REPO / "output/experiments/THLink-flit-system-20261210/pool")
    parser.add_argument("--timeout", type=float, default=120.)
    parser.add_argument("--smoke", action="store_true", help="Run only packed0, n24, depth8, full64B")
    parser.add_argument("--filter", default="", help="Substring of case name")
    parser.add_argument("--resume", action="store_true", help="Reuse already verified case metrics")
    args = parser.parse_args()
    args.gem5 = args.gem5.resolve()
    args.topology = args.topology.resolve()
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=True)
    assert args.timeout > 0 and args.gem5.is_file()
    cases = []
    for n in (24, 96):
        for depth in (8, 32):
            for size in (64, 8):
                for policy in POLICIES:
                    name = f"n{n}-d{depth}-b{size}-{policy}"
                    if args.smoke and name != "n24-d8-b64-immediate":
                        continue
                    if args.filter not in name:
                        continue
                    cases.append({"name": name, "transactions": n, "depth": depth,
                                  "access_size": size, "policy": policy})
    assert cases, "no selected cases"
    inputs = [args.gem5, args.topology, Path(__file__).resolve(),
              REPO / "configs/simbricks/THLink_flit_pool_node.py",
              REPO / "src/simbricks/THLink_flit_engine.hh",
              REPO / "src/simbricks/THLink_transport.cc"]
    provenance = {"kind": "actual_gem5_SimBricks_FLIT_pool_experiment",
        "sha256": {str(p): sha(p) for p in inputs}, "cases": cases,
        "cpu_application": False, "backend": "native_Type3_simple30ns",
        "virtual_tick_ps": 1, "serializer_ns": 8,
        "wire_format": "Standard256B semantic slots, not wire-bit encoding",
        "measurement": "packet acceptance to complete response; separate write/read phases",
        "stop_tick": 10000000, "response_backpressure_test_ns": 7,
        "access_8B": "protocol-direct request, not WB CPU8B-store prediction"}
    prior = args.output / "provenance.json"
    if args.resume and prior.exists():
        previous = json.loads(prior.read_text())
        if previous.get("sha256") != provenance["sha256"]:
            raise RuntimeError("Cannot resume cases measured with different model/binary/script inputs; "
                               "choose a fresh --output directory")
    write_json(args.output / "provenance.json", provenance)
    measurements = []
    started = time.monotonic()
    for case in cases:
        cached = args.output / case["name"] / "metrics.json"
        if args.resume and cached.exists():
            verified = json.loads((cached.parent / "summary.json").read_text())
            assert verified.get("verified") and verified.get("actual_flit_conservation") == "PASS"
            assert verified.get("case") == case
            measurements.append(json.loads(cached.read_text()))
        else:
            measurements.append(run_case(args, case))
    for path, digest in provenance["sha256"].items():
        assert sha(Path(path)) == digest, f"input changed during matrix: {path}"
    flattened = [r for m in measurements for r in m["per_host_phase"]]
    with (args.output / "measurements.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(flattened[0]))
        writer.writeheader()
        writer.writerows(flattened)
    write_json(args.output / "measurements.json", measurements)
    write_json(args.output / "index.json", {"verified_cases": len(measurements),
        "wall_seconds": time.monotonic() - started, "scope": provenance["kind"]})
    print(json.dumps({"output": str(args.output), "verified_cases": len(measurements)}, indent=2))


if __name__ == "__main__":
    main()
