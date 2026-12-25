"""A TimingSimpleCPU + Classic WB cache host for shared CXL regression."""
import argparse
import json
import re
from pathlib import Path
import m5
from _m5.drain import DrainManager, DrainState
from m5.objects import (AddrRange, Cache, CXLPbrHostAdapter, L2XBar, Process,
    Root, SEWorkload, SimpleMemory, SrcClockDomain, System, SystemXBar,
    VoltageDomain, X86TimingSimpleCPU)


def atomic_json(path, value):
    tmp=path.with_suffix(path.suffix+'.tmp')
    tmp.write_text(json.dumps(value,indent=2,sort_keys=True)+'\n')
    tmp.replace(path)

p=argparse.ArgumentParser(description=__doc__)
p.add_argument('--snapshot',type=Path,required=True)
p.add_argument('--node',required=True)
p.add_argument('--binary',type=Path,required=True)
p.add_argument('--rounds',type=int,default=8)
p.add_argument('--stop-file',type=Path,required=True)
p.add_argument('--status-interval-ticks',type=int,default=1000000)
p.add_argument('--max-ticks',type=int,default=10000000000)
p.add_argument('--trace',action='store_true')
a=p.parse_args()
snapshot=json.loads(a.snapshot.read_text()); n=snapshot['nodes'][a.node]; t=snapshot['transport']
replay=n.get('replay')
group_ring=n.get('group_ring',False)
roi={}
out=Path(m5.options.outdir);out.mkdir(parents=True,exist_ok=True)
m5.ticks.setGlobalFrequency('1ps');m5.ticks.fixGlobalFrequency()
system=System(mem_mode='timing',cache_line_size=64,mmap_using_noreserve=True,
              exit_on_work_items=bool(replay or group_ring))
system.voltage_domain=VoltageDomain(voltage='1V')
system.clk_domain=SrcClockDomain(clock='1GHz',voltage_domain=system.voltage_domain)
system.mem_ranges=[AddrRange(0,size='128MiB')]
system.cpu=X86TimingSimpleCPU()
system.l1i=Cache(size='16KiB',assoc=2,tag_latency=2,data_latency=2,response_latency=2,
    mshrs=4,tgts_per_mshr=20,is_read_only=True,writeback_clean=True)
system.l1d=Cache(size='16KiB',assoc=4,tag_latency=2,data_latency=2,response_latency=2,
    mshrs=16,tgts_per_mshr=20,writeback_clean=False)
system.l2bus=L2XBar()
system.l2=Cache(size='64KiB',assoc=8,tag_latency=12,data_latency=12,response_latency=12,
    mshrs=32,tgts_per_mshr=16,writeback_clean=False)
system.membus=SystemXBar()
system.cpu.icache_port=system.l1i.cpu_side;system.cpu.dcache_port=system.l1d.cpu_side
system.l1i.mem_side=system.l2bus.cpu_side_ports;system.l1d.mem_side=system.l2bus.cpu_side_ports
system.l2.cpu_side=system.l2bus.mem_side_ports;system.l2.mem_side=system.membus.cpu_side_ports
system.system_port=system.membus.cpu_side_ports
system.cpu.createInterruptController()
system.cpu.interrupts[0].pio=system.membus.mem_side_ports
system.cpu.interrupts[0].int_requestor=system.membus.cpu_side_ports
system.cpu.interrupts[0].int_responder=system.membus.mem_side_ports
system.local=SimpleMemory(range=system.mem_ranges[0],latency='30ns',latency_var='0ns')
system.local.port=system.membus.mem_side_ports
common=dict(link_latency=f'{t["link_latency_ps"]}ps',sync_interval=f'{t["sync_interval_ps"]}ps',
    flit_mode=t['slot_mode'],flit_latency=f'{t["send_latency_ps"]}ps',
    pack_timeout=f'{t["pack_timeout_ps"]}ps',pack_policy=t['pack_policy'],rx_dispatch=t['rx_dispatch'],
    send_latency=f'{t["send_latency_ps"]}ps',queue_depth=t['queue_depth'],ring_entries=t['ring_entries'],
    sync=True,trace_path=str(out/'fabric.jsonl') if a.trace else '',stop_file=str(a.stop_file),
    wall_timeout_ms=t['wall_timeout_ms'])
