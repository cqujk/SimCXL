"""Shared mappings retain interface identity and require explicit safe aliases."""

from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import unittest

REPO = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "cxl_shared_config", REPO / "configs/simbricks/cxl_pbr_config.py")
config = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(config)


class StaticSharedConfigTest(unittest.TestCase):
    def setUp(self):
        self.source = json.loads((REPO / "configs/simbricks/topologies/pbr_shared.json").read_text())

    def node(self, name):
        return next(n for n in self.source["nodes"] if n["id"] == name)

    def invalid(self, pattern):
        with self.assertRaisesRegex(ValueError, pattern):
            config.normalize_topology(self.source)

    def test_explicit_alias_compiles_without_virtual_switch_objects(self):
        snapshot = config.compile_topology(self.source, "/tmp/shared-config-test")
        self.assertEqual(len(snapshot["nodes"]), 6)
        self.assertTrue(snapshot["features"]["bi"])
        sw = snapshot["nodes"]["switch2"]["params"]
        self.assertEqual(sw["bindings"], [])
        self.assertEqual(sw["decoders"], [])
        mem = snapshot["nodes"]["mem2"]["params"]
        self.assertTrue(mem["shared_backing"])
        self.assertEqual(mem["coherent_ranges"], ["0,4563402752,268435456", "1,4563402752,268435456"])
        self.assertEqual(snapshot["nodes"]["hostA"]["params"]["coherent_ranges"], ["4563402752,268435456"])
        self.assertNotIn("coherent_ranges", snapshot["nodes"]["mem1"]["params"])

    def test_group_membership_is_a_partition_of_coherent_interfaces(self):
        mem = self.node("mem2")
        for groups in ([], [[]], [[0]], [[0], [0, 1]], [[0, 1, 2]], [[False, 1]]):
            with self.subTest(groups=groups):
                mem["coherence_groups"] = groups
                self.invalid("group|coherent LD")
        mem.update(coherence_groups=[[0, 1]], root_lookup_ps=50000)
        params = config.compile_topology(self.source, "/tmp/shared-config-test")["nodes"]["mem2"]["params"]
        self.assertEqual(params["coherence_groups"], [3])
        self.assertEqual(params["root_lookup_latency"], "50000ps")

    def test_aliases_keep_separate_ld_interfaces(self):
        snapshot = config.compile_topology(self.source, "/tmp/shared-config-test")
        paths = [p for p in snapshot["paths"] if p["device"] == "mem2"]
        self.assertEqual({(p["host"], p["ld_id"]) for p in paths}, {("hostA", 0), ("hostB", 1)})
        self.assertEqual({p["device_pid"] for p in paths}, {64})
        for p in paths:
            self.assertEqual(p["request_switches"], ["switch1", "switch2"])
            self.assertEqual(p["response_switches"], ["switch2", "switch1"])

    def test_hosts_can_use_different_hpa_for_the_same_backing(self):
        shifted = self.node("hostB")["windows"][1]["base"] + (256 << 20)
        self.node("hostB")["windows"][1]["base"] = shifted
        for decoder in self.node("switch1")["decoders"]:
            if decoder["host_pid"] == 17 and decoder["target_pid"] == 64:
                decoder["base"] = shifted
        self.node("mem2")["ld_decoders"][1]["base"] = shifted
        snapshot = config.compile_topology(self.source, "/tmp/shared-config-test")
        paths = {p["host"]: p for p in snapshot["paths"] if p["device"] == "mem2"}
        self.assertNotEqual(paths["hostA"]["base"], paths["hostB"]["base"])
        self.assertEqual(paths["hostA"]["device_pid"], paths["hostB"]["device_pid"])
        decoders = snapshot["nodes"]["mem2"]["ld_decoders"]
        self.assertEqual(decoders[0]["backing_base"], decoders[1]["backing_base"])

    def test_backend_base_must_preserve_physical_cacheline_alignment(self):
        for base in (1, 63, 65):
            with self.subTest(backend_base=base):
                modified = deepcopy(self.source)
                next(n for n in modified["nodes"] if n["id"] == "mem2")["backend_base"] = base
                with self.assertRaisesRegex(ValueError, "64B cacheline aligned"):
                    config.normalize_topology(modified)

    def test_aligned_nonzero_backend_base_remains_supported(self):
        self.node("mem2")["backend_base"] = 64
        snapshot = config.compile_topology(self.source, "/tmp/shared-config-test")
        self.assertEqual(snapshot["nodes"]["mem2"]["params"]["backend_base"], 64)

    def test_normalization_and_compilation_are_idempotent(self):
        before = deepcopy(self.source)
        normal = config.normalize_topology(self.source)
        self.assertEqual(config.normalize_topology(normal), normal)
        config.compile_topology(self.source, "/tmp/shared-config-test")
        self.assertEqual(before, self.source)

    def test_unmarked_backing_overlap_is_rejected(self):
        del self.node("mem2")["ld_decoders"][1]["share_group"]
        self.invalid("same share_group")

    def test_different_share_groups_do_not_authorize_alias(self):
        self.node("mem2")["ld_decoders"][1]["share_group"] = "other"
        self.invalid("same share_group")

    def test_noncoherent_alias_is_rejected(self):
        decoder = self.node("mem2")["ld_decoders"][1]
        del decoder["coherent"]
        self.invalid("requires a coherent")

    def test_partial_alias_is_rejected(self):
        memory = self.node("mem2")
        memory["capacity"] = 1 << 30
        for decoder in memory["ld_decoders"]:
            decoder["size"] = 512 << 20
        memory["ld_decoders"][1]["backing_base"] = 256 << 20
        self.invalid("exact coherent aliases")

    def test_host_device_region_modes_must_agree(self):
        del self.node("hostA")["windows"][1]["coherent"]
        self.invalid("attributes differ")

    def test_coherent_windows_require_bi(self):
        self.source["features"].update(sharing=False, bi=False)
        self.invalid("coherent windows require")

    def test_bi_and_sharing_enable_together(self):
        self.source["features"]["bi"] = False
        self.invalid("enabled together")

    def test_ld_cannot_hide_two_requester_interfaces(self):
        self.node("switch2")["ld_mappings"][1]["ld_id"] = 0
        self.invalid("one private host binding")

    def test_shared_routes_use_final_device_pid(self):
        self.node("switch1")["decoders"][1]["target_pid"] = 32
        self.invalid("final device DSP PID")

    def test_missing_bi_return_route_is_rejected(self):
        # BIRsp follows the direct request PID path, while BISnp follows the
        # response-to-host path. Both directions must be configured up front.
        routes = self.node("switch2")["routes"]
        routes[:] = [r for r in routes if not (r["ingress"] == "mem2" and r["dpid"] == 17)]
        self.invalid("missing route")


if __name__ == "__main__":
    unittest.main()
