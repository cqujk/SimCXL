"""FLIT policy shared-message experiment: WB Classic and optional private stream."""
import argparse
import json
from pathlib import Path
import m5
from _m5.drain import DrainManager, DrainState
from m5.objects import (AddrRange, Cache, THLinkPbrHostAdapter, L2XBar, Process,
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
p.add_argument('--rounds',type=int,default=32)
p.add_argument('--warmup',type=int,default=4)
p.add_argument('--payload',type=int,default=64)
p.add_argument('--padded',type=int,choices=(0,1),default=1)
p.add_argument('--background-lines',type=int,default=0)
p.add_argument('--stop-file',type=Path,required=True)
p.add_argument('--status-interval-ticks',type=int,default=1000000)
p.add_argument('--max-ticks',type=int,default=10000000000)
p.add_argument('--trace',action='store_true')
a=p.parse_args()
snapshot=json.loads(a.snapshot.read_text()); n=snapshot['nodes'][a.node]; t=snapshot['transport']
out=Path(m5.options.outdir);out.mkdir(parents=True,exist_ok=True)
m5.ticks.setGlobalFrequency('1ps');m5.ticks.fixGlobalFrequency()
system=System(mem_mode='timing',cache_line_size=64,mmap_using_noreserve=True,exit_on_work_items=True)
system.voltage_domain=VoltageDomain(voltage='1V')
system.clk_domain=SrcClockDomain(clock=snapshot.get('experiment_host_clock','1GHz'),voltage_domain=system.voltage_domain)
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
    send_latency=f'{t["send_latency_ps"]}ps',queue_depth=t['queue_depth'],ring_entries=t['ring_entries'],
    sync=True,trace_path=str(out/'fabric.jsonl') if a.trace else '',stop_file=str(a.stop_file),
    wall_timeout_ms=t['wall_timeout_ms'],
    flit_mode=t.get('slot_mode','legacy'),
    pack_timeout=f"{snapshot.get('experiment_node_timeouts_ps',{}).get(a.node,t.get('pack_timeout_ps',0))}ps",
    pack_policy=t.get('pack_policy','fifo'),
    rx_dispatch=t.get('rx_dispatch','slot-order'),
    flit_latency=f"{t['send_latency_ps']}ps")
system.fabric=THLinkPbrHostAdapter(**n['params'],host_id=n['test']['host_id'],**common)
# A coherent adapter must be directly on the snooping SystemXBar. The old
# THLinkBridge is a non-snooping bridge and cannot carry the reverse BI path.
system.fabric.port=system.membus.mem_side_ports
system.workload=SEWorkload.init_compatible(str(a.binary))
process=Process(executable=str(a.binary),cmd=[str(a.binary),str(n['test']['host_id']),str(a.rounds),str(a.warmup),str(a.payload),str(a.padded),str(a.background_lines)],
    cwd=str(out),output=str(out/'program.stdout'),errout=str(out/'program.stderr'))
system.cpu.workload=process;system.cpu.createThreads()
root=Root(full_system=False,system=system);m5.instantiate()
private=next(w for w in n['windows'] if not w.get('coherent',False))
shared=next(w for w in n['windows'] if w.get('coherent',False))
assert process.map(0x1000000000,private['base'],4096,cacheable=True)
assert process.map(0x1000010000,shared['base'],8192,cacheable=True)
assert process.map(0x1000100000,private['base']+0x100000,256*1024,cacheable=True)
done=False;drained=False;roi_begin=None;roi_end=None
round_starts={};round_intervals=[]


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
    if cause=='workbegin':
        work_id=event.getCode()
        if work_id==0:
            if roi_begin is not None: raise RuntimeError('duplicate ROI workbegin')
            roi_begin=dict(tick=int(m5.curTick()),fabric=json.loads(system.fabric.result()))
            atomic_json(out/'roi-begin.json',roi_begin)
        else:
            if roi_begin is None or roi_end is not None or work_id in round_starts:
                raise RuntimeError('invalid per-round workbegin')
            round_starts[work_id]=int(m5.curTick())
    elif cause=='workend':
        work_id=event.getCode()
        if work_id==0:
            if roi_begin is None or roi_end is not None or round_starts:
                raise RuntimeError('unmatched ROI workend')
            roi_end=dict(tick=int(m5.curTick()),fabric=json.loads(system.fabric.result()))
            atomic_json(out/'roi-end.json',roi_end)
        else:
            if work_id not in round_starts: raise RuntimeError('round workend without begin')
            begin=round_starts.pop(work_id);end=int(m5.curTick())
            round_intervals.append(dict(round=work_id,begin_tick=begin,end_tick=end,
                ticks=end-begin,ns=(end-begin)/1000))
    elif cause=='exiting with last active thread context':
        if done or event.getCode()!=0:raise RuntimeError(f'shared program failed rc={event.getCode()}')
        stdout=(out/'program.stdout').read_text()
        marker=f'THLink_FLIT_SHARED_PASS host={n["test"]["host_id"]} rounds={a.rounds} warmup={a.warmup} payload={a.payload} padded={a.padded} background={a.background_lines}'
        if marker not in stdout:raise RuntimeError('missing checked shared marker')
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
    elif cause=='THLink fabric coordinated stop':
        if not done or not status(cause)['fabric']['idle']:raise RuntimeError('premature common stop')
        break
    elif cause!='simulate() limit reached':raise RuntimeError(cause)
    status(cause)
if roi_begin is None or roi_end is None or roi_end['tick']<=roi_begin['tick']:
    raise RuntimeError('missing or empty measurement ROI')
if len(round_intervals)!=a.rounds or {r['round'] for r in round_intervals}!=set(range(1,a.rounds+1)):
    raise RuntimeError('incomplete per-round markers')
r=status(cause);r.update(stop_tick=int(m5.curTick()),passed=True,cacheable=True,
    roi_begin=roi_begin,roi_end=roi_end,roi_ticks=roi_end['tick']-roi_begin['tick'],
    round_intervals=round_intervals,
    tick_frequency_hz=1000000000000,warmup=a.warmup,payload_bytes=a.payload,padded=a.padded,
    shared_no_explicit_cache_maintenance=True,background_lines_per_wait_poll=a.background_lines,private_cache_flush=True,rounds=a.rounds,scope='timing-Classic-SE')
m5.stats.dump();atomic_json(out/'result.json',r)
print('THLink_FLIT_SHARED_HOST_PASS '+json.dumps(r,sort_keys=True),flush=True)
