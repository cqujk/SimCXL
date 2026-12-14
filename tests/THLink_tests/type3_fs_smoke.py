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

"""Boot a local Linux disk and run a bounded THLink Type-3 guest smoke test.

Based on configs/example/gem5_library/x86-THLink-type3-with-classic.py.
The board uses a read-only raw disk beneath its copy-on-write overlay.
"""
import argparse
import json
import re
from pathlib import Path

import m5
from gem5.components.boards.x86_board import X86Board
from gem5.components.cachehierarchies.classic.private_l1_private_l2_shared_l3_cache_hierarchy import (
    PrivateL1PrivateL2SharedL3CacheHierarchy,
)
from gem5.components.memory.single_channel import DIMM_DDR5_4400, SingleChannelDDR4_3200
from gem5.components.processors.simple_switchable_processor import SimpleSwitchableProcessor
from gem5.components.processors.cpu_types import CPUTypes
from gem5.isas import ISA
from gem5.resources.resource import DiskImageResource, KernelResource
from gem5.simulate.exit_event import ExitEvent
from gem5.simulate.simulator import Simulator
from gem5.utils.requires import requires

repo = Path(__file__).resolve().parents[2]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--kernel', type=Path, default=repo / 'vmlinux')
parser.add_argument('--disk-image', type=Path, default=repo / 'parsec.img')
parser.add_argument('--guest-script', type=Path, default=repo / 'tests/THLink_tests/type3_fs_THLink_smoke.sh')
parser.add_argument('--is-asic', choices=['True', 'False'], default='True')
parser.add_argument('--THLink-size', default='1GiB')
parser.add_argument('--boot-cpu', choices=['KVM', 'ATOMIC'], default='KVM')
parser.add_argument('--max-ticks', type=int, default=300000000000000)
args = parser.parse_args()
for path in [args.kernel, args.disk_image, args.guest_script]:
    if not path.is_file():
        raise FileNotFoundError(path)
requires(isa_required=ISA.X86)
processor = SimpleSwitchableProcessor(
    starting_core_type=CPUTypes.KVM if args.boot_cpu == 'KVM' else CPUTypes.ATOMIC,
    switch_core_type=CPUTypes.TIMING,
    isa=ISA.X86,
    num_cores=1,
)
if args.boot_cpu == 'KVM':
    for proc in processor.start:
        proc.core.usePerf = False
cache = PrivateL1PrivateL2SharedL3CacheHierarchy(
    l1d_size='48kB', l1d_assoc=6,
    l1i_size='32kB', l1i_assoc=8,
    l2_size='2MB', l2_assoc=16,
    l3_size='96MB', l3_assoc=48,
)
THLink_memory = (DIMM_DDR5_4400 if args.is_asic == 'True' else SingleChannelDDR4_3200)(size=args.THLink_size)
board = X86Board(
    clk_freq='2.4GHz', processor=processor,
    memory=DIMM_DDR5_4400(size='3GB'),
    cache_hierarchy=cache, THLink_memory=THLink_memory,
    is_asic=args.is_asic == 'True',
)
# This fork already returns /dev/sda1 as its disk device. Do not append
# root_partition='1', which would incorrectly generate /dev/sda11.
board.set_kernel_disk_workload(
    kernel=KernelResource(local_path=str(args.kernel.resolve())),
    disk_image=DiskImageResource(local_path=str(args.disk_image.resolve())),
    readfile_contents=args.guest_script.read_text(),
    kernel_args=board.get_default_kernel_args() + ['idle=nomwait'],
)
phase={'exits':0, 'switch_tick':None}
def on_exit():
    phase['exits'] += 1
    phase['switch_tick'] = int(m5.curTick())
    print('FS_SMOKE: switching boot CPU to TIMING', flush=True)
    processor.switch()
    m5.stats.reset()
    yield False
    phase['exits'] += 1
    print('FS_SMOKE: guest completed; stopping simulation', flush=True)
    yield True

simulator = Simulator(board=board, on_exit_event={ExitEvent.EXIT:on_exit()})
print(f'FS_SMOKE: boot={args.boot_cpu} THLink={args.THLink_size} ASIC={args.is_asic}', flush=True)
simulator.run(max_ticks=args.max_ticks)
m5.stats.dump()
def count(obj, name):
    return int(obj.resolveStat(name).value)
result={
    'boot_cpu':args.boot_cpu,
    'test_cpu':'TIMING',
    'is_asic':args.is_asic == 'True',
    'THLink_size':args.THLink_size,
    'cause':simulator.get_last_exit_event_cause(),
    'tick':int(m5.curTick()),
    **phase,
    'bridge_requests':count(board.bridge, 'reqSendSucceed'),
    'bridge_responses':count(board.bridge, 'rspSendSucceed'),
    'controller_requests':count(board.pc.south_bridge.THLink_device, 'reqSendSucceed'),
    'controller_responses':count(board.pc.south_bridge.THLink_device, 'rspSendSucceed'),
}
console = Path(m5.options.outdir)/'board.pc.com_1.device'
guest_log = console.read_text(errors='replace') if console.exists() else ''
result['guest_pass_marker'] = 'FS_THLink_TEST_PASS' in guest_log
indices = re.findall(r'^Final idx:\s*(\d+)\s*$', guest_log, re.MULTILINE)
result['final_index'] = int(indices[-1]) if indices else None
result['expected_final_index'] = (64 * 1000000) % (8 * 1024 * 1024 // 8)
result['guest_THLink_driver_loaded'] = 'The THLink_mem driver module has been initialized successfully!' in guest_log
result['guest_THLink_node_present'] = bool(re.search(r'^node 1 size:\s*[1-9]\d* MB', guest_log, re.MULTILINE))
(Path(m5.options.outdir)/'fs-result.json').write_text(json.dumps(result,indent=2)+'\n')
print('FS_SMOKE_RESULT '+json.dumps(result,sort_keys=True),flush=True)
if phase['exits'] != 2 or result['cause'] != 'm5_exit instruction encountered':
    raise RuntimeError('Guest did not complete the expected boot/test exit sequence')
if not result['guest_pass_marker']:
    raise RuntimeError(f'Guest did not report a successful THLink test; inspect {console}')
if not result['guest_THLink_driver_loaded'] or not result['guest_THLink_node_present']:
    raise RuntimeError('Guest did not discover the expected THLink driver and NUMA node')
if result['final_index'] != result['expected_final_index']:
    raise RuntimeError('Pointer-chase final index did not match the known reference')
if any(result[key] <= 0 for key in ('controller_requests', 'controller_responses', 'bridge_requests', 'bridge_responses')):
    raise RuntimeError('No timing traffic reached the simulated THLink device')
