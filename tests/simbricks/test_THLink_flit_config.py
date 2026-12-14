"""Reject configurations that would silently mislabel the simulated link model."""
import importlib.util
import json
from pathlib import Path
import unittest

REPO = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "flit_config", REPO / "configs/simbricks/THLink_pbr_config.py")
config = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(config)


class FlitConfigTest(unittest.TestCase):
    def setUp(self):
        self.source = json.loads((REPO / "configs/simbricks/topologies/pbr_shared.json").read_text())

    def test_packed_zero_deadline_and_host_dispatch_survive_compilation(self):
        self.source["transport"].update(slot_mode="packed", pack_timeout_ps=0,
            pack_policy="slot-aware", rx_dispatch="responses-first", send_latency_ps=8000)
        before = json.dumps(self.source, sort_keys=True)
        snapshot = config.compile_topology(self.source, "/tmp/flit-config-test")
        for key in ("slot_mode", "pack_timeout_ps", "pack_policy", "rx_dispatch", "send_latency_ps"):
            self.assertEqual(snapshot["transport"][key], self.source["transport"][key])
        self.assertEqual(json.dumps(self.source, sort_keys=True), before)

    def test_defaults_keep_old_experiments_in_legacy(self):
        t = config.normalize_topology(self.source)["transport"]
        self.assertEqual(t["slot_mode"], "legacy")
        self.assertEqual(t["pack_timeout_ps"], 0)
        self.assertEqual(t["rx_dispatch"], "slot-order")

    def test_unknown_modes_and_policies_are_rejected(self):
        for key, value in (("slot_mode", "exact"), ("pack_policy", "fastest"),
                           ("rx_dispatch", "unordered")):
            with self.subTest(key=key):
                source = json.loads(json.dumps(self.source))
                source["transport"][key] = value
                with self.assertRaises(ValueError):
                    config.normalize_topology(source)

    def test_invalid_virtual_time_values_are_rejected(self):
        for key, value in (("pack_timeout_ps", -1), ("pack_timeout_ps", True),
                           ("send_latency_ps", 0)):
            with self.subTest(key=key, value=value):
                source = json.loads(json.dumps(self.source))
                source["transport"][key] = value
                with self.assertRaises(ValueError):
                    config.normalize_topology(source)


if __name__ == "__main__":
    unittest.main()
