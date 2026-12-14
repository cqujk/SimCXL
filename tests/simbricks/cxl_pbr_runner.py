#!/usr/bin/env python3
"""Exercise the static pooled PBR models as six real gem5 processes.

The matrix retains the original native Type-3 backend, checks physical
address-translation traces, and compares model events under wall-clock
perturbations. Runtime negative tests inject a faulty installed snapshot only
after normal topology preflight, without adding a product fault-injection flag.

Example:
    python3 tests/simbricks/cxl_pbr_runner.py --quick

--quick retains ASIC/simple, depth-one and native-queue pressure, ASIC/DDR,
nonzero DPA Skip, a pure-transit switch, wall-clock perturbations and both
runtime negative cases.
The full matrix additionally calibrates the FPGA/simple native protocol path.
"""

from collections import defaultdict
from contextlib import contextmanager
from copy import deepcopy
import argparse
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import sys
import time


REPO = Path(__file__).resolve().parents[2]
LAUNCHER = REPO / "scripts/run_simbricks_cxl_pbr.py"
TOPOLOGY = REPO / "configs/simbricks/topologies/pbr_pool.json"
Q = 1 << 28
DECODE_ERROR = 1                 # cxl_pbr_protocol.hh simulation ABI.
MODEL_PREFIXES = ("host_", "switch_", "device_")


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def launcher_module():
    name = "simcxl_pbr_product_launcher"
    spec = importlib.util.spec_from_file_location(name, LAUNCHER)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def trace_events(directory, node):
    path = directory / node / "fabric.jsonl"
    if not path.is_file():
        raise RuntimeError(f"{node}: missing trace {path}")
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def verify_boundaries(snapshot, summary):
    """Prove that the test source actually visits both sides of an HDM seam."""
    checked = {}
    for name, node in snapshot["nodes"].items():
        if node["kind"] != "host":
            continue
        windows = sorted(node["windows"], key=lambda item: item["base"])
        if len(windows) != 2 or windows[0]["base"] + windows[0]["size"] != windows[1]["base"]:
            raise RuntimeError("this matrix requires the example's two adjacent windows per host")
        seam = windows[1]["base"]
        expected = {seam - 64, seam}
        events = summary["results"][name]["tester"]["events"]
        for phase in ("write", "read"):
            addresses = {event["address"] for event in events
                         if event["kind"] == "tx" and event["phase"] == phase}
            if not expected <= addresses:
                raise RuntimeError(f"{name}: {phase} traffic did not test both sides of the HDM seam")
        checked[name] = {"last_line_before_seam": seam - 64,
                         "first_line_after_seam": seam}
    return checked