system.fabric=CXLPbrHostAdapter(**n['params'],host_id=n['test']['host_id'],**common)
# A coherent adapter must be directly on the snooping SystemXBar. The old
# CXLBridge is a non-snooping bridge and cannot carry the reverse BI path.
system.fabric.port=system.membus.mem_side_ports
system.workload=SEWorkload.init_compatible(str(a.binary))
args=[str(a.binary),str(n['test']['host_id'])]
args += ([str(replay['ops']), str(replay['mapped_bytes']), str(out/'ops.bin')]
         if replay else [str(a.rounds)])
process=Process(executable=str(a.binary),cmd=args,
    cwd=str(out),output=str(out/'program.stdout'),errout=str(out/'program.stderr'))
system.cpu.workload=process;system.cpu.createThreads()
root=Root(full_system=False,system=system);m5.instantiate()
private=next(w for w in n['windows'] if not w.get('coherent',False))
shared=next(w for w in n['windows'] if w.get('coherent',False))
if replay:
    window=shared if replay['placement']=='shared' else private
    assert process.map(0x1000000000,window['base'],replay['mapped_bytes'],cacheable=True)
else:
    assert process.map(0x1000000000,private['base'],4096,cacheable=True)
    assert process.map(0x1000010000,shared['base'],4096,cacheable=True)
done=False;drained=False


def status(cause=None):
    r=dict(node=a.node,kind='host',tick=int(m5.curTick()),program_done=done,
        cpu_drain_complete=drained,fabric=json.loads(system.fabric.result()),exit_cause=cause)
    atomic_json(out/'status.json',r)
    return r

status()
while True:
    if int(m5.curTick())>=a.max_ticks:raise RuntimeError('shared host tick budget exhausted')
    event=m5.simulate(min(a.status_interval_ticks,a.max_ticks-int(m5.curTick())))
    cause=event.getCause()
    if (replay or group_ring) and cause in ('workbegin','workend'):
        if cause in roi or (cause=='workend' and 'workbegin' not in roi):
            raise RuntimeError('invalid trace ROI markers')
        roi[cause]=int(m5.curTick())
    elif cause=='exiting with last active thread context':
        if done or event.getCode()!=0:raise RuntimeError(f'shared program failed rc={event.getCode()}')
        stdout=(out/'program.stdout').read_text()
        if replay:
            marker=(f'CXL_TRACE_PASS host={n["test"]["host_id"]} ops={replay["ops"]} '
                    f'writes={replay["writes"]} hash=')
            match=re.fullmatch(marker+r'([0-9a-f]{16})',stdout.strip())
            if not match or roi.get('workend',0)<=roi.get('workbegin',0):
                raise RuntimeError('incomplete trace or missing ROI')
            if replay['expected_hash'] not in (None,match[1]):
                raise RuntimeError('private trace read checksum mismatch')
            replay=dict(replay,read_hash=match[1],roi_ticks=roi['workend']-roi['workbegin'],**roi)
        elif f'CXL_SHARED_SE_PASS host={n["test"]["host_id"]} rounds={a.rounds}' not in stdout:
            raise RuntimeError('missing checked shared marker')
        manager=DrainManager.instance();limit=int(m5.curTick())+100000000
        while not manager.isDrained():
            if manager.tryDrain():break
            while True:
                remaining=min(limit,a.max_ticks)-int(m5.curTick())
                if remaining<=0:raise RuntimeError('shared CPU drain timed out')
                e=m5.simulate(min(a.status_interval_ticks,remaining));status(e.getCause())
                if e.getCause()=='Finished drain':break
                if e.getCause()!='simulate() limit reached':raise RuntimeError(e.getCause())
        assert system.cpu.getCCObject().drainState()==DrainState.Drained
        drained=True;system.cpu.switchOut();system.fabric.freeze();done=True
        print(stdout,end='',flush=True)
    elif cause=='CXL fabric coordinated stop':
        if not done or not status(cause)['fabric']['idle']:raise RuntimeError('premature common stop')
        break
    elif cause!='simulate() limit reached':raise RuntimeError(cause)
    status(cause)
r=status(cause);r.update(stop_tick=int(m5.curTick()),passed=True,cacheable=True,
    shared_no_explicit_cache_maintenance=True,private_cache_flush=not replay,scope='timing-Classic-SE')
if group_ring:
    if 'workbegin' not in roi or roi.get('workend',0)<=roi['workbegin']:
        raise RuntimeError('missing four-host ROI markers')
    r.update(group_roi=roi)
if replay:r.update(replay=replay)
else:r.update(rounds=a.rounds)
m5.stats.dump();atomic_json(out/'result.json',r)
print('CXL_SHARED_TIMING_HOST_PASS '+json.dumps(r,sort_keys=True),flush=True)
