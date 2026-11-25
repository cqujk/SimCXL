"""One endpoint of the two-process SimBricks Ethernet test.

Run ethernet_runner.py with host Python to launch both endpoints.
"""

import argparse

import m5
from m5.objects import Root, SimBricksEthernet, SimBricksEthernetTest


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--role", type=int, choices=(0, 1), required=True)
parser.add_argument("--socket", required=True)
parser.add_argument("--shm", required=True)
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
root.link = SimBricksEthernet(
    listen=(args.role == 0),
    uxsocket_path=args.socket,
    shm_path=args.shm if args.role == 0 else "",
    sync=True,
    link_latency=latency,
    sync_tx_interval=latency,
)
root.probe = SimBricksEthernetTest(
    role=args.role,
    link_latency=latency,
    pause_wall_ms=args.pause_wall_ms,
)
root.link.int0 = root.probe.int0
m5.instantiate()

# Both endpoints keep producing synchronization messages until the same stop
# time. All packets arrive before 9L. Following the last send at 7L+3, a sync
# at 11L+3 advertises 12L+3, beyond our stop time. An endpoint that reaches 12L
# first can therefore exit without requiring its peer to consume termination.
stop_tick = 12 * args.latency_ps
event = m5.simulate(stop_tick)
if event.getCause() != "simulate() limit reached" or m5.curTick() != stop_tick:
    raise RuntimeError(
        f"Endpoint stopped early at {m5.curTick()}: {event.getCause()}"
    )
print("SIMBRICKS_ETHERNET_RESULT " + root.probe.result(), flush=True)
print("SIMBRICKS ETHERNET ENDPOINT PASS", flush=True)
