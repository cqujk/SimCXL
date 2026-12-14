"""Meaningful topology/compiler invariants; no gem5 binary is required."""

from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("cxl_pbr_config", REPO / "configs/simbricks/cxl_pbr_config.py")
config = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(config)
EXAMPLE = REPO / "configs/simbricks/topologies/pbr_pool.json"


class StaticPbrConfigTest(unittest.TestCase):
    def setUp(self):
        self.source = json.loads(EXAMPLE.read_text())

    def node(self, name):
        return next(node for node in self.source["nodes"] if node["id"] == name)

    def invalid(self, message=None):
        with self.assertRaisesRegex(ValueError, message or "."):
            config.normalize_topology(self.source)

    def test_default_has_six_processes_and_four_private_paths(self):
        compiled = config.compile_topology(self.source, "/tmp/pbr-test")
        self.assertEqual(len(compiled["nodes"]), 6)
        self.assertEqual(len(compiled["paths"]), 4)
        self.assertEqual(compiled["launch_order"], ["mem1", "mem2", "switch2", "switch1", "hostA", "hostB"])
        destinations = {(path["host"], path["device"]): path["ld_id"] for path in compiled["paths"]}
        self.assertEqual(destinations, {("hostA", "mem1"): 0, ("hostA", "mem2"): 0,
                                        ("hostB", "mem1"): 1, ("hostB", "mem2"): 1})

    def test_remote_request_and_response_are_independently_traced(self):
        compiled = config.compile_topology(self.source, "/tmp/pbr-test")
        remote = next(path for path in compiled["paths"] if path["host"] == "hostA" and path["device"] == "mem2")
        self.assertEqual(remote["request_switches"], ["switch1", "switch2"])
        self.assertEqual(remote["response_switches"], ["switch2", "switch1"])
        self.assertEqual(remote["request_channels"], ["switch1.isl->switch2.isl"])
        self.assertEqual(remote["response_channels"], ["switch2.isl->switch1.isl"])

    def test_compile_is_pure_and_emits_actual_parameter_rows(self):
        before = deepcopy(self.source)
        compiled = config.compile_topology(self.source, "/tmp/pbr-test", queue_depth=1)
        self.assertEqual(self.source, before)
        self.assertEqual(compiled["transport"]["queue_depth"], 1)
        sw2 = compiled["nodes"]["switch2"]["params"]
        self.assertEqual(sw2["bindings"], ["16,32", "17,32"])
        self.assertEqual(sw2["ld_mappings"], ["1,16,0", "1,17,1"])
        device = compiled["nodes"]["mem2"]["params"]
        self.assertEqual(device["capacity"], "536870912B")
        self.assertEqual(compiled["nodes"]["hostA"]["params"]["size"], "536870912B")
        self.assertEqual(compiled["nodes"]["mem2"]["backend"]["capacity_bytes"], 536870912)
        self.assertEqual(device["ld_decoders"], ["0,4563402752,268435456,0,0", "1,4563402752,268435456,0,268435456"])

    def test_crossbar_is_per_switch_and_opt_in(self):
        self.node("switch1")["crossbar"] = {"mode": "voq", "cycle_ps": 750, "depth": 1}
        normal = config.normalize_topology(self.source)
        self.assertEqual(config.normalize_topology(normal), normal)
        nodes = config.compile_topology(normal, "/tmp/pbr-test")["nodes"]
        self.assertNotIn("xbar_mode", nodes["switch2"]["params"])
        params = nodes["switch1"]["params"]
        self.assertEqual(params["xbar_execution"], "cycle")
        for engine in ("event", "sparse"):
            self.node("switch1")["crossbar"]["execution"] = engine
            switch = config.compile_topology(self.source, "/tmp/pbr-test")["nodes"]["switch1"]
            self.assertEqual(switch["params"]["xbar_execution"], engine)
        self.assertEqual((params["xbar_mode"], params["xbar_cycle"],
                          params["xbar_bytes"], params["xbar_depth"]),
                         ("voq", "750ps", 16, 1))
        for key, value in (("mode", "bogus"), ("execution", "unknown"), ("cycle_ps", 0), ("beat_bytes", 257),
                           ("depth", -1), ("depth", True), ("extra", 1)):
            with self.subTest(key=key, value=value):
                self.node("switch1")["crossbar"] = {"mode": "fifo", key: value}
                self.invalid("crossbar")

    def test_reading_normalized_snapshot_is_idempotent(self):
        normal = config.load_topology(EXAMPLE)
        self.assertEqual(config.normalize_topology(normal), normal)

    def test_explicit_units_distinguish_mb_from_mib(self):
        self.assertEqual(config.quantity("256MiB"), 256 * 1024 * 1024)
        self.assertEqual(config.quantity("256MB"), 256000000)
        self.assertEqual(config.quantity("0x100000000"), 1 << 32)
        for value in (True, -1, 1.5, "60MBjunk", 1 << 64):
            with self.subTest(value=value), self.assertRaises(ValueError):
                config.quantity(value)

    def test_rejects_literal_60mib_hdm_window(self):
        self.node("hostA")["windows"][0]["size"] = "60MiB"
        self.invalid("256MiB")

    def test_rejects_unaligned_hdm_base(self):
        self.node("switch1")["decoders"][0]["base"] += 64
        self.invalid("256MiB")

    def test_rejects_exclusive_end_at_uint64_limit(self):
        self.node("hostA")["windows"][0].update(base=0xFFFFFFFFF0000000, size=256 << 20)
        self.invalid("overflowing")

    def test_rejects_reserved_pid(self):
        self.node("hostA")["pid"] = 0xFFF
        self.invalid("FFFh")

    def test_rejects_duplicate_host_pid(self):
        self.node("hostB")["pid"] = self.node("hostA")["pid"]
        self.invalid("duplicate host PID")

    def test_rejects_duplicate_port_pid(self):
        self.node("switch2")["ports"][1]["pid"] = 0x30
        self.invalid("duplicate physical target PID")

    def test_rejects_overlap_within_host_decode_context(self):
        self.node("switch1")["decoders"].append(deepcopy(self.node("switch1")["decoders"][0]))
        self.invalid("overlapping")

    def test_rejects_shared_physical_backing(self):
        self.node("mem1")["ld_decoders"][1]["backing_base"] = 0
        self.invalid("sharing")

    def test_rejects_excess_capacity(self):
        self.node("mem1")["capacity"] = "256MiB"
        self.invalid("capacity")

    def test_rejects_inconsistent_ld_backing_base(self):
        duplicate = deepcopy(self.node("mem1")["ld_decoders"][0])
        duplicate.update(base=0x120000000, backing_base=256 * 1024 * 1024)
        self.node("mem1")["ld_decoders"].append(duplicate)
        self.invalid("inconsistent backing_base")

    def test_rejects_missing_forward_route(self):
        switch = self.node("switch1")
        switch["routes"] = [route for route in switch["routes"] if not (route["ingress"] == "hostA" and route["dpid"] == 0x20)]
        self.invalid("missing route")

    def test_rejects_missing_response_route(self):
        switch = self.node("switch2")
        switch["routes"] = [route for route in switch["routes"] if not (route["ingress"] == "mem2" and route["dpid"] == 0x10)]
        self.invalid("missing route")

    def test_rejects_wrong_response_destination(self):
        route = next(route for route in self.node("switch1")["routes"] if route["ingress"] == "mem1" and route["dpid"] == 0x10)
        route["egress"] = "hostB"
        self.invalid("output port PID")

    def test_rejects_unused_route_to_wrong_nonfabric_target(self):
        self.node("switch1")["routes"].append({"ingress": "hostA", "dpid": 0x40, "egress": "mem1"})
        self.invalid("output port PID")

    def test_rejects_missing_binding(self):
        self.node("switch2")["bindings"] = []
        self.invalid("missing vDSP/vUSP binding")

    def test_rejects_binding_to_nonfabric_target(self):
        self.node("switch2")["bindings"][0]["local_fabric_pid"] = 0x40
        self.invalid("local Fabric Port")

    def test_rejects_duplicate_drt_entry(self):
        self.node("switch1")["routes"].append(deepcopy(self.node("switch1")["routes"][0]))
        self.invalid("duplicate DRT")

    def test_rejects_hairpin(self):
        self.node("switch2")["routes"][0]["egress"] = "isl"
        self.invalid("hairpin")

    def test_rejects_ld_bound_to_two_hosts(self):
        self.node("switch1")["ld_mappings"][1]["ld_id"] = 0
        self.invalid("private host binding")

    def test_rejects_absent_ld(self):
        self.node("switch1")["ld_mappings"][0]["ld_id"] = 7
        self.invalid("absent LD")

    def test_rejects_incompatible_link(self):
        self.node("switch1")["ports"][2]["kind"] = "fabric"
        self.invalid("incompatible CXL link")

    def test_rejects_unconnected_port(self):
        self.node("switch1")["ports"].append({"name": "unused", "kind": "fabric", "pid": 0x70})
        self.invalid("unconnected")

    def test_rejects_listener_not_endpoint(self):
        self.source["links"][0]["listen"] = "switch2.isl"
        self.invalid("one listening endpoint")

    def test_rejects_multiply_connected_port(self):
        self.source["links"].append(deepcopy(self.source["links"][0]))
        self.invalid("multiply connected")

    def test_rejects_unsupported_features(self):
        for key, value in (("sharing", True), ("runtime_fm", True), ("bi", True), ("interleave_ways", 2), ("sharing", 0)):
            with self.subTest(feature=key, value=value):
                modified = deepcopy(self.source)
                modified["features"][key] = value
                with self.assertRaises(ValueError):
                    config.normalize_topology(modified)

    def test_rejects_unknown_field(self):
        self.node("switch1")["crossbar_width"] = 128
        self.invalid("unsupported fields")

    def test_rejects_insufficient_ring(self):
        self.source["transport"]["ring_entries"] = 16
        self.invalid("ring_entries")

    def test_rejects_sync_interval_exceeding_lookahead(self):
        self.source["transport"]["sync_interval_ps"] = 20000
        self.invalid("sync interval")

    def test_rejects_too_long_socket_path(self):
        with self.assertRaisesRegex(ValueError, "too long"):
            config.compile_topology(self.source, "/tmp/" + "a" * 120)

    def test_rejects_cross_path_deadlock_even_when_each_path_is_loop_free(self):
        # Four clockwise two-hop paths are individually loop-free, but their
        # channel dependencies form e01->e12->e23->e30->e01. Responses use the
        # reverse direction, and listeners have an independent acyclic order.
        q, base = 256 << 20, 1 << 32
        hosts, switches, devices, links = [], [], [], []
        for i in range(4):
            previous, source, target = (i - 1) % 4, (i - 2) % 4, (i + 2) % 4
            hosts.append({"id": f"h{i}", "kind": "host", "pid": 0x10+i,
                          "host_id": i, "windows": [{"base": base, "size": q}]})
            ports = [{"name": "host", "kind": "host", "pid": 0x10+i},
                     {"name": "mem", "kind": "mld", "pid": 0x30+i},
                     {"name": "cw", "kind": "fabric", "pid": 0x50+2*i},
                     {"name": "ccw", "kind": "fabric", "pid": 0x51+2*i}]
            switches.append({
                "id": f"s{i}", "kind": "switch", "ports": ports,
                "decoders": [{"host_pid": 0x10+i, "base": base, "size": q,
                              "target_pid": 0x51+2*target},
                             {"host_pid": 0x10+source, "base": base, "size": q,
                              "target_pid": 0x30+i}],
                "bindings": [{"host_pid": 0x10+source, "local_fabric_pid": 0x51+2*i}],
                "ld_mappings": [{"port": "mem", "host_pid": 0x10+source, "ld_id": 0}],
                "routes": [{"ingress": "host", "dpid": 0x51+2*target, "egress": "cw"},
                           {"ingress": "ccw", "dpid": 0x51+2*((i+1) % 4), "egress": "cw"},
                           {"ingress": "ccw", "dpid": 0x30+i, "egress": "mem"},
                           {"ingress": "mem", "dpid": 0x10+source, "egress": "ccw"},
                           {"ingress": "cw", "dpid": 0x10+previous, "egress": "ccw"},
                           {"ingress": "cw", "dpid": 0x10+i, "egress": "host"}],
            })
            devices.append({"id": f"m{i}", "kind": "device", "capacity": q,
                            "ld_decoders": [{"ld_id": 0, "base": base,
                                             "size": q, "backing_base": 0}]})
            links.extend([{"a": f"h{i}.link", "b": f"s{i}.host", "listen": f"s{i}.host"},
                          {"a": f"s{i}.mem", "b": f"m{i}.link", "listen": f"m{i}.link"}])
            a, b = f"s{i}.cw", f"s{(i+1) % 4}.ccw"
            links.append({"a": a, "b": b, "listen": min(a, b)})
        source = {"schema_version": 1, "nodes": hosts+switches+devices, "links": links}
        with self.assertRaisesRegex(ValueError, "channel-dependency cycle"):
            config.normalize_topology(source)

    def test_load_reports_unknown_schema(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad.json"
            path.write_text('{"schema_version": 99}')
            with self.assertRaisesRegex(ValueError, "schema_version"):
                config.load_topology(path)


if __name__ == "__main__":
    unittest.main()
