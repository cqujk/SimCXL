"""One SimTHLink Linux node connected through a SimBricks Ethernet adapter.

Use scripts/run_simbricks_fs.py to start and check a pair. KVM is an
unsynchronized functional test; synchronized runs require TIMING CPUs from
startup. Each node retains its own Type-3 THLink controller and memory.
"""

import argparse
import ipaddress
import json
import math
import re
import shlex
import time
from pathlib import Path

import m5
from gem5.components.boards.x86_board import X86Board
from gem5.components.cachehierarchies.classic.private_l1_private_l2_shared_l3_cache_hierarchy import (
    PrivateL1PrivateL2SharedL3CacheHierarchy,
)
from gem5.components.memory.single_channel import DIMM_DDR5_4400, SingleChannelDDR4_3200
from gem5.components.processors.cpu_types import CPUTypes
from gem5.components.processors.simple_processor import SimpleProcessor
from gem5.isas import ISA
from gem5.resources.resource import DiskImageResource, KernelResource
from gem5.simulate.simulator import Simulator
from gem5.utils.requires import requires
from m5.objects import AddrRange, IGbE_e1000, SimBricksEthernet, X86IntelMPIOIntAssignment


REPO = Path(__file__).resolve().parents[2]


def mac_address(value):
    if not re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", value):
        raise argparse.ArgumentTypeError("expected a six-byte Ethernet address")
    if int(value[:2], 16) & 1:
        raise argparse.ArgumentTypeError("the Ethernet address must be unicast")
    return value.lower()