def verify_translation(snapshot, summary, directory, *, require_skip=False):
    """Check actual per-request DPA/backing addresses, not just readback data."""
    report = {}
    observed_skip = 0
    for name, node in snapshot["nodes"].items():
        if node["kind"] != "device":
            continue
        decoders = defaultdict(list)
        for decoder in node["ld_decoders"]:
            decoders[decoder["ld_id"]].append(decoder)
        installed = {}
        for ld, rows in decoders.items():
            dpa_end, entries = 0, []
            for row in sorted(rows, key=lambda item: item["base"]):
                dpa_base = dpa_end + row["dpa_skip"]
                entries.append({**row, "derived_dpa_base": dpa_base})
                dpa_end = dpa_base + row["size"]
            installed[ld] = entries

        events = trace_events(directory, name)
        dpa_events = [e for e in events if e["event"] == "device_hpa_to_dpa"]
        backend_events = [e for e in events if e["event"] == "device_backend_send"]
        expected_count = summary["results"][name]["model"]["backend_requests"]
        if len(dpa_events) != expected_count or len(backend_events) != expected_count:
            raise RuntimeError(f"{name}: missing HPA/DPA or backend issue trace records")

        identities = []
        by_address = defaultdict(dict)
        for kind, records in (("dpa", dpa_events), ("backend", backend_events)):
            seen = set()
            for event in records:
                key = (event["ld_id"], event["txn"])
                if key in seen:
                    raise RuntimeError(f"{name}: duplicate {kind} trace for LD/tag {key}")
                seen.add(key)
                matches = [d for d in installed.get(event["ld_id"], ())
                           if d["base"] <= event["address"]
                           and event["address"] + event["length"] <= d["base"] + d["size"]]
                if len(matches) != 1:
                    raise RuntimeError(f"{name}: request lacks one LD-scoped decoder: {event}")
                decoder = matches[0]
                dpa = decoder["derived_dpa_base"] + event["address"] - decoder["base"]
                backend = node["backend"]["backend_base"] + decoder["backing_base"] + dpa
                expected = dpa if kind == "dpa" else backend
                if event["aux"] != expected:
                    raise RuntimeError(f"{name}: actual {kind} address {event['aux']:#x} "
                                       f"!= expected {expected:#x}, LD/tag={key}")
                if kind == "dpa" and decoder["dpa_skip"]:
                    observed_skip += 1
                if kind == "backend":
                    by_address[(event["address"], event["length"], event["opcode"])][event["ld_id"]] = backend
            identities.append(seen)
        if identities[0] != identities[1]:
            raise RuntimeError(f"{name}: HPA-to-DPA traces and backend operations differ")

        isolated_pairs = 0
        for addresses in by_address.values():
            values = list(addresses.values())
            if len(values) != len(set(values)):
                raise RuntimeError(f"{name}: distinct private LDs aliased the same backing address")
            isolated_pairs += len(values) * (len(values) - 1) // 2
        all_decoders = [(ld, entry) for ld, entries in installed.items() for entry in entries]
        has_alias_challenge = any(
            left_ld != right_ld and left["base"] < right["base"] + right["size"]
            and right["base"] < left["base"] + left["size"]
            for i, (left_ld, left) in enumerate(all_decoders)
            for right_ld, right in all_decoders[i + 1:])
        if has_alias_challenge and not isolated_pairs:
            raise RuntimeError(f"{name}: workload did not challenge equal HPA values in different LDs")
        report[name] = {"hpa_to_dpa_checks": len(dpa_events),
                        "backend_address_checks": len(backend_events),
                        "private_equal_hpa_pairs_checked": isolated_pairs,
                        "installed_decoders": installed}
    if require_skip and not observed_skip:
        raise RuntimeError("DPA Skip scenario did not execute a request through a nonzero Skip decoder")
    result = {"verified": True, "nonzero_skip_requests_checked": observed_skip,
              "devices": report, "boundaries": verify_boundaries(snapshot, summary)}
    write_json(directory / "address-verified.json", result)
    return result


def clean_semantics(value):
    """Exclude only synchronization bookkeeping and explicit wall-pause flags."""
    ignored = {"gate_events", "sync_sent", "sync_received",
               "paused", "pause_wall_ms", "wall_pause_ms"}
    if isinstance(value, dict):
        return {key: clean_semantics(item) for key, item in value.items() if key not in ignored}
    if isinstance(value, list):
        return [clean_semantics(item) for item in value]
    return value


def semantic_signature(summary, directory):
    result = {}
    for name, node in summary["results"].items():
        result[name] = clean_semantics({
            key: node[key] for key in ("model", "tester", "native_backend") if key in node
        })
        result[name]["model_events"] = [e for e in trace_events(directory, name)
                                         if e["event"].startswith(MODEL_PREFIXES)]
    return result


def signature_hash(value):
    data = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


def first_difference(left, right, path="$"):
    if type(left) is not type(right):
        return f"{path}: type differs"
    if isinstance(left, dict):
        if left.keys() != right.keys():
            return f"{path}: keys differ"
        for key in left:
            difference = first_difference(left[key], right[key], f"{path}.{key}")
            if difference:
                return difference
    elif isinstance(left, list):
        if len(left) != len(right):
            return f"{path}: length {len(left)} != {len(right)}"
        for index, (a, b) in enumerate(zip(left, right)):
            difference = first_difference(a, b, f"{path}[{index}]")
            if difference:
                return difference
    elif left != right:
        return f"{path}: {left!r} != {right!r}"
    return None


@contextmanager
def launcher_arguments(arguments):
    # The product launcher records sys.argv as provenance even when main(argv)
    # is invoked directly; keep that record faithful to this exact case.
    previous = sys.argv
    sys.argv = [str(LAUNCHER), *arguments]
    try:
        yield
    finally:
        sys.argv = previous


def run_launcher(launcher, arguments):
    with launcher_arguments(arguments):
        status = launcher.main(arguments)
    if status != 0:
        raise RuntimeError(f"product launcher returned unexpected status {status}")


