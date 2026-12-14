"""CPU-free switch or Type-3 endpoint for Linux shared-FAM validation."""
import argparse
import json
from pathlib import Path
import m5
from m5.objects import (AddrRange, THLinkPooledMemoryDevice, THLinkStaticPbrSwitch,
    Root, SrcClockDomain, StubWorkload, System, VoltageDomain)
from THLink_native_backend import configure_native_type3


def write_json(path,value):
    temporary=path.with_suffix(path.suffix+'.tmp')
    temporary.write_text(json.dumps(value,indent=2,sort_keys=True)+'\n')
    temporary.replace(path)

parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--snapshot',type=Path,required=True)
parser.add_argument('--node',required=True)
parser.add_argument('--stop-file',type=Path,required=True)
parser.add_argument('--native-media',choices=('simple','ddr'),default='simple')
parser.add_argument('--status-interval-ticks',type=int,default=100000000)
parser.add_argument('--no-trace',action='store_true')
args=parser.parse_args()
snapshot=json.loads(args.snapshot.read_text())
node=snapshot['nodes'][args.node]
transport=snapshot['transport']
output=Path(m5.options.outdir).resolve()
output.mkdir(parents=True,exist_ok=True)
m5.ticks.setGlobalFrequency('1ps')
m5.ticks.fixGlobalFrequency()
common=dict(link_latency=f"{transport['link_latency_ps']}ps",
    sync_interval=f"{transport['sync_interval_ps']}ps",
    send_latency=f"{transport['send_latency_ps']}ps",
    flit_mode=transport.get("slot_mode", "legacy"),
    flit_latency=f"{transport['send_latency_ps']}ps",
    pack_timeout=f"{transport.get('pack_timeout_ps', 0)}ps",
    pack_policy=transport.get("pack_policy", "fifo"),
    rx_dispatch=transport.get("rx_dispatch", "slot-order"),
    queue_depth=transport['queue_depth'],ring_entries=transport['ring_entries'],
    sync=True,trace_path='' if args.no_trace else str(output/'fabric.jsonl'),
    stop_file=str(args.stop_file),wall_timeout_ms=transport['wall_timeout_ms'])
system=System(mem_mode='timing',cache_line_size=64,workload=StubWorkload())
system.voltage_domain=VoltageDomain(voltage='1V')
system.clk_domain=SrcClockDomain(clock='1GHz',voltage_domain=system.voltage_domain)
native=None
if node['kind']=='switch':
    system.mem_ranges=[]
    system.fabric=THLinkStaticPbrSwitch(**node['params'],
        route_latency=f"{transport['route_latency_ps']}ps",**common)
elif node['kind']=='device':
    if 'dc' in snapshot:
        common['fm_socket']=snapshot['dc']['sockets'][args.node]
    backend=node['backend']
    system.mem_ranges=[AddrRange(backend['backend_base'],size=backend['capacity_bytes'])]
    system.fabric=THLinkPooledMemoryDevice(**node['params'],**common)
    native=configure_native_type3(system,system.fabric,**backend,
        is_asic=True,media=args.native_media,memory_latency='30ns')
else: parser.error('endpoint must be switch or device')
root=Root(full_system=False,system=system)
m5.instantiate()
while True:
    model=json.loads(system.fabric.result())
    write_json(output/'status.json',{'absolute_tick':int(m5.curTick()),
        'relative_tick':model['transport']['relative_tick'],'model':model})
    event=m5.simulate(args.status_interval_ticks)
    if event.getCause()=='THLink fabric coordinated stop': break
    if event.getCause()!='simulate() limit reached':
        raise RuntimeError('unexpected endpoint exit: '+event.getCause())
result={'node':args.node,'kind':node['kind'],'stop_cause':event.getCause(),
    'final_absolute_tick':int(m5.curTick()),'model':json.loads(system.fabric.result())}
if native is not None:
    native.drain_after_stop(stop_cause=event.getCause(),sources_stopped=True)
    result['native_backend']=native.result()
m5.stats.dump()
write_json(output/'result.json',result)
print('THLinkSIM_SHARED_FS_ENDPOINT_PASS '+args.node,flush=True)