def positive_int(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def write_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    temporary.replace(path)


class SimTHLinkEthernetBoard(X86Board):
    """Add a PCI Ethernet function without changing the existing THLink wiring."""

    def __init__(self, network_options, **kwargs):
        self._network_options = network_options
        super().__init__(**kwargs)

    def _setup_board(self):
        super()._setup_board()
        options = self._network_options
        if self.get_cache_hierarchy().is_ruby():
            raise ValueError("this example supports the classic hierarchy only")
        # The original board assumes 3 GiB local DRAM and starts its PCI
        # MMIO window there. Linux allocates 32-bit BARs immediately above
        # actual RAM, so a smaller node needs the bridge window moved too.
        # Include 64-bit PCI BAR space above THLink RAM. THLinkBridge relies on the
        # actual THLink range being the final element when adding protocol delay.
        THLink_range = self.pc.south_bridge.THLink_device.THLink_mem_range
        self.bridge.ranges = [
            AddrRange(self.get_memory().get_size(), 0xFFFF0000),
            AddrRange(0x8000000000000000, 0xA000000000000000 - 1),
            AddrRange(0xC000000000000000, 0xFFFFFFFFFFFFFFFF),
            AddrRange(THLink_range.end, 1 << 48),
            THLink_range,
        ]
        self.nic = IGbE_e1000(
            pci_bus=0,
            pci_dev=1,
            pci_func=0,
            host=self.pc.pci_host,
            hardware_address=options.mac,
            InterruptLine=17,
            InterruptPin=1,
        )
        self.nic.pio = self.iobus.mem_side_ports
        self.nic.dma = self.iobus.cpu_side_ports
        self.net_adapter = SimBricksEthernet(
            listen=options.role == "listen",
            uxsocket_path=str(options.socket),
            shm_path=str(options.shm),
            sync=options.sync,
            poll_interval=options.poll_interval,
            sync_tx_interval=options.sync_interval,
            link_latency=options.link_latency,
        )
        self.net_adapter.int0 = self.nic.interface

        # PCI INTA is encoded as (device << 2) | pin, with pin A == 0.
        # GenericPciHost delivers the interrupt to InterruptLine, so both the
        # device config space and the firmware entry use I/O APIC input 17.
        # gem5's Pc::postPciInt emits an interrupt pulse and clearPciInt does
        # not implement a level wire. Describe that modeled edge explicitly;
        # Linux's level-IRQ path otherwise reads the unimplemented APIC TMR.
        # Parent the new entry explicitly: existing vector entries already
        # have parents, so gem5 does not adopt an appended orphan for us.
        self.nic_mp_interrupt = X86IntelMPIOIntAssignment(
            interrupt_type="INT",
            polarity="ActiveHigh",
            trigger="EdgeTrigger",
            source_bus_id=0,
            source_bus_irq=1 << 2,
            dest_io_apic_id=self.get_processor().get_num_cores(),
            dest_io_apic_intin=17,
        )
        self.workload.intel_mp_table.base_entries.append(self.nic_mp_interrupt)


def guest_script(options):
    values = {
        "node": shlex.quote(options.node_id),
        "mac": shlex.quote(options.mac),
        "peer_mac": shlex.quote(options.peer_mac),
        "ip": shlex.quote(str(options.ip)),
        "peer": shlex.quote(str(options.peer_ip)),
        "attempts": options.ping_attempts,
        "count": options.ping_count,
    }
    script = """#!/bin/sh
export PATH=/sbin:/usr/sbin:/bin:/usr/bin:/usr/local/bin
NODE={node}
MAC={mac}
PEER_MAC={peer_mac}
LOCAL_IP={ip}
PEER_IP={peer}
REPORT=/tmp/simbricks-fs-report.log
: > "$REPORT"
exec > "$REPORT" 2>&1
finish() {{
    # m5 writefile closes the host file before it returns. This gives the
    # host a complete report even when the serial console is still queued.
    m5 writefile "$REPORT" guest-report.log > /dev/null 2>&1
    cat "$REPORT" > /dev/ttyS0
    m5 exit
    while :; do sleep 1; done
}}
fail() {{
    printf 'SIMBRICKS_FS_FAIL node=%s: %s\\n' "$NODE" "$*"
    finish
}}
command -v m5 >/dev/null 2>&1 || exit 1
command -v ip >/dev/null 2>&1 || fail 'ip command is unavailable'
command -v ping >/dev/null 2>&1 || fail 'ping command is unavailable'
IFACE=
for address_file in /sys/class/net/*/address; do
    [ -r "$address_file" ] || continue
    read -r found_mac < "$address_file"
    if [ "$found_mac" = "$MAC" ]; then
        IFACE=${{address_file%/address}}
        IFACE=${{IFACE##*/}}
        break
    fi
done
[ -n "$IFACE" ] || fail 'guest did not discover the expected e1000 MAC'
ip link set dev "$IFACE" up || fail 'could not enable the network interface'
ip addr replace "$LOCAL_IP" dev "$IFACE" || fail 'could not assign the IP address'
printf 'SIMBRICKS_FS_READY node=%s interface=%s mac=%s\\n' "$NODE" "$IFACE" "$MAC"
ip addr show dev "$IFACE"
numactl -H || fail 'NUMA enumeration failed'
""".format(**values)
    if options.THLink_smoke:
        script += """numactl -N 0 -m 1 /home/test_code/simple_test > /tmp/simbricks-THLink-smoke.log 2>&1
THLink_status=$?
cat /tmp/simbricks-THLink-smoke.log
[ "$THLink_status" -eq 0 ] || fail 'THLink pointer chase failed'
grep -Eq '^Final idx:[[:space:]]*36864[[:space:]]*$' /tmp/simbricks-THLink-smoke.log || fail 'THLink pointer chase returned an unexpected final index'
printf 'SIMBRICKS_FS_THLink_PASS node=%s\\n' "$NODE"
"""
    if options.ready_barrier:
        script += """# Stop after both the NIC setup and optional THLink test.
# The host releases both unsynchronized nodes together before pinging.
m5 writefile "$REPORT" guest-ready.log > /dev/null 2>&1
m5 exit
"""
    script += """attempt=0
passed=0
while [ "$attempt" -lt {attempts} ]; do
    attempt=$((attempt + 1))
    ping -n -I "$IFACE" -c {count} -i 0.2 -W 1 "$PEER_IP" > /tmp/simbricks-ping.log 2>&1
    ping_status=$?
    cat /tmp/simbricks-ping.log
    if [ "$ping_status" -eq 0 ] && grep -Eq '^{count} packets transmitted, {count} received,' /tmp/simbricks-ping.log; then
        passed=1
        break
    fi
    sleep 1
done
[ "$passed" -eq 1 ] || fail 'peer did not answer the requested ICMP echoes'
neighbor=$(ip neigh show to "$PEER_IP" dev "$IFACE")
printf '%s\\n' "$neighbor"
printf '%s\\n' "$neighbor" | grep -qi "lladdr $PEER_MAC" || fail 'ARP neighbor MAC does not match the peer'
printf 'SIMBRICKS_FS_ARP_PASS node=%s peer=%s mac=%s\\n' "$NODE" "$PEER_IP" "$PEER_MAC"
printf 'SIMBRICKS_FS_PING_PASS node=%s peer=%s\\n' "$NODE" "$PEER_IP"
# The host runner releases both processes after observing both results. Keep
# Linux and the NIC alive while the other guest finishes its own ping test.
finish
""".format(**values)
    return script


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--node-id", choices=("0", "1"), required=True)
parser.add_argument("--role", choices=("listen", "connect"), required=True)
parser.add_argument("--socket", type=Path, required=True)
parser.add_argument("--shm", type=Path, required=True)
parser.add_argument("--mac", type=mac_address, required=True)
parser.add_argument("--peer-mac", type=mac_address, required=True)
parser.add_argument("--ip", type=ipaddress.IPv4Interface, required=True)
parser.add_argument("--peer-ip", type=ipaddress.IPv4Address, required=True)
parser.add_argument("--kernel", type=Path, default=REPO / "vmlinux")
parser.add_argument("--disk-image", type=Path, default=REPO / "parsec.img")
parser.add_argument("--cpu", choices=("KVM", "TIMING"), default="KVM")
parser.add_argument("--sync", action="store_true")
parser.add_argument("--dram-size", default="512MiB")
parser.add_argument("--THLink-size", default="128MiB")
parser.add_argument("--is-asic", choices=("True", "False"), default="True")
parser.add_argument("--link-latency", default="500ns")
parser.add_argument("--sync-interval", default="500ns")
parser.add_argument("--poll-interval", default="10us")
parser.add_argument("--ping-attempts", type=positive_int, default=30)
parser.add_argument("--ping-count", type=positive_int, default=3)
parser.add_argument("--max-ticks", type=positive_int, default=300000000000000)
parser.add_argument("--THLink-smoke", action="store_true")
parser.add_argument(
    "--boot-exits", type=int, default=1,
    help="maximum initial m5 exits before the guest reports success or failure",
)
parser.add_argument("--completion-barrier", type=Path)
parser.add_argument("--ready-barrier", type=Path)
parser.add_argument("--barrier-timeout", type=float, default=600)
parser.add_argument("--kernel-arg", action="append", default=[])
options = parser.parse_args()
if options.sync and options.cpu != "TIMING":
    parser.error("synchronized simulation requires --cpu TIMING; KVM is functional only")
if options.sync and options.ready_barrier:
    parser.error("--ready-barrier pauses a peer and requires unsynchronized simulation")
if not math.isfinite(options.barrier_timeout) or options.barrier_timeout <= 0:
    parser.error("--barrier-timeout must be positive")
if options.boot_exits < 0:
    parser.error("--boot-exits must be nonnegative")
if options.peer_ip not in options.ip.network or options.peer_ip == options.ip.ip:
    parser.error("--peer-ip must be a different host in --ip's subnet")
if options.mac == options.peer_mac:
    parser.error("the two nodes must use different MAC addresses")
for resource in (options.kernel, options.disk_image):
    if not resource.is_file():
        parser.error(f"resource does not exist: {resource}")
requires(isa_required=ISA.X86, kvm_required=options.cpu == "KVM")

processor = SimpleProcessor(
    cpu_type=CPUTypes.KVM if options.cpu == "KVM" else CPUTypes.TIMING,
    num_cores=1,
    isa=ISA.X86,
)
if options.cpu == "KVM":
    for core in processor.get_cores():
        core.core.usePerf = False
cache = PrivateL1PrivateL2SharedL3CacheHierarchy(
    l1d_size="32KiB", l1d_assoc=8,
    l1i_size="32KiB", l1i_assoc=8,
    l2_size="256KiB", l2_assoc=8,
    l3_size="2MiB", l3_assoc=8,
)
board = SimTHLinkEthernetBoard(
    options,
    clk_freq="2.4GHz",
    processor=processor,
    memory=DIMM_DDR5_4400(size=options.dram_size),
    THLink_memory=(
        DIMM_DDR5_4400 if options.is_asic == "True" else SingleChannelDDR4_3200
    )(size=options.THLink_size),
    cache_hierarchy=cache,
    is_asic=options.is_asic == "True",
)
board.set_kernel_disk_workload(
    kernel=KernelResource(local_path=str(options.kernel.resolve())),
    disk_image=DiskImageResource(local_path=str(options.disk_image.resolve())),
    readfile_contents=guest_script(options),
    kernel_args=board.get_default_kernel_args() + ["idle=nomwait"] + options.kernel_arg,
)
# The X86Board already supplies a read-only RawDiskImage under CowDiskImage.
# Give the overlay a distinct path so guest writes are retained per node.
outdir = Path(m5.options.outdir)
outdir.mkdir(parents=True, exist_ok=True)
board.pc.south_bridge.ide.disks[0].image.image_file = str((outdir / "disk.cow").resolve())
boot_exits = 0
simulator = Simulator(board=board)
console = outdir / "board.pc.com_1.device"
guest_report = outdir / "guest-report.log"
guest_ready = outdir / "guest-ready.log"
ready_barrier_completed = False
print(
    f"SIMBRICKS_FS: node={options.node_id} cpu={options.cpu} "
    f"sync={options.sync}; KVM results are functional, not timing measurements",
    flush=True,
)
while True:
    remaining = options.max_ticks - int(m5.curTick())
    if remaining <= 0:
        raise RuntimeError("the absolute simulation tick budget was exhausted")
    # Simulator.run's max_ticks is relative to each internal simulation run.
    # Return on every exit and pass the remaining total budget explicitly.
    simulator.run(max_ticks=remaining)
    if simulator.get_last_exit_event_cause() != "m5_exit instruction encountered":
        break
    current_log = guest_report.read_text(errors="replace") if guest_report.exists() else ""
    if (
        f"SIMBRICKS_FS_PING_PASS node={options.node_id} " in current_log
        or "SIMBRICKS_FS_FAIL" in current_log
    ):
        break
    if options.ready_barrier and not ready_barrier_completed and guest_ready.exists():
        ready_log = guest_ready.read_text(errors="replace")
        if f"SIMBRICKS_FS_READY node={options.node_id} " not in ready_log:
            raise RuntimeError("the guest did not report its configured NIC")
        write_json(outdir / "ready-status.json", {
            "node_id": options.node_id,
            "tick": int(m5.curTick()),
            "guest_ready": True,
        })
        deadline = time.monotonic() + options.barrier_timeout
        while not options.ready_barrier.exists():
            if time.monotonic() >= deadline:
                raise TimeoutError("peer did not configure its NIC before the ready timeout")
            time.sleep(0.05)
        ready_barrier_completed = True
        print(f"SIMBRICKS_FS: node={options.node_id} both NICs ready; resuming", flush=True)
        continue
    if boot_exits < options.boot_exits:
        boot_exits += 1
        print(f"SIMBRICKS_FS: continuing after boot exit {boot_exits}", flush=True)
        continue
    break
m5.stats.dump()
console_log = console.read_text(errors="replace") if console.exists() else ""
guest_log = guest_report.read_text(errors="replace") if guest_report.exists() else ""
cause = simulator.get_last_exit_event_cause()
indices = re.findall(r"^Final idx:\s*(\d+)\s*$", guest_log, re.MULTILINE)
THLink = board.pc.south_bridge.THLink_device


def counter(obj, name):
    return int(obj.resolveStat(name).value)


result = {
    "node_id": options.node_id,
    "cpu": options.cpu,
    "synchronized": options.sync,
    "cause": cause,
    "tick": int(m5.curTick()),
    "boot_exits": boot_exits,
    "ready_barrier_completed": ready_barrier_completed,
    "guest_ready": f"SIMBRICKS_FS_READY node={options.node_id} " in guest_log,
    "guest_arp_pass": f"SIMBRICKS_FS_ARP_PASS node={options.node_id} " in guest_log,
    "guest_ping_pass": f"SIMBRICKS_FS_PING_PASS node={options.node_id} " in guest_log,
    "guest_fail": "SIMBRICKS_FS_FAIL" in guest_log,
    "THLink_node_present": bool(re.search(r"^node 1 size:\s*[1-9]\d* MB", guest_log, re.MULTILINE)),
    "THLink_driver_loaded": "The THLink_mem driver module has been initialized successfully!" in console_log,
    "THLink_smoke_requested": options.THLink_smoke,
    "THLink_smoke_pass": f"SIMBRICKS_FS_THLink_PASS node={options.node_id}" in guest_log,
    "THLink_final_index": int(indices[-1]) if indices else None,
    "THLink_expected_final_index": 36864,
    "bridge_requests": counter(board.bridge, "reqSendSucceed"),
    "bridge_responses": counter(board.bridge, "rspSendSucceed"),
    "controller_requests": counter(THLink, "reqSendSucceed"),
    "controller_responses": counter(THLink, "rspSendSucceed"),
    "nic_tx_packets": counter(board.nic, "EtherDevice.txPackets"),
    "nic_rx_packets": counter(board.nic, "EtherDevice.rxPackets"),
    "nic_tx_bytes": counter(board.nic, "EtherDevice.txBytes"),
    "nic_rx_bytes": counter(board.nic, "EtherDevice.rxBytes"),
    "nic_posted_interrupts": counter(board.nic, "EtherDevice.postedInterrupts"),
    "cow_image": str((outdir / "disk.cow").resolve()),
    "guest_report": str(guest_report.resolve()),
}
result["THLink_timing_traffic"] = all(
    result[name] > 0 for name in (
        "bridge_requests", "bridge_responses",
        "controller_requests", "controller_responses",
    )
)
result["THLink_functional_only"] = options.cpu == "KVM"
result["passed"] = (
    cause == "m5_exit instruction encountered"
    and result["guest_ready"]
    and result["guest_arp_pass"]
    and result["guest_ping_pass"]
    and result["THLink_node_present"]
    and result["THLink_driver_loaded"]
    and not result["guest_fail"]
    and (not options.ready_barrier or ready_barrier_completed)
    and (
        not options.THLink_smoke
        or (
            result["THLink_smoke_pass"]
            and result["THLink_final_index"] == result["THLink_expected_final_index"]
            and (options.cpu == "KVM" or result["THLink_timing_traffic"])
        )
    )
)
write_json(outdir / "fs-result.json", result)
if not result["passed"]:
    raise RuntimeError(f"node {options.node_id} failed; inspect {console}")

if options.completion_barrier:
    # Continue servicing the NIC after this node's guest succeeds. Otherwise
    # the faster node could disconnect before its peer sends its own pings.
    # In synchronized mode both processes leave at the runner's common tick.
    deadline = time.monotonic() + options.barrier_timeout
    stop_tick = None
    result["barrier_completed"] = False
    while True:
        write_json(outdir / "barrier-status.json", {"tick": int(m5.curTick())})
        if options.completion_barrier.exists():
            release = json.loads(options.completion_barrier.read_text())
            if not options.sync:
                break
            stop_tick = int(release["stop_tick"])
            if m5.curTick() >= stop_tick:
                break
        if time.monotonic() >= deadline:
            raise TimeoutError("peer did not complete before the host barrier timeout")
        # A finished KVM guest must still run at a useful rate: advancing only
        # 100 us then sleeping on the host makes its peer's ping timers expire.
        quantum = 100000000 if options.sync else 10000000000
        if stop_tick is not None:
            quantum = min(quantum, stop_tick - int(m5.curTick()))
        event = m5.simulate(quantum)
        if event.getCause() == "SimBricks peer terminated":
            # The faster process can finish immediately after release. Its
            # termination message may reach this process before the next
            # Python iteration, even when both target the same stop tick.
            # Release is written only after both guest tests have passed.
            if not options.completion_barrier.exists():
                raise RuntimeError("peer terminated before both guests completed")
            result["peer_terminated_after_release"] = True
            break
        if event.getCause() != "simulate() limit reached":
            raise RuntimeError(f"unexpected event while keeping the NIC alive: {event.getCause()}")
    result["barrier_completed"] = True
    result["final_tick"] = int(m5.curTick())
    write_json(outdir / "fs-result.json", result)

print("SIMBRICKS_FS_RESULT " + json.dumps(result, sort_keys=True), flush=True)
