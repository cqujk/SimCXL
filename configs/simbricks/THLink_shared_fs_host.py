"""Linux guest with a directly coherent Classic THLink port.

KVM only fast-forwards the OS while the type-20 THLink window is reserved and
untouched. At an explicit guest marker the CPU switches to TimingSimpleCPU,
the adapter activates a fresh relative fabric epoch, and all test traffic is
conservatively synchronized. KVM produces no shared-memory test results.
"""
import argparse
import base64
import json
from pathlib import Path
import re
from types import SimpleNamespace

import m5
from m5.objects import Root
from gem5.components.cachehierarchies.classic.private_l1_private_l2_shared_l3_cache_hierarchy import PrivateL1PrivateL2SharedL3CacheHierarchy
from gem5.components.memory.single_channel import DIMM_DDR5_4400
from gem5.components.processors.cpu_types import CPUTypes
from gem5.components.processors.simple_processor import SimpleProcessor
from gem5.components.processors.simple_switchable_processor import SimpleSwitchableProcessor
from gem5.isas import ISA
from gem5.resources.resource import DiskImageResource, KernelResource
from gem5.simulate.simulator import Simulator
from THLink_fs_board import RemoteTHLinkX86Board


class SerialSwitchableProcessor(SimpleSwitchableProcessor):
    def incorporate_processor(self, board):
        super().incorporate_processor(board)
        # The base method assigns a separate KVM event queue during late
        # board wiring. Override *after* that assignment, not in __init__.
        for core in self._all_cores():
            for child in core.core.descendants(): child.eventq_index=0
            core.core.eventq_index=0


class SerialSimulator(Simulator):
    def _instantiate(self):
        if self._instantiated:
            return
        self._board._pre_instantiate()
        # Simulator's standard KVM setup assigns a 1ms sim_quantum even
        # with one event queue. exitSimLoop adds that quantum to every exit,
        # allowing KVM to run past the ROI marker. No quantum is required
        # for this explicitly single-queue configuration.
        self._root=Root(full_system=True,board=self._board,sim_quantum=0)
        m5.instantiate()
        self._instantiated=True


def write_json(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True)+'\n')
    temporary.replace(path)


def script(args, host_id, windows):
    encoded = base64.b64encode(args.guest_binary.read_bytes()).decode('ascii')
    pool = next(w for w in windows if not w.get('coherent',False))['base']
    shared = next(w for w in windows if w.get('coherent',False))['base']
    return '''#!/bin/sh
export PATH=/sbin:/usr/sbin:/bin:/usr/bin:/usr/local/bin
for tools in /opt/*sim/bin; do
    if test -d "$tools"; then PATH="$PATH:$tools"; fi
done
export PATH
REPORT=/tmp/THLink-shared-report.log
: > "$REPORT"
exec > "$REPORT" 2>&1
finish() {
    m5 writefile "$REPORT" guest-report.log >/dev/null 2>&1
    cat "$REPORT" > /dev/ttyS0
    m5 exit
    while :; do :; done
}
fail() { echo "THLinkSIM_SHARED_FS_FAIL host=@HOST@ $*"; finish; }
uname -a
cat /proc/cmdline
echo 'THLinkSIM_MTRR_BEGIN'
cat /proc/mtrr || fail read-mtrr
echo 'THLinkSIM_MTRR_END'
# The injected binary discovers and verifies the external kernel's control
# device ABI. No object registration or mapping occurs in this shell script.
base64 -d > /tmp/THLink-shared-guest <<'THLinkSIM_GUEST_ELF'
@ELF@
THLinkSIM_GUEST_ELF
chmod 700 /tmp/THLink-shared-guest || fail install
# No registration, allocation, or remote data access before this marker.
echo 'THLinkSIM_SHARED_FS_ROI host=@HOST@'
m5 writefile "$REPORT" guest-ready.log >/dev/null 2>&1
# The injected program executes the immediate MMIO m5 exit itself before
# touching any THLink object; the disk's m5 exit utility may have a legacy ABI.
/tmp/THLink-shared-guest @HOST@ @ROUNDS@ @POOL@ @SHARED@ || fail guest-test
echo 'THLinkSIM_SHARED_FS_PASS host=@HOST@'
finish
'''.replace('@ELF@','\n'.join(encoded[i:i+76] for i in range(0,len(encoded),76))).replace('@HOST@',str(host_id)).replace('@ROUNDS@',str(args.rounds)).replace('@POOL@',hex(pool)).replace('@SHARED@',hex(shared))


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--snapshot',type=Path,required=True)
parser.add_argument('--node',required=True)
parser.add_argument('--kernel',type=Path,required=True)
parser.add_argument('--disk-image',type=Path,required=True)
parser.add_argument('--guest-binary',type=Path,required=True)
parser.add_argument('--stop-file',type=Path,required=True)
parser.add_argument('--boot-cpu',choices=('kvm','timing'),default='kvm')
parser.add_argument('--rounds',type=int,default=8)
parser.add_argument('--max-boot-ticks',type=int,default=300000000000000)
parser.add_argument('--max-roi-ticks',type=int,default=1000000000000)
parser.add_argument('--status-interval-ticks',type=int,default=100000000)
parser.add_argument('--external-module-prefix',required=True,
    help='module prefix in the external guest kernel')
