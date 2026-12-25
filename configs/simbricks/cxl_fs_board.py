# Copyright (c) 2021 The Regents of the University of California
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are
# met: redistributions of source code must retain the above copyright
# notice, this list of conditions and the following disclaimer;
# redistributions in binary form must reproduce the above copyright
# notice, this list of conditions and the following disclaimer in the
# documentation and/or other materials provided with the distribution;
# neither the name of the copyright holders nor the names of its
# contributors may be used to endorse or promote products derived from
# this software without specific prior written permission.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS
# "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT
# LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR
# A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT
# OWNER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL,
# SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT
# LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE,
# DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY
# THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT
# (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
# OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.

"""Independent X86 board with a remote, rather than local, CXL NUMA node.

The normal local-memory setup and disk support come from this fork's
X86Board.  CXL I/O and firmware setup are copied below so constructing this
board never constructs CXLMemCtrl or a local CXL AbstractMemory.

The optional PBR adapter uses the same fixed remote aperture.  This frontend
does not enumerate a complete remote MLD hierarchy or program fabric tables;
the external fabric must already have the matching startup configuration.
"""

from gem5.components.boards.x86_board import X86Board
from gem5.components.boards.abstract_system_board import AbstractSystemBoard
from gem5.isas import ISA
from m5.objects import (
    AddrRange, Bridge, CXLBridge, CXLFabricFrontend, CXLHostAdapter,
    IOXBar, Pc, X86E820Entry, X86FsLinux, X86IntelMPBus,
    X86IntelMPBusHierarchy, X86IntelMPIOAPIC, X86IntelMPIOIntAssignment,
    X86IntelMPProcessor, X86SMBiosBiosInformation,
)
from m5.util.convert import toMemorySize


