#!/usr/bin/env python3
"""Run real SE CPU/cache memory programs over the static pooled PBR fabric.

STREAM-derived kernels and pointer rings are application benchmarks. They are
not the product's deterministic transaction generator or standard STREAM scores.
All measured time comes from synchronous timing-mode gem5, never host wall time.
"""
import argparse
from copy import deepcopy
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "configs/simbricks"))
from THLink_pbr_config import compile_topology, load_topology


def write_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    temporary.replace(path)


def load_json(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def active_topology(source, count):
    """Keep physical memory capacity, but remove unused host connections."""
    result = deepcopy(source)
    hosts = sorted((n for n in result["nodes"] if n["kind"] == "host"),
                   key=lambda n: n["host_id"])
    if not 1 <= count <= len(hosts):
        raise ValueError("requested host count exceeds topology")
    removed = {n["id"] for n in hosts[count:]}
    pids = {n["pid"] for n in hosts[count:]}
    disconnected = set()
    for link in result["links"]:
        a, b = link["a"], link["b"]
        if a.split(".")[0] in removed:
            disconnected.add(b)
        if b.split(".")[0] in removed:
            disconnected.add(a)
    result["links"] = [l for l in result["links"]
                       if l["a"].split(".")[0] not in removed
                       and l["b"].split(".")[0] not in removed]
    result["nodes"] = [n for n in result["nodes"] if n["id"] not in removed]
    for node in result["nodes"]:
        if node["kind"] != "switch":
            continue
        excluded = {p["name"] for p in node["ports"]
                    if node["id"] + "." + p["name"] in disconnected}
        node["ports"] = [p for p in node["ports"] if p["name"] not in excluded]
        node["routes"] = [r for r in node["routes"]
                          if r["ingress"] not in excluded and r["egress"] not in excluded
                          and r["dpid"] not in pids]
        for key in ("decoders", "bindings", "ld_mappings"):
            node[key] = [v for v in node.get(key, []) if v["host_pid"] not in pids]
    return result


def stop_processes(processes):
    for p in processes.values():
        if p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    for p in processes.values():
        p.wait()


def tail(path, count=35):
    if not path.is_file():
        return "(no log)"
    return "\n".join(path.read_text(errors="replace").splitlines()[-count:])


def verify(snapshot, results, args):
    stop_ticks = {r.get("stop_tick", r.get("tick")) for r in results.values()}
    if len(stop_ticks) != 1:
        raise RuntimeError(f"model stop ticks disagree: {stop_ticks}")
    total = 0
    host_reports = {}
    expected_ld = set()
    roi_intervals = []
    for name, node in snapshot["nodes"].items():
        value = results[name]
        fabric = value["fabric"]
        if not fabric.get("idle"):
            raise RuntimeError(f"{name}: transport or requests did not drain")
        if fabric.get("errors", 0) or fabric.get("error_responses", 0) or fabric.get("decode_errors", 0) or fabric.get("access_errors", 0):
            raise RuntimeError(f"{name}: unexpected THLink diagnostics")
        transport = fabric["transport"]
        if not transport["sync"] or transport["protocol_version"] != 3:
            raise RuntimeError(f"{name}: benchmark must use synchronous PBR v3")
        for link in transport["links"]:
            if len(link["channels"]) != 6:
                raise RuntimeError(f"{name}: expected six protocol-v3 credit classes")
            if any(c["rx_used"] or c["reserved"] or c["tx_credits"] != snapshot["transport"]["queue_depth"]
                   for c in link["channels"]):
                raise RuntimeError(f"{name}: credit channel did not drain")
        if node["kind"] != "host":
            continue
        if not value.get("passed") or not value.get("benchmark"):
            raise RuntimeError(f"{name}: program did not validate its results")
        records = value["benchmark"]
        if isinstance(records, dict):
            records = [records]
        if any(not item.get("validation") for item in records):
            raise RuntimeError(f"{name}: application data validation failed")
        if fabric["accepted"] != fabric["completed"]:
            raise RuntimeError(f"{name}: incomplete application requests")
        total += fabric["accepted"]
        if args.placement == "local":
            if fabric["accepted"]:
                raise RuntimeError(f"{name}: local baseline unexpectedly accessed THLink")
        else:
            if not fabric["accepted"]:
                raise RuntimeError(f"{name}: remote benchmark never reached THLink")
            target = node["windows"][0 if args.placement == "near" else 1]
            paths = [p for p in snapshot["paths"] if p["host"] == name and p["base"] == target["base"]]
            if len(paths) != 1:
                raise RuntimeError("benchmark mapping has no unique THLink path")
            expected_ld.add((paths[0]["device"], paths[0]["ld_id"]))
        roi = value.get("roi", [])
        if not roi:
            raise RuntimeError(f"{name}: no measured CPU ROI")
        if any(r.get("instructions", 0) <= 0 for r in roi):
            raise RuntimeError(f"{name}: ROI did not execute CPU instructions")
        roi_requests = sum(r["fabric_delta"]["accepted"] for r in roi)
        if args.placement == "local" and roi_requests:
            raise RuntimeError(f"{name}: local ROI unexpectedly accessed THLink")
        host_reports[name] = {"benchmark": records, "roi": roi,
                              "mapping": value["mapping"], "hardware": value["hardware"],
                              "fabric": fabric,
                              "roi_THLink_transactions": roi_requests,
                              "roi_remote_memory_observed": args.placement != "local" and roi_requests > 0}
        start, end = roi[0]["start"]["tick"], roi[-1]["end"]["tick"]
        if end <= start:
            raise RuntimeError(f"{name}: nonpositive virtual ROI duration")
        roi_intervals.append((start, end))
    device_total = 0
    used_ld = set()
    for name, node in snapshot["nodes"].items():
        if node["kind"] != "device":
            continue
        result = results[name]
        f = result["fabric"]
        if not (f["accepted"] == f["completed"] == f["backend_requests"] == f["backend_responses"]):
            raise RuntimeError(f"{name}: native backend accounting mismatch")
        if not result.get("native_backend", {}).get("native_drain_complete"):
            raise RuntimeError(f"{name}: native media did not drain")
        device_total += f["accepted"]
        used_ld.update((name, ld["ld_id"]) for ld in f["logical_devices"] if ld["reads"] + ld["writes"])
    if total != device_total or used_ld != expected_ld:
        raise RuntimeError(f"placement/LD evidence mismatch: host={total},device={device_total},actual={used_ld},expected={expected_ld}")
    overlap = max(0, min(e for _, e in roi_intervals) - max(s for s, _ in roi_intervals))
    if len(host_reports) > 1 and not overlap:
        raise RuntimeError("multi-host benchmark ROIs did not overlap; no concurrent result")
    return {"verified": True, "timing_mode": "synchronous-gem5-SE",
            "benchmark_variant": True, "standard_stream_compliant": False,
            "original_lmbench_binary": False, "placement": args.placement,
            "cpu": args.cpu, "native_media": args.native_media,
            "process_count": len(results), "host_count": len(host_reports),
            "roi_overlap_ns": overlap / 1000.0,
            "multi_host_roi_overlap_verified": len(host_reports) > 1 and overlap > 0,
            "hosts": host_reports,
            "whole_program_THLink_transactions": total,
            "active_device_ld": [list(x) for x in sorted(used_ld)],
            "results": results}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--topology", type=Path, default=REPO / "configs/simbricks/topologies/pbr_pool.json")
    p.add_argument("--gem5", type=Path, default=REPO / "build/X86/gem5.opt")
    p.add_argument("--binary", type=Path, default=REPO / "output/benchmarks/bin/THLink_mem_bench")
    p.add_argument("--output", type=Path)
    p.add_argument("--benchmark", choices=("stream", "chase"), default="chase")
    p.add_argument("--placement", choices=("local", "near", "far"), default="near")
    p.add_argument("--hosts", type=int, choices=(1, 2), default=1)
    p.add_argument("--bytes", type=int)
    p.add_argument("--iterations", type=int, default=3)
    p.add_argument("--steps", type=int, default=4096)
    p.add_argument("--pattern", choices=("stride", "random"), default="random")
    p.add_argument("--stride", type=int, default=64)
    p.add_argument("--cpu", choices=("timing",), default="timing",
                   help="O3 is disabled pending a gem5 SE exit/drain fix")
    p.add_argument("--l1d-size", default="16KiB")
    p.add_argument("--l2-size", default="64KiB")
    p.add_argument("--native-media", choices=("simple", "ddr"), default="simple")
    p.add_argument("--queue-depth", type=int, default=8)
    p.add_argument("--ring-entries", type=int, default=256)
    p.add_argument("--timeout", type=float, default=180)
    p.add_argument("--max-ticks", type=int, default=300000000000)
    p.add_argument("--status-interval-ticks", type=int, default=10000000)
    p.add_argument("--trace", action="store_true")
    args = p.parse_args(argv)
    if args.bytes is None:
        args.bytes = 196608 if args.benchmark == "stream" else 262144
    if min(args.bytes, args.iterations, args.steps, args.stride, args.max_ticks, args.status_interval_ticks) <= 0:
        p.error("sizes/counts/tick limits must be positive")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        p.error("timeout must be finite and positive")
    if args.bytes % 4096 or (args.benchmark == "stream" and args.bytes % 12288):
        p.error("working set must be page aligned; STREAM span must be a multiple of 3*4096")
    for binary in (args.gem5, args.binary):
        if not binary.is_file() or not os.access(binary, os.X_OK):
            p.error(f"executable is missing: {binary}")
    stamp = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d-%H%M%S")
    out = (args.output or REPO / f"output/benchmarks/{args.benchmark}-{args.placement}-{stamp}").resolve()
    out.mkdir(parents=True, exist_ok=False)
    stop_file = out / "common.stop"
    source = active_topology(load_topology(args.topology), args.hosts)
    processes, logs, commands = {}, {}, {}
    started = time.monotonic()
    deadline = started + args.timeout
    report = {"verified": False, "wall_seconds": None, "commands": commands,
              "parameters": {key: str(value) if isinstance(value, Path) else value for key, value in vars(args).items()}}
    def git_output(*command):
        return subprocess.check_output(["git", *command], cwd=REPO, text=True).strip()
    sources = [Path(__file__).resolve(),
               REPO / "configs/simbricks/THLink_pbr_bench_host.py",
               REPO / "configs/simbricks/THLink_pbr_bench_endpoint.py",
               REPO / "tests/THLink_tests/benchmarks/THLink_mem_bench.c"]
    manifest = args.binary.resolve().parent / "build-manifest.json"
    report["provenance"] = {
        "git_revision": git_output("rev-parse", "HEAD"),
        "git_branch": git_output("branch", "--show-current"),
        "git_status": git_output("status", "--short"),
        "binary_sha256": sha256_file(args.binary),
        "gem5_sha256": sha256_file(args.gem5),
        "source_sha256": {str(path.relative_to(REPO)): hashlib.sha256(path.read_bytes()).hexdigest()
                          for path in sources},
        "build_manifest": load_json(manifest),
    }
    write_json(out / "invocation.json", [sys.executable, str(Path(__file__).resolve()), *(sys.argv[1:] if argv is None else argv)])
    try:
        with tempfile.TemporaryDirectory(prefix="sb-THLink-bench-") as private:
            snapshot = compile_topology(source, private, queue_depth=args.queue_depth, ring_entries=args.ring_entries)
            snapshot["transport"]["wall_timeout_ms"] = max(30000, int(args.timeout * 1000))
            snapshot_path = out / "snapshot.json"
            write_json(snapshot_path, snapshot)
            for name in snapshot["launch_order"]:
                node = snapshot["nodes"][name]
                connectors = [Path(link["socket"]) for link in snapshot["links"]
                              if name in (link["a"].split(".")[0], link["b"].split(".")[0])
                              and link["listen"].split(".")[0] != name]
                while not all(path.exists() for path in connectors):
                    if time.monotonic() >= deadline or any(v.poll() is not None for v in processes.values()):
                        raise RuntimeError(f"startup failed while waiting for {name} listeners")
                    time.sleep(0.01)
                directory = out / name
                directory.mkdir()
                command = [str(args.gem5.resolve()), "--listener-mode=off", "-d", str(directory)]
                common = ["--snapshot", str(snapshot_path), "--node", name,
                          "--stop-file", str(stop_file), "--max-ticks", str(args.max_ticks),
                          "--status-interval-ticks", str(args.status_interval_ticks)]
                if node["kind"] == "host":
                    benchmark_argv = [str(args.binary.resolve()), "--benchmark", args.benchmark,
                                      "--base", "0x1000000000", "--bytes", str(args.bytes),
                                      "--iterations", str(args.iterations), "--steps", str(args.steps),
                                      "--pattern", args.pattern, "--stride", str(args.stride),
                                      "--seed", str(node["test"]["host_id"] + 1)]
                    command += [str(REPO / "configs/simbricks/THLink_pbr_bench_host.py"),
                                "--binary", str(args.binary.resolve()), "--placement", args.placement,
                                "--mapped-size", str(args.bytes), "--cpu", args.cpu,
                                "--local-media", args.native_media,
                                "--l1d-size", args.l1d_size, "--l2-size", args.l2_size,
                                "--command-json", json.dumps(benchmark_argv)]
                else:
                    command += [str(REPO / "configs/simbricks/THLink_pbr_bench_endpoint.py"),
                                "--native-media", args.native_media]
                command += common
                if args.trace:
                    command += ["--trace"]
                log = (directory / "process.log").open("w")
                logs[name] = log
                commands[name] = command
                processes[name] = subprocess.Popen(command, cwd=REPO, stdout=log,
                                                   stderr=subprocess.STDOUT, start_new_session=True)
            write_json(out / "commands.json", commands)
            hosts = [name for name, n in snapshot["nodes"].items() if n["kind"] == "host"]
            while True:
                exited = [name for name, proc in processes.items() if proc.poll() is not None]
                if exited:
                    raise RuntimeError(f"models exited before common stop: {exited}")
                if time.monotonic() >= deadline:
                    raise TimeoutError("benchmark wall-clock limit exceeded")
                statuses = {name: load_json(out / name / "status.json") for name in processes}
                if all(statuses.get(name) and statuses[name].get("program_done") for name in hosts):
                    if all(s and s.get("fabric", {}).get("idle") for s in statuses.values()):
                        stop = max(s["tick"] for s in statuses.values()) + max(1000000000, 20 * args.status_interval_ticks)
                        if stop >= args.max_ticks:
                            raise RuntimeError("insufficient simulated-time slack for coordinated stop")
                        temporary = stop_file.with_suffix(".tmp")
                        temporary.write_text(str(stop) + "\n")
                        temporary.replace(stop_file)
                        report["coordinated_stop_tick"] = stop
                        break
                time.sleep(0.01)
            for name, proc in processes.items():
                proc.wait(timeout=max(0.01, deadline - time.monotonic()))
                if proc.returncode:
                    raise RuntimeError(f"{name}: failed after common stop")
            results = {name: load_json(out / name / "result.json") for name in processes}
            if any(not value for value in results.values()):
                raise RuntimeError("missing model results")
            report.update(verify(snapshot, results, args))
    except Exception as error:
        report["error"] = f"{type(error).__name__}: {error}"
        stop_processes(processes)
        for log in logs.values():
            log.flush()
        report["log_tails"] = {name: tail(out / name / "process.log") for name in processes}
        print(report["error"], file=sys.stderr, flush=True)
        for name, value in report["log_tails"].items():
            print(f"{name}:\n{value}", file=sys.stderr)
    finally:
        stop_processes(processes)
        for log in logs.values():
            log.close()
        report["wall_seconds"] = time.monotonic() - started
        report["returncodes"] = {name: proc.returncode for name, proc in processes.items()}
        report["partial_status"] = {name: load_json(out / name / "status.json") for name in processes}
        write_json(out / "summary.json", report)
    print("THLink_CPU_BENCH_RESULT " + json.dumps({"verified": report["verified"], "output": str(out),
                                                "wall_seconds": report["wall_seconds"]}), flush=True)
    return 0 if report["verified"] else 1


if __name__ == "__main__":
    sys.exit(main())