parser.add_argument('--no-trace',action='store_true')
args = parser.parse_args()
if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*',args.external_module_prefix):
    parser.error('--external-module-prefix must be a kernel identifier')
snapshot = json.loads(args.snapshot.read_text())
node = snapshot['nodes'][args.node]
if node['kind'] != 'host': parser.error('--node must select host')
windows = sorted(node['windows'],key=lambda x:x['base'])
if len(windows)!=2 or windows[0]['base']+windows[0]['size']!=windows[1]['base']:
    parser.error('test requires two contiguous private/shared windows')
if not any(w.get('coherent') for w in windows) or not any(not w.get('coherent') for w in windows):
    parser.error('test needs private pool and coherent shared windows')
transport = snapshot['transport']
host_id = node['test']['host_id']
output = Path(m5.options.outdir).resolve()
output.mkdir(parents=True,exist_ok=True)
parameters = node['params']
options = SimpleNamespace(
    THLink_base=windows[0]['base'],
    THLink_size=f"{sum(w['size'] for w in windows)}B",
    fabric_protocol='pbr', coherent_direct=True,
    coherent_ranges=parameters['coherent_ranges'], defer_start=True,
    host_id=host_id, host_pid=parameters['host_pid'],
    socket=Path(parameters['socket']),sync=True,
    link_latency=f"{transport['link_latency_ps']}ps",
    sync_interval=f"{transport['sync_interval_ps']}ps",
    send_latency=f"{transport['send_latency_ps']}ps",
    flit_mode=transport.get("slot_mode", "legacy"),
    flit_latency=f"{transport['send_latency_ps']}ps",
    pack_timeout=f"{transport.get('pack_timeout_ps', 0)}ps",
    pack_policy=transport.get("pack_policy", "fifo"),
    rx_dispatch=transport.get("rx_dispatch", "slot-order"),
    queue_depth=transport['queue_depth'],ring_entries=transport['ring_entries'],
    no_trace=args.no_trace,trace=output/'fabric.jsonl',
    stop_file=args.stop_file,wall_timeout_ms=transport['wall_timeout_ms'])
if args.boot_cpu=='kvm':
    processor=SerialSwitchableProcessor(starting_core_type=CPUTypes.KVM,
        switch_core_type=CPUTypes.TIMING,num_cores=1,isa=ISA.X86)
    for core in processor._all_cores():
        if core.is_kvm_core(): core.core.usePerf=False
else:
    processor=SimpleProcessor(cpu_type=CPUTypes.TIMING,num_cores=1,isa=ISA.X86)
cache=PrivateL1PrivateL2SharedL3CacheHierarchy(
    l1d_size='32KiB',l1d_assoc=8,l1i_size='32KiB',l1i_assoc=8,
    l2_size='256KiB',l2_assoc=8,l3_size='2MiB',l3_assoc=8)
board=RemoteTHLinkX86Board(options,clk_freq='2.4GHz',processor=processor,
    memory=DIMM_DDR5_4400(size='512MiB'),cache_hierarchy=cache)
dc_args=[]
if 'dc' in snapshot:
    mailbox=snapshot['dc']['mailboxes'][args.node]
    board.THLink_adapter.fm_socket=snapshot['dc']['sockets'][args.node]
    board.THLink_adapter.dc_mailbox=mailbox
    dc_args=[f'{args.external_module_prefix}_objects.dc_base={mailbox:#x}']
local_memory_ranges=[{'start':int(memory.range.start),
                      'end_exclusive':int(memory.range.end)}
                     for memory in board.memories]
THLink_end=options.THLink_base+sum(w['size'] for w in windows)
local_THLink_backing=any(r['start']<THLink_end and options.THLink_base<r['end_exclusive']
                      for r in local_memory_ranges)
if local_THLink_backing:
    raise RuntimeError('remote THLink window unexpectedly overlaps local AbstractMemory')
# A single active core needs no parallel event queue. Timing ROI events must
# not be rounded to a KVM multi-queue simulation quantum.
board.set_kernel_disk_workload(
    kernel=KernelResource(local_path=str(args.kernel.resolve())),
    disk_image=DiskImageResource(local_path=str(args.disk_image.resolve())),
    readfile_contents=script(args,host_id,windows),
    kernel_args=board.get_default_kernel_args()+dc_args+[
        'idle=nomwait','nokaslr',f'{args.external_module_prefix}.mode=reserved','numa=noacpi',
        'panic=-1'])
