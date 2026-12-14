"""Fast launcher checks; no gem5 binary or prior benchmark output is needed.

Run from the repository root with:
    python3 -m unittest discover -s tests/THLink_tests -p 'test_pbr_bench.py' -v
"""

from copy import deepcopy
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[2]
TOPOLOGY = REPO / "configs/simbricks/topologies/pbr_pool.json"
SPEC = importlib.util.spec_from_file_location(
    "simTHLink_pbr_benchmark_launcher",
    REPO / "scripts/run_simbricks_THLink_bench.py",
)
LAUNCHER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(LAUNCHER)


def compile_fixture(hosts):
    source = LAUNCHER.load_topology(TOPOLOGY)
    active = LAUNCHER.active_topology(source, hosts)
    with tempfile.TemporaryDirectory(prefix="pbr-bench-test-") as channel:
        snapshot = LAUNCHER.compile_topology(active, channel)
    return snapshot


def completed_fixture(hosts=1, placement="near", intervals=None):
    """Construct successful per-process results from the compiled routes.

    Counters are synthetic test input, deliberately independent of gem5
    artifacts. The device counts follow the selected host-to-LD paths, while
    ROI counters exclude some whole-program initialization traffic.
    """
    snapshot = compile_fixture(hosts)
    results = {}
    depth = snapshot["transport"]["queue_depth"]
    for name, node in snapshot["nodes"].items():
        links = []
        for link in snapshot["links"]:
            if name not in (link["a"].split(".")[0], link["b"].split(".")[0]):
                continue
            links.append({"channels": [
                {"rx_used": 0, "reserved": 0, "tx_credits": depth}
                for _ in range(4)
            ]})
        fabric = {
            "idle": True, "errors": 0, "error_responses": 0,
            "decode_errors": 0, "access_errors": 0,
            "accepted": 0, "completed": 0, "reads": 0, "writes": 0,
            "transport": {"sync": True, "protocol_version": 2, "links": links},
        }
        results[name] = {
            "node": name, "kind": node["kind"], "passed": True,
            "stop_tick": 10_000_000, "fabric": fabric,
        }
        if node["kind"] == "device":
            fabric.update(backend_requests=0, backend_responses=0,
                          logical_devices=[
                              {"ld_id": ld, "reads": 0, "writes": 0}
                              for ld in sorted({d["ld_id"] for d in node["ld_decoders"]})
                          ])
            results[name]["native_backend"] = {"native_drain_complete": True}

    for name, node in snapshot["nodes"].items():
        if node["kind"] != "host":
            continue
        start, end = (intervals or {}).get(name, (1_000_000, 2_000_000))
        count = 0 if placement == "local" else 20
        roi_count = 0 if placement == "local" else 12
        result = results[name]
        result["fabric"].update(accepted=count, completed=count,
                                reads=count * 4 // 5, writes=count // 5)
        roi_delta = {"accepted": roi_count, "completed": roi_count,
                     "reads": roi_count, "writes": 0, "flits_sent": roi_count}
        result.update(
            program_done=True, cpu_switched_out=True, program_exit_code=0,
            benchmark=[{
                "benchmark": "chase", "validation": True,
                "elapsed_ns": (end - start) // 1000 - 20,
                "steps": 12, "bytes": 262144,
                "mapped_base": 0x1000000000,
            }],
            roi=[{
                "index": 0, "work_id": 0,
                "start": {"tick": start, "instructions": 100},
                "end": {"tick": end, "instructions": 220},
                "elapsed_ticks": end - start, "instructions": 120,
                "fabric_delta": roi_delta,
            }],
            mapping={"placement": placement, "cacheable": True},
            hardware={"cpu": "timing", "clock": "1GHz"},
        )
        if placement == "local":
            continue
        window = node["windows"][0 if placement == "near" else 1]
        path, = (p for p in snapshot["paths"]
                 if p["host"] == name and p["base"] == window["base"])
        device = results[path["device"]]["fabric"]
        for key in ("accepted", "completed", "backend_requests", "backend_responses"):
            device[key] += count
        logical_device, = (ld for ld in device["logical_devices"]
                           if ld["ld_id"] == path["ld_id"])
        logical_device["reads"] += count * 4 // 5
        logical_device["writes"] += count // 5

    args = SimpleNamespace(placement=placement, cpu="timing", native_media="simple",
                           hosts=hosts, benchmark="chase", bytes=262144,
                           steps=12, iterations=3, pattern="random", stride=64)
    return snapshot, results, args


class ActiveTopologyTests(unittest.TestCase):
    def test_one_and_two_host_topologies_compile_without_mutating_source(self):
        source = LAUNCHER.load_topology(TOPOLOGY)
        original = deepcopy(source)
        for hosts in (1, 2):
            with self.subTest(hosts=hosts):
                active = LAUNCHER.active_topology(source, hosts)
                with tempfile.TemporaryDirectory(prefix="pbr-bench-test-") as channel:
                    snapshot = LAUNCHER.compile_topology(active, channel)
                expected_hosts = {"hostA", "hostB"} if hosts == 2 else {"hostA"}
                self.assertEqual({name for name, node in snapshot["nodes"].items()
                                  if node["kind"] == "host"}, expected_hosts)
                self.assertEqual(len(snapshot["nodes"]), hosts + 4)
                self.assertEqual(len(snapshot["links"]), hosts + 3)
                self.assertEqual(set(snapshot["launch_order"]), set(snapshot["nodes"]))
                self.assertEqual({p["host"] for p in snapshot["paths"]}, expected_hosts)
                self.assertEqual(len(snapshot["paths"]), 2 * hosts)
                self.assertEqual(source, original)

    def test_host_removal_preserves_all_device_capacity_and_ld_partitions(self):
        source = LAUNCHER.load_topology(TOPOLOGY)
        original_devices = {node["id"]: node for node in source["nodes"]
                            if node["kind"] == "device"}
        for hosts in (1, 2):
            with self.subTest(hosts=hosts):
                active = LAUNCHER.active_topology(source, hosts)
                devices = {node["id"]: node for node in active["nodes"]
                           if node["kind"] == "device"}
                self.assertEqual(devices, original_devices)
                snapshot = compile_fixture(hosts)
                for name, original in original_devices.items():
                    self.assertEqual(snapshot["nodes"][name]["backend"]["capacity_bytes"],
                                     original["capacity"])
                    self.assertEqual(snapshot["nodes"][name]["ld_decoders"],
                                     original["ld_decoders"])

    def test_one_host_removes_host_b_connections_and_switch_mappings(self):
        source = LAUNCHER.load_topology(TOPOLOGY)
        host_b, = (node for node in source["nodes"] if node["id"] == "hostB")
        active = LAUNCHER.active_topology(source, 1)
        self.assertNotIn("hostB", {node["id"] for node in active["nodes"]})
        for link in active["links"]:
            self.assertNotIn("hostB", (link["a"].split(".")[0], link["b"].split(".")[0]))
        for node in active["nodes"]:
            if node["kind"] != "switch":
                continue
            self.assertNotIn("hostB", {port["name"] for port in node["ports"]})
            for table in ("decoders", "bindings", "ld_mappings"):
                self.assertTrue(all(row["host_pid"] != host_b["pid"]
                                    for row in node[table]), (node["id"], table))
            self.assertTrue(all(row["dpid"] != host_b["pid"]
                                and "hostB" not in (row["ingress"], row["egress"])
                                for row in node["routes"]))

    def test_invalid_host_counts_are_rejected(self):
        source = LAUNCHER.load_topology(TOPOLOGY)
        for hosts in (0, 3):
            with self.subTest(hosts=hosts), self.assertRaises(ValueError):
                LAUNCHER.active_topology(source, hosts)


class VerifyTests(unittest.TestCase):
    def test_completed_local_near_and_far_results_are_accepted(self):
        for hosts in (1, 2):
            for placement in ("local", "near", "far"):
                with self.subTest(hosts=hosts, placement=placement):
                    snapshot, results, args = completed_fixture(hosts, placement)
                    report = LAUNCHER.verify(snapshot, results, args)
                    self.assertTrue(report["verified"])
                    self.assertEqual(report["host_count"], hosts)
                    self.assertEqual(report["process_count"], hosts + 4)
                    self.assertEqual(report["multi_host_roi_overlap_verified"], hosts == 2)

    def test_unrestored_credit_channels_are_rejected(self):
        snapshot, original, args = completed_fixture()
        for field, value in (("rx_used", 1), ("reserved", 1),
                             ("tx_credits", snapshot["transport"]["queue_depth"] - 1)):
            with self.subTest(field=field):
                results = deepcopy(original)
                results["hostA"]["fabric"]["transport"]["links"][0]["channels"][0][field] = value
                with self.assertRaisesRegex(RuntimeError, "credit channel did not drain"):
                    LAUNCHER.verify(snapshot, results, args)

    def test_wrong_active_logical_device_is_rejected(self):
        snapshot, results, args = completed_fixture()
        device = results["mem1"]["fabric"]
        active, = (ld for ld in device["logical_devices"] if ld["reads"])
        unused, = (ld for ld in device["logical_devices"] if not ld["reads"])
        unused["reads"], unused["writes"] = active["reads"], active["writes"]
        active["reads"] = active["writes"] = 0
        with self.assertRaisesRegex(RuntimeError, "placement/LD evidence mismatch"):
            LAUNCHER.verify(snapshot, results, args)

    def test_nonoverlapping_or_touching_dual_host_rois_are_rejected(self):
        for host_b_start in (2_000_000, 2_000_001):
            with self.subTest(host_b_start=host_b_start):
                snapshot, results, args = completed_fixture(
                    2, intervals={"hostA": (1_000_000, 2_000_000),
                                  "hostB": (host_b_start, host_b_start + 1_000_000)})
                with self.assertRaisesRegex(RuntimeError, "ROIs did not overlap"):
                    LAUNCHER.verify(snapshot, results, args)

    def test_partial_dual_host_roi_overlap_is_reported_in_nanoseconds(self):
        snapshot, results, args = completed_fixture(
            2, intervals={"hostA": (1_000_000, 2_000_000),
                          "hostB": (1_500_000, 2_500_000)})
        report = LAUNCHER.verify(snapshot, results, args)
        self.assertEqual(report["roi_overlap_ns"], 500)
        self.assertTrue(report["multi_host_roi_overlap_verified"])


if __name__ == "__main__":
    unittest.main()