def case_arguments(args, topology, output, *, mode="asic", media="simple", depth=2,
                   native_queue=None, late_start=0, pause=0):
    arguments = ["--gem5", str(args.gem5.resolve()), "--topology", str(topology),
                 "--output", str(output), "--native-mode", mode, "--native-media", media,
                 "--queue-depth", str(depth), "--transactions", str(args.transactions),
                 "--stop-tick", str(args.stop_tick), "--timeout", str(args.timeout)]
    if args.parallel_start:
        arguments.append("--parallel-start")
    if native_queue is not None:
        arguments += ["--native-queue-size", str(native_queue)]
    if late_start:
        arguments += ["--late-start-ms", str(late_start)]
    if pause:
        arguments += ["--pause-wall-ms", str(pause)]
    return arguments


def remote_path(snapshot):
    paths = [path for path in snapshot["paths"] if len(path["request_switches"]) > 1]
    if not paths:
        raise RuntimeError("negative tests require a host path across an ISL")
    return min(paths, key=lambda path: (snapshot["nodes"][path["host"]]["test"]["host_id"],
                                       path["base"]))


@contextmanager
def faulty_installed_snapshot(launcher, fault, evidence):
    """Inject after preflight; this hook exists only in the regression suite."""
    original = launcher.compile_topology

    def compile_with_fault(*arguments, **keywords):
        snapshot = original(*arguments, **keywords)
        path = remote_path(snapshot)
        host = path["host"]
        if fault == "switch-decode":
            name = path["request_switches"][-1]
            node = snapshot["nodes"][name]
            before = node["params"]["decoders"]
            node["params"]["decoders"] = [row for row in before
                                               if int(row.split(",")[0], 0) != path["host_pid"]]
            if len(before) == len(node["params"]["decoders"]):
                raise RuntimeError("switch fault injection did not remove a decoder")
            event = "switch_request_error"
        elif fault == "device-decode":
            name = path["device"]
            node = snapshot["nodes"][name]
            rows = node["params"]["ld_decoders"]
            parsed = [[int(field, 0) for field in row.split(",")] for row in rows]
            high = max(row[1] + row[2] for row in parsed)
            replacement = ((high + Q - 1) // Q + 1) * Q
            changed = False
            for index, row in enumerate(parsed):
                if row[0] == path["ld_id"] and row[1] <= path["base"] < row[1] + row[2]:
                    before = rows[index]
                    row[1] = replacement
                    rows[index] = ",".join(map(str, row))
                    changed = True
                    break
            if not changed:
                raise RuntimeError("device fault injection did not move a decoder")
            event = "device_decode_error"
        else:
            raise RuntimeError(f"unknown snapshot fault {fault}")
        evidence.update(fault=fault, host=host, host_pid=path["host_pid"],
                        source_node=name, source_event=event, ld_id=path["ld_id"],
                        expected_status=DECODE_ERROR)
        return snapshot

    launcher.compile_topology = compile_with_fault
    try:
        yield
    finally:
        launcher.compile_topology = original


def run_negative(launcher, args, topology, directory, fault):
    evidence = {}
    expected_exception = None
    started = time.monotonic()
    with faulty_installed_snapshot(launcher, fault, evidence):
        try:
            run_launcher(launcher, case_arguments(args, topology, directory))
        except RuntimeError as error:
            expected_exception = error
    if expected_exception is None:
        raise RuntimeError(f"{fault}: injected invalid installed state unexpectedly passed")
    failure_path = directory / "failure.json"
    if not failure_path.is_file():
        raise RuntimeError(f"{fault}: failure did not produce a child-cleanup report") from expected_exception
    failure = json.loads(failure_path.read_text())
    error = failure.get("error", "").lower()
    if "timeout" in error or "timed out" in error:
        raise RuntimeError(
            f"{fault}: error routing hung rather than returning a response"
        ) from expected_exception
    snapshot = json.loads((directory / "snapshot.json").read_text())
    returncodes = failure.get("returncodes", {})
    if set(returncodes) != set(snapshot["nodes"]) or any(code is None for code in returncodes.values()):
        raise RuntimeError(f"{fault}: a model process was never started or remained alive")
    if returncodes[evidence["host"]] == 0:
        raise RuntimeError(f"{fault}: target tester did not reject the error packet")
    if (directory / "summary.json").exists():
        raise RuntimeError(f"{fault}: failed run retained a success summary")
    source_events = [e for e in trace_events(directory, evidence["source_node"])
                     if e["event"] == evidence["source_event"]]
    if fault == "switch-decode":
        source_events = [e for e in source_events
                         if e["status"] == DECODE_ERROR and e["dpid"] == evidence["host_pid"]]
    else:
        source_events = [e for e in source_events if e["ld_id"] == evidence["ld_id"]]
    host_events = trace_events(directory, evidence["host"])
    error_responses = [e for e in host_events
                       if e["event"] == "host_response_recv" and e["status"] == DECODE_ERROR]
    matched = [(source, response) for source in source_events for response in error_responses
               if source["txn"] == response["txn"]]
    if not matched:
        raise RuntimeError(f"{fault}: no error trace reached its source host") from expected_exception
    source, response = matched[0]
    accepts = [e for e in host_events if e["event"] == "host_accept" and e["txn"] == response["txn"]]
    if len(accepts) != 1:
        raise RuntimeError(f"{fault}: returned error cannot be matched to one accepted host transaction")
    request = accepts[0]
    expected_opcode = 3 if request["opcode"] == 0 else 4  # MemData or Cmp.
    if (response["opcode"] != expected_opcode or response["format"] != 0
            or response["address"] != 0 or response["length"] != request["length"]):
        raise RuntimeError(f"{fault}: incorrect error response opcode, format, or metadata")
    log = (directory / evidence["host"] / "process.log").read_text(errors="replace")
    if "invalid/error response" not in log:
        raise RuntimeError(f"{fault}: host did not deliver the error to the checked gem5 requester")
    report = {"verified": True, **evidence, "request": request,
              "source_error": source, "host_response": response,
              "no_live_model_processes": True, "returncodes": returncodes,
              "elapsed_seconds": time.monotonic() - started,
              "failure_report": str(failure_path)}
    write_json(directory / "negative-verified.json", report)
    return report


def make_skip_topology(launcher, source, output):
    """Keep the shipped address topology but place LD0 behind a real DPA hole."""
    result = deepcopy(source)
    snapshot = launcher.compile_topology(result, "/tmp/pbr-matrix-inspect")
    local = next((path for path in snapshot["paths"] if len(path["request_switches"]) == 1), None)
    if local is None:
        raise RuntimeError("DPA Skip case requires the example's local memory device")
    device = next(node for node in result["nodes"] if node["id"] == local["device"])
    by_ld = defaultdict(list)
    for decoder in device["ld_decoders"]:
        by_ld[decoder["ld_id"]].append(decoder)
    if set(by_ld) != {0, 1} or any(len(rows) != 1 or rows[0]["size"] != Q for rows in by_ld.values()):
        raise RuntimeError("DPA Skip fixture expects the example's two one-window 256MiB LDs")
    device["capacity"] = 4 * Q
    by_ld[0][0].update(dpa_skip=Q, backing_base=0)
    by_ld[1][0].update(dpa_skip=0, backing_base=2 * Q)
    # Re-run normal preflight on the actual modified configuration.
    launcher.compile_topology(result, "/tmp/pbr-matrix-inspect")
    write_json(output, result)
    return output


def make_transit_topology(launcher, source, output):
    """Split the example's one ISL with a two-FPort, decoder-free switch."""
    result = deepcopy(source)
    snapshot = launcher.compile_topology(result, "/tmp/pbr-matrix-inspect")
    remote = [path for path in snapshot["paths"] if len(path["request_switches"]) > 1]
    pairs = {tuple(path["request_switches"]) for path in remote}
    if len(pairs) != 1 or len(next(iter(pairs), ())) != 2:
        raise RuntimeError("transit fixture requires the example's one common two-switch remote path")
    left, right = next(iter(pairs))
    by_name = {node["id"]: node for node in result["nodes"]}
    if "transit" in by_name:
        raise RuntimeError("transit fixture reserves the node name 'transit'")
    fabric = {}
    for name in (left, right):
        ports = [port for port in by_name[name]["ports"] if port["kind"] == "fabric"]
        if len(ports) != 1:
            raise RuntimeError("transit fixture requires one Fabric Port on each original switch")
        fabric[name] = ports[0]
    left_endpoint = f'{left}.{fabric[left]["name"]}'
    right_endpoint = f'{right}.{fabric[right]["name"]}'
    matches = [index for index, link in enumerate(result["links"])
               if {link["a"], link["b"]} == {left_endpoint, right_endpoint}]
    if len(matches) != 1:
        raise RuntimeError("transit fixture cannot identify the example's original ISL")
    used = {port["pid"] for node in result["nodes"] if node["kind"] == "switch"
            for port in node["ports"]}
    free = [pid for pid in range(0x50, 0xFFF) if pid not in used]
    if len(free) < 2:
        raise RuntimeError("transit fixture needs two unused assignable PIDs")
    left_port, right_port = "to_switch1", "to_switch2"
    destinations_right = {port["pid"] for port in by_name[right]["ports"]}
    destinations_left = {port["pid"] for port in by_name[left]["ports"]}
    transit = {
        "id": "transit", "kind": "switch",
        "ports": [{"name": left_port, "kind": "fabric", "pid": free[0]},
                  {"name": right_port, "kind": "fabric", "pid": free[1]}],
        "decoders": [], "bindings": [], "ld_mappings": [],
        "routes": ([{"ingress": left_port, "dpid": pid, "egress": right_port}
                    for pid in sorted(destinations_right)] +
                   [{"ingress": right_port, "dpid": pid, "egress": left_port}
                    for pid in sorted(destinations_left)]),
    }
    result["nodes"].append(transit)
    # Existing SW2 listens first; transit connects to it and listens for SW1.
    # This keeps process startup dependencies acyclic: SW2 -> T -> SW1.
    index = matches[0]
    result["links"][index:index + 1] = [
        {"a": left_endpoint, "b": f"transit.{left_port}",
         "listen": f"transit.{left_port}"},
        {"a": f"transit.{right_port}", "b": right_endpoint,
         "listen": right_endpoint},
    ]
    compiled = launcher.compile_topology(result, "/tmp/pbr-matrix-inspect")
    if len(compiled["nodes"]) != 7:
        raise RuntimeError("transit fixture did not produce exactly seven model processes")
    if any(path["request_switches"] != [left, "transit", right] or
           path["response_switches"] != [right, "transit", left]
           for path in compiled["paths"] if path["device"] == remote[0]["device"]):
        raise RuntimeError("transit fixture did not install the expected three-switch paths")
    write_json(output, result)
    return output


def verify_transit(summary, directory):
    """Prove an unbound, decoder-free switch actually preserves PBR headers."""
    result = summary["results"].get("transit", {})
    model = result.get("model", {})
    if (result.get("kind") != "switch" or model.get("decoder_count") != 0
            or model.get("binding_count") != 0 or model.get("local_bindings") != 0
            or len(model.get("ports", [])) != 2
            or any(port["kind"] != "fabric" for port in model.get("ports", []))):
        raise RuntimeError("transit case did not instantiate a pure two-FPort switch")
    events = trace_events(directory, "transit")
    invariant_fields = ("txn", "spid", "dpid", "ld_id", "opcode", "channel",
                        "format", "address", "length", "status")
    counts = {}
    for kind in ("request", "response"):
        received, sent = {}, {}
        for label, destination in ((f"switch_{kind}_recv", received),
                                   (f"switch_{kind}_send", sent)):
            for event in (item for item in events if item["event"] == label):
                # Requests use SPID; ordinary responses use the destination
                # host PID. Both must distinguish equal per-host Tag values.
                identity = event["spid"] if kind == "request" else event["dpid"]
                key = (identity, event["txn"], event["opcode"])
                if key in destination:
                    raise RuntimeError(f"transit duplicated a {kind} event for {key}")
                if event["format"] != 2 or event["ld_id"]:
                    raise RuntimeError("transit unexpectedly converted a PBR message to HBR/MLD")
                destination[key] = event
        if not received or received.keys() != sent.keys():
            raise RuntimeError(f"transit lost or fabricated a {kind}")
        expected_input, expected_output = (0, 1) if kind == "request" else (1, 0)
        for key, incoming in received.items():
            outgoing = sent[key]
            if any(incoming[field] != outgoing[field] for field in invariant_fields):
                raise RuntimeError(f"transit changed {kind} routing or transaction metadata: {key}")
            if incoming["link"] != expected_input or outgoing["link"] != expected_output:
                raise RuntimeError(f"transit used an incorrect {kind} forwarding direction")
            if outgoing["tick"] <= incoming["tick"]:
                raise RuntimeError("transit bypassed its modeled route/serialization time")
        counts[kind] = len(received)
    if counts["request"] != model["requests"] or counts["response"] != model["responses"]:
        raise RuntimeError("transit event counts differ from the actual model counters")
    report = {"verified": True, "model_process_count": summary["process_count"],
              "decoder_count": 0, "binding_count": 0,
              "request_headers_preserved": counts["request"],
              "response_headers_preserved": counts["response"]}
    write_json(directory / "transit-verified.json", report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gem5", type=Path, default=REPO / "build/X86/gem5.opt")
    parser.add_argument("--output", type=Path, default=REPO / "output/validation/cxl-pbr-matrix")
    parser.add_argument("--topology", type=Path, default=TOPOLOGY)
    parser.add_argument("--parallel-start", action="store_true",
                        help="Start all model processes before waiting for listeners")
    parser.add_argument("--quick", action="store_true",
                        help="Use four transactions and omit FPGA calibration")
    parser.add_argument("--cases", help="Comma-separated subset; wall-clock cases also run their baseline")
    parser.add_argument("--list", action="store_true",
                        help="List selected cases without launching any process")
    parser.add_argument("--transactions", type=int,
                        help="Even number in [4,1024]; default four quick, sixteen full")
    parser.add_argument("--stop-tick", type=int, default=50000000)
    parser.add_argument("--timeout", type=float, default=180.0,
                        help="Wall-clock timeout for each six-process run")
    parser.add_argument("--wall-delay-ms", type=int, default=200)
    args = parser.parse_args(argv)
    if args.transactions is None:
        args.transactions = 4 if args.quick else 16
    if not 4 <= args.transactions <= 1024 or args.transactions % 2:
        parser.error("transactions must be even and in [4,1024]")
    if args.stop_tick < 10000000 or not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("stop-tick must be >=10us and timeout finite and positive")
    if not 1 <= args.wall_delay_ms <= 60000:
        parser.error("wall-delay-ms must be in [1,60000]")
    cases = ["asic-simple"]
    if not args.quick:
        cases.append("fpga-simple")
    cases += ["depth-one", "native-pressure", "asic-ddr", "dpa-skip", "transit", "late-start", "wall-pause",
              "negative-switch-decode", "negative-device-decode"]
    if args.cases:
        selected = args.cases.split(",")
        if not selected or any(name not in cases for name in selected) or len(set(selected)) != len(selected):
            parser.error(f"cases must be unique members of {','.join(cases)}")
        if {"fpga-simple", "late-start", "wall-pause"} & set(selected):
            selected = list(set(selected) | {"asic-simple"})
        cases = [name for name in cases if name in selected]
    if args.list:
        print("\n".join(cases))
        return 0
    if not args.gem5.is_file() or not os.access(args.gem5, os.X_OK):
        parser.error(f"gem5 executable missing: {args.gem5}")
    launcher = launcher_module()
    source = launcher.load_topology(args.topology)
    inspection = launcher.compile_topology(source, "/tmp/pbr-matrix-inspect")
    kinds = [node["kind"] for node in inspection["nodes"].values()]
    if any(kinds.count(kind) != 2 for kind in ("host", "switch", "device")):
        parser.error("this regression matrix targets the two-host/two-switch/two-device example")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    for stale in ("summary.json", "failure.json"):
        (output / stale).unlink(missing_ok=True)
    base_topology = output / "topologies/base.json"
    write_json(base_topology, source)
    skip_topology = (make_skip_topology(launcher, source, output / "topologies/dpa-skip.json")
                     if "dpa-skip" in cases else None)
    transit_topology = (make_transit_topology(launcher, source, output / "topologies/transit.json")
                        if "transit" in cases else None)
    write_json(output / "invocation.json", [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]])
    report = {"verified": False, "quick": args.quick, "gem5": str(args.gem5.resolve()),
              "transactions": args.transactions, "stop_tick": args.stop_tick,
              "selected_cases": cases, "cases": []}
    baseline = None
    baseline_summary = None
    try:
        for name in cases:
            directory = output / name
            directory.mkdir(parents=True, exist_ok=True)
            for stale in ("negative-verified.json", "address-verified.json", "transit-verified.json"):
                (directory / stale).unlink(missing_ok=True)
            print(f"PBR MATRIX {name} START", flush=True)
            started = time.monotonic()
            if name.startswith("negative-"):
                fault = "switch-decode" if name == "negative-switch-decode" else "device-decode"
                result = run_negative(launcher, args, base_topology, directory, fault)
                entry = {"case": name, "verified": result["verified"],
                         "report": str(directory / "negative-verified.json")}
            else:
                options = {}
                topology = base_topology
                if name == "fpga-simple":
                    options["mode"] = "fpga"
                elif name == "depth-one":
                    options["depth"] = 1
                elif name == "native-pressure":
                    options["native_queue"] = 1
                elif name == "asic-ddr":
                    options["media"] = "ddr"
                elif name == "dpa-skip":
                    topology = skip_topology
                elif name == "transit":
                    topology = transit_topology
                elif name == "late-start":
                    options["late_start"] = args.wall_delay_ms
                elif name == "wall-pause":
                    options["pause"] = args.wall_delay_ms
                run_launcher(launcher, case_arguments(args, topology, directory, **options))
                summary = json.loads((directory / "summary.json").read_text())
                snapshot = json.loads((directory / "snapshot.json").read_text())
                addresses = verify_translation(snapshot, summary, directory,
                                                require_skip=name == "dpa-skip")
                signature = semantic_signature(summary, directory)
                entry = {"case": name, "verified": True,
                         "report": str(directory / "summary.json"),
                         "address_report": str(directory / "address-verified.json"),
                         "semantic_signature_sha256": signature_hash(signature),
                         "nonzero_skip_requests_checked": addresses["nonzero_skip_requests_checked"]}
                if name == "asic-simple":
                    baseline, baseline_summary = signature, summary
                elif name in ("late-start", "wall-pause"):
                    difference = first_difference(baseline, signature)
                    if difference:
                        raise RuntimeError(
                            f"{name}: wall-clock scheduling changed virtual semantics: {difference}"
                        )
                    entry["matches_asic_simple_virtual_semantics"] = True
                elif name == "depth-one":
                    for node, result in summary["results"].items():
                        if result["kind"] != "host":
                            continue
                        tester, model = result["tester"], result["model"]
                        # The host reserves an extra writeback slot. Count only
                        # accepted transactions, not rejected requests/responses.
                        peaks = {}
                        for phase in ("write", "read"):
                            current = peak = 0
                            for event in tester["events"]:
                                if event["phase"] == phase:
                                    current += {"tx": 1, "rx": -1}.get(event["kind"], 0)
                                    if current < 0:
                                        raise RuntimeError(f"{node}: unmatched {phase} response")
                                    peak = max(peak, current)
                            if current:
                                raise RuntimeError(f"{node}: incomplete {phase} transactions")
                            peaks[phase] = peak
                        if (model["pending_limit"] != 1 or model["write_pending_limit"] != 2
                                or peaks != {"write": 2, "read": 1}
                                or tester["max_outstanding"] != 2 or tester["retries"] < 1):
                            raise RuntimeError(f"{node}: unexpected depth-one pressure: {peaks}")
                elif name == "native-pressure":
                    rejects = sum(result["model"].get("backend_request_rejects", 0)
                                  for result in summary["results"].values() if result["kind"] == "device")
                    if not rejects:
                        raise RuntimeError("native queue-size-one case did not exercise backend retries")
                    entry["native_backend_rejections"] = rejects
                elif name == "transit":
                    transit = verify_transit(summary, directory)
                    entry["transit_report"] = str(directory / "transit-verified.json")
                    entry["request_headers_preserved"] = transit["request_headers_preserved"]
                    entry["response_headers_preserved"] = transit["response_headers_preserved"]
                elif name == "fpga-simple":
                    deltas = {node: result["tester"]["first_response"] -
                              baseline_summary["results"][node]["tester"]["first_response"]
                              for node, result in summary["results"].items() if result["kind"] == "host"}
                    if set(deltas.values()) != {90000}:
                        raise RuntimeError(
                            f"ASIC/FPGA native protocol round-trip delta is not 90ns: {deltas}"
                        )
                    entry["asic_fpga_first_response_delta_ps"] = deltas
            entry["elapsed_seconds"] = time.monotonic() - started
            report["cases"].append(entry)
            write_json(output / "progress.json", report)
            print(f"PBR MATRIX {name} PASS", flush=True)
    except Exception as error:
        write_json(output / "failure.json", {**report, "error": str(error)})
        raise
    report["verified"] = True
    write_json(output / "summary.json", report)
    print(f"SIMBRICKS PBR MATRIX PASS: {len(report['cases'])} cases; {output / 'summary.json'}", flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