board.pc.south_bridge.ide.disks[0].image.image_file=str(output/'disk.cow')
simulator=SerialSimulator(board=board)
boot_exits=0
print(f'THLinkSIM_SHARED_FS_BOOT node={args.node} cpu={args.boot_cpu}',flush=True)
while True:
    boot_remaining=args.max_boot_ticks-int(m5.curTick())
    if boot_remaining<=0: raise RuntimeError('OS boot tick budget exhausted')
    simulator.run(max_ticks=boot_remaining)
    cause=simulator.get_last_exit_event_cause()
    if cause!='m5_exit instruction encountered':
        raise RuntimeError(f'unexpected boot exit: {cause}')
    boot_report=output/'guest-report.log'
    if boot_report.exists() and 'THLinkSIM_SHARED_FS_FAIL' in boot_report.read_text(errors='replace'):
        raise RuntimeError('guest preparation failed; inspect '+str(boot_report))
    print(f'THLinkSIM_SHARED_FS_BOOT_EXIT node={args.node} absolute_tick={int(m5.curTick())}',flush=True)
    ready=output/'guest-ready.log'
    if ready.exists() and f'THLinkSIM_SHARED_FS_ROI host={host_id}' in ready.read_text():
        break
    boot_exits+=1
    if boot_exits>3: raise RuntimeError('unmarked boot exit limit')
before=json.loads(board.THLink_adapter.result())
if before.get('accepted',0)!=0:
    raise RuntimeError('THLink data accessed during unmodelled OS fast-forward')
if args.boot_cpu=='kvm':
    print(f'THLinkSIM_SHARED_FS_SWITCH node={args.node}',flush=True)
    processor.switch()
board.THLink_adapter.activateTransport()
roi_origin=int(m5.curTick())
write_json(output/'roi-start.json',{'absolute_tick':roi_origin,
    'relative_tick':0,'fabric':json.loads(board.THLink_adapter.result()),
    'cpu':'TimingSimpleCPU','coherent_port':'Classic membus.mem_side_ports'})
print(f'THLinkSIM_SHARED_FS_ROI node={args.node} absolute_tick={roi_origin}',flush=True)
while True:
    left=args.max_roi_ticks-(int(m5.curTick())-roi_origin)
    if left<=0: raise RuntimeError('ROI tick budget exhausted')
    simulator.run(max_ticks=left)
    cause=simulator.get_last_exit_event_cause()
    if cause!='m5_exit instruction encountered':
        raise RuntimeError(f'unexpected ROI exit: {cause}')
    report=output/'guest-report.log'
    text=report.read_text(errors='replace') if report.exists() else ''
    console=output/'board.pc.com_1.device'
    if console.exists(): text+='\n'+console.read_text(errors='replace')
    if 'THLinkSIM_SHARED_FS_FAIL' in text or 'THLinkSIM_SHARED_FAIL' in text:
        raise RuntimeError(f'guest test failed; inspect {report}')
    if f'THLinkSIM_SHARED_PASS host={host_id} rounds={args.rounds} ' in text: break
    raise RuntimeError('unmarked ROI exit')
result={'node':args.node,'kind':'host','host_id':host_id,'passed':True,
    'boot_cpu':args.boot_cpu,'roi_cpu':'TimingSimpleCPU','synchronized':True,
    'roi_origin_absolute_tick':roi_origin,'roi_end_absolute_tick':int(m5.curTick()),
    'rounds':args.rounds,'local_THLink_backing':local_THLink_backing,
    'local_memory_ranges':local_memory_ranges,
    'coherent_port':'Classic membus.mem_side_ports','guest_report':text,
    'model':json.loads(board.THLink_adapter.result())}
# Keep cache hierarchy and adapter alive for late peer BI; only stop the CPU.
m5.drain()
for core in processor.get_cores(): core.core.switchOut()
board.THLink_adapter.freeze()
result['frozen']=True
write_json(output/'guest-result.json',result)
while True:
    model=json.loads(board.THLink_adapter.result())
    write_json(output/'status.json',{'absolute_tick':int(m5.curTick()),
        'relative_tick':model['transport']['relative_tick'],'model':model})
    event=m5.simulate(args.status_interval_ticks)
    if event.getCause()=='THLink fabric coordinated stop': break
    if event.getCause()!='simulate() limit reached':
        raise RuntimeError('unexpected frozen-host exit: '+event.getCause())
result['stop_cause']=event.getCause()
result['final_absolute_tick']=int(m5.curTick())
result['model']=json.loads(board.THLink_adapter.result())
m5.stats.dump()
write_json(output/'result.json',result)
print('THLinkSIM_SHARED_FS_HOST_PASS '+args.node,flush=True)