class RemoteCXLX86Board(X86Board):
    def __init__(self, fabric_options, **kwargs):
        self._fabric_options = fabric_options
        # Bypass X86Board.__init__, which unconditionally adopts cxl_memory
        # as a SimObject child.  AbstractSystemBoard still performs the
        # normal local-memory setup and dispatches to our board overrides.
        AbstractSystemBoard.__init__(self, **kwargs)
        if self.get_processor().get_isa() != ISA.X86:
            raise ValueError("RemoteCXLX86Board requires an X86 processor")

    def _setup_board(self):
        if self.get_cache_hierarchy().is_ruby():
            raise ValueError("remote CXL board supports classic caches only")
        options = self._fabric_options
        self.pc = Pc()
        self.pc.south_bridge.cxl_device = CXLFabricFrontend(
            pci_func=0, pci_dev=6, pci_bus=0,
        )
        self.pc.south_bridge.cxl_device.BAR0.size = options.cxl_size
        self.workload = X86FsLinux()
        if getattr(options, "coherent_direct", False):
            # Direct boot has no BIOS to program MTRRs. Linux otherwise
            # downgrades reserved PFN WB mappings to UC during PAT checks.
            self.workload.wb_mtrr_ranges = [
                AddrRange(0, size=self.get_memory().get_size()),
                AddrRange(options.cxl_base, size=options.cxl_size),
            ]
        self.iobus = IOXBar()
        self._setup_io_devices()
        self.m5ops_base = 0xFFFF0000

    def _setup_io_devices(self):
        options = self._fabric_options
        io_base = 0x8000000000000000
        config_base = 0xC000000000000000
        interrupt_base = 0xA000000000000000
        cxl_range = AddrRange(options.cxl_base, size=options.cxl_size)
        # Deliberately do not append a remote range to System.memories.
        # The selected fabric adapter is the only data responder for this
        # fixed HPA aperture. Keep the legacy path usable by older binaries.
        protocol = getattr(options, "fabric_protocol", "legacy")
        if protocol not in ("legacy", "pbr"):
            raise ValueError("fabric_protocol must be legacy or pbr")
        adapter_type = CXLHostAdapter
        adapter_options = dict(
            host_id=options.host_id,
            base_address=options.cxl_base,
            size=options.cxl_size,
            socket=str(options.socket),
            sync=options.sync,
            link_latency=options.link_latency,
            sync_interval=options.sync_interval,
            send_latency=options.send_latency,
            queue_depth=options.queue_depth,
            ring_entries=options.ring_entries,
            trace_path="" if options.no_trace else str(options.trace),
            stop_file=str(options.stop_file),
            wall_timeout_ms=options.wall_timeout_ms,
        )
        if protocol == "pbr":
            from m5.objects import CXLPbrHostAdapter

            adapter_type = CXLPbrHostAdapter
            adapter_options["flit_mode"] = getattr(options, "flit_mode", "legacy")
            adapter_options["flit_latency"] = getattr(options, "flit_latency", options.send_latency)
            adapter_options["pack_timeout"] = getattr(options, "pack_timeout", "0ps")
            adapter_options["pack_policy"] = getattr(options, "pack_policy", "fifo")
            adapter_options["rx_dispatch"] = getattr(options, "rx_dispatch", "slot-order")
            host_pid = getattr(options, "host_pid", None)
            adapter_options["host_pid"] = (
                0x10 + options.host_id if host_pid is None else host_pid
            )
            if getattr(options, "coherent_direct", False):
                adapter_options["permission_policy"] = getattr(options, "permission_policy", "eager-x")
                adapter_options["coherent_ranges"] = options.coherent_ranges
                adapter_options["defer_start"] = options.defer_start
        self.cxl_adapter = adapter_type(**adapter_options)
        coherent_direct = getattr(options, "coherent_direct", False)
        self.cxl_adapter.port = (
            self.get_cache_hierarchy().get_mem_side_port()
            if coherent_direct else self.iobus.mem_side_ports
        )
        self.bridge = CXLBridge(
            bridge_lat="50ns", proto_proc_lat="12ns",
            req_fifo_depth=128, resp_fifo_depth=128,
        )
        self.bridge.mem_side_port = self.iobus.cpu_side_ports
        self.bridge.cpu_side_port = self.get_cache_hierarchy().get_mem_side_port()
        # CXLBridge identifies the CXL aperture by its final range.  Leave
        # ordinary PCI/config/PIO access on the same I/O path, including the
        # free 64-bit BAR space above the remote System RAM aperture.
        self.bridge.ranges = [
            AddrRange(self.get_memory().get_size(), 0xFFFF0000),
            AddrRange(io_base, interrupt_base - 1),
            AddrRange(config_base, 0xFFFFFFFFFFFFFFFF),
            AddrRange(cxl_range.end, 1 << 48),
        ] + ([] if coherent_direct else [cxl_range])
        self.apicbridge = Bridge(delay="50ns")
        self.apicbridge.cpu_side_port = self.iobus.mem_side_ports
        self.apicbridge.mem_side_port = self.get_cache_hierarchy().get_cpu_side_port()
        self.apicbridge.ranges = [AddrRange(
            interrupt_base,
            interrupt_base + self.get_processor().get_num_cores() * (1 << 12) - 1,
        )]
        self.pc.attachIO(self.iobus)

        self.workload.smbios_table.structures = [X86SMBiosBiosInformation()]
        base_entries = []
        for cpu_id in range(self.get_processor().get_num_cores()):
            base_entries.append(X86IntelMPProcessor(
                local_apic_id=cpu_id, local_apic_version=0x14,
                enable=True, bootstrap=cpu_id == 0,
            ))
        io_apic = X86IntelMPIOAPIC(
            id=self.get_processor().get_num_cores(), version=0x11,
            enable=True, address=0xFEC00000,
        )
        self.pc.south_bridge.io_apic.apic_id = io_apic.id
        base_entries += [
            io_apic, X86IntelMPBus(bus_id=0, bus_type="PCI   "),
            X86IntelMPBus(bus_id=1, bus_type="ISA   "),
            X86IntelMPIOIntAssignment(
                interrupt_type="INT", polarity="ConformPolarity",
                trigger="ConformTrigger", source_bus_id=0,
                source_bus_irq=4 << 2, dest_io_apic_id=io_apic.id,
                dest_io_apic_intin=16,
            ),
        ]
        for irq, pin in [(0, 2), (1, 1)] + [(i, i) for i in range(3, 15)]:
            base_entries += [
                X86IntelMPIOIntAssignment(
                    interrupt_type="ExtInt", polarity="ConformPolarity",
                    trigger="ConformTrigger", source_bus_id=1,
                    source_bus_irq=irq, dest_io_apic_id=io_apic.id,
                    dest_io_apic_intin=0,
                ),
                X86IntelMPIOIntAssignment(
                    interrupt_type="INT", polarity="ConformPolarity",
                    trigger="ConformTrigger", source_bus_id=1,
                    source_bus_irq=irq, dest_io_apic_id=io_apic.id,
                    dest_io_apic_intin=pin,
                ),
            ]
        self.workload.intel_mp_table.base_entries = base_entries
        self.workload.intel_mp_table.ext_entries = [X86IntelMPBusHierarchy(
            bus_id=1, subtractive_decode=True, parent_bus=0,
        )]
        self.workload.e820_table.entries = [
            X86E820Entry(addr=0, size="639kB", range_type=1),
            X86E820Entry(addr=0x9FC00, size="385kB", range_type=2),
            X86E820Entry(
                addr=0x100000,
                size=f"{self.mem_ranges[0].size() - 0x100000:d}B",
                range_type=1,
            ),
            X86E820Entry(addr=0xFFFF0000, size="64kB", range_type=2),
            X86E820Entry(
                addr=options.cxl_base, size=f"{toMemorySize(options.cxl_size)}B",
                range_type=20,
            ),
        ]
