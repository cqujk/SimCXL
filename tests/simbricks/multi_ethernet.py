"""One node of a three-process SimBricks Ethernet triangle.

Use multi_ethernet_runner.py to start all nodes in dependency order. Each
node owns two real adapters, so initialization must make progress on multiple
connections rather than blocking on one socket at a time.
"""

import argparse
import json
from pathlib import Path

import m5
from m5.objects import Root, SimBricksEthernet, SimBricksEthernetTest


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--node", type=int, choices=(0, 1, 2), required=True)
parser.add_argument("--channel-dir", type=Path, required=True)
parser.add_argument("--latency-ps", type=int, required=True)
parser.add_argument("--pause-wall-ms", type=int, default=0)
args = parser.parse_args()
if not 16 <= args.latency_ps <= ((1 << 64) - 1) // 12:
    parser.error("latency must be at least 16 ps and 12 * latency must fit in Tick")
if not 0 <= args.pause_wall_ms < (1 << 32):
    parser.error("pause must fit in an unsigned 32-bit millisecond count")

m5.ticks.setGlobalFrequency("1ps")
latency = f"{args.latency_ps}ps"
root = Root(full_system=False)
probes = {}
# A lower numbered node listens; its probe is role 0. Construct listeners
# before connectors, notably node 1's listener on edge12 before its edge01
# connection. All adapters exist before m5.instantiate() begins handshaking.
edges = [(edge, nodes) for edge, nodes in
         (("01", (0, 1)), ("02", (0, 2)), ("12", (1, 2)))
         if args.node in nodes]
edges.sort(key=lambda item: (item[1][0] != args.node, item[0]))
for edge, nodes in edges:
    role = nodes.index(args.node)
    link = SimBricksEthernet(
        listen=(role == 0),
        uxsocket_path=str(args.channel_dir / f"edge{edge}.sock"),
        shm_path=str(args.channel_dir / f"edge{edge}.shm") if role == 0 else "",
        sync=True,
        link_latency=latency,
        sync_tx_interval=latency,
    )
    # Pause the process only once, even though it has two test probes.
    probe = SimBricksEthernetTest(
        role=role,
        link_latency=latency,
        pause_wall_ms=args.pause_wall_ms if not probes else 0,
    )
    setattr(root, f"link_{edge}", link)
    setattr(root, f"probe_{edge}", probe)
    link.int0 = probe.int0
    probes[edge] = probe

m5.instantiate()
stop_tick = 12 * args.latency_ps
event = m5.simulate(stop_tick)
if event.getCause() != "simulate() limit reached" or m5.curTick() != stop_tick:
    raise RuntimeError(
        f"Node {args.node} stopped early at {m5.curTick()}: {event.getCause()}"
    )
result = {
    "node": args.node,
    "edges": {edge: json.loads(probe.result()) for edge, probe in probes.items()},
}
print("SIMBRICKS_MULTI_ETHERNET_RESULT " + json.dumps(result, sort_keys=True), flush=True)
print("SIMBRICKS MULTI ETHERNET NODE PASS", flush=True)
