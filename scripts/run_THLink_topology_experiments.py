#!/usr/bin/env python3
"""Run checked PBR graph correctness and simulator scalability experiments.

No subagent, no external workload: each node is an actual gem5 process with
native Type3 service. Fixed-total and fixed-per-host work are distinguished.
"""
import argparse
from collections import Counter, defaultdict, deque
import hashlib
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

REPO=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(REPO/'configs/simbricks'))
from THLink_topology_factory import make_topology
from THLink_pbr_config import compile_topology
from run_simbricks_THLink_pbr import _terminate, _tail, PASS, verify
from run_THLink_flit_system_experiments import archive_sources, SOURCE_FILES


def write(path,value):path.write_text(json.dumps(value,indent=2,sort_keys=True)+'\n')
def sha(path):return hashlib.sha256(path.read_bytes()).hexdigest()


def cases(group):
    if group=='correctness':
        base=[('chain',4),('ring',4),('star',5),('tree',7),('mesh',4),('mesh',9),('clique',4)]
        out=[]
        for kind,n in base:
            for depth,timeout in ((1,0),(8,32000)):
                out.append(dict(id=f'{kind}{n}-c{depth}-t{timeout//1000}',group=group,
                    kind=kind,switches=n,hosts=n,devices=n,transactions=4*n,
                    depth=depth,timeout_ps=timeout,trace=True,access_size=64,
                    different_hpa=False,stop_tick=10000000))
        for size in (8,64):
            out.append(dict(id=f'mesh9-alias-b{size}',group=group,kind='mesh',switches=9,
                hosts=9,devices=9,transactions=36,depth=2,timeout_ps=0,
                trace=True,access_size=size,different_hpa=True,stop_tick=10000000))
        return out
    if group in ('strong','weak','idle'):
        out=[]
        for n in (1,4,9,16):
            transactions=576//n if group=='strong' else (n if group=='idle' else 144)
            assert n <= transactions <= 1024
            out.append(dict(id=f'{group}-mesh{n}',group=group,kind='mesh',switches=n,
                hosts=n,devices=n,transactions=transactions,depth=8,timeout_ps=0,
                trace=False,access_size=64,different_hpa=False,
                stop_tick=50000000))
        return out
    if group in ('steady-strong','steady-weak','sync-floor'):
        return [dict(id=f'{group}-mesh{n}',group=group,kind='mesh',switches=n,
            hosts=n,devices=n,transactions=20736//n if group=='steady-strong' else (1296 if group=='steady-weak' else n),
            depth=8,timeout_ps=0,trace=False,access_size=64,different_hpa=False,
            stop_tick=1000000000) for n in (1,4,9,16)]
    if group=='stress':
        return [dict(id='stress-mesh25-h16-d25',group=group,kind='mesh',switches=25,
            hosts=16,devices=25,transactions=200,depth=8,timeout_ps=0,
            trace=False,access_size=64,different_hpa=False,stop_tick=1000000000)]
    if group=='large-correctness':
        return [dict(id=f'mesh{n}-h16-c{depth}-t{timeout//1000}',group=group,
            kind='mesh',switches=n,hosts=16,devices=n,transactions=4*n,
            depth=depth,timeout_ps=timeout,trace=True,access_size=64,
            different_hpa=True,stop_tick=100000000)
            for n in (16,25) for depth,timeout in ((1,0),(8,32000))]
    raise ValueError(group)


def sample_memory(procs):
    # RSS includes shared mappings/libraries in every process. PSS apportions
    # them. Do not call summed RSS physical memory consumption.
    rss=pss=0;live=0
    for proc in procs.values():
        if proc.poll() is not None:continue
        try:
            values={}
            for line in Path(f'/proc/{proc.pid}/smaps_rollup').read_text().splitlines():
                if ':' in line:
                    k,v=line.split(':',1)
                    if k in ('Rss','Pss'):values[k]=int(v.split()[0])
            rss+=values['Rss'];pss+=values['Pss'];live+=1
        except (FileNotFoundError,ProcessLookupError):pass
    return dict(tick_ns=time.monotonic_ns(),rss_kib=rss,pss_kib=pss,live_processes=live)


def oracle_path(manifest,start,target):
    if manifest['routing']=='xy':
        side=int(manifest['switches']**.5);u=start;path=[u]
        while u%side != target%side:
            u+=1 if target%side>u%side else -1;path.append(u)
        while u//side != target//side:
            u+=side if target//side>u//side else -side;path.append(u)
        return path
    # Independent shortest U*D* oracle: enumerate simple paths by length,
    # select lexicographically first legal path. A BFS rank supplies the order.
    adjacency=defaultdict(list)
    for u,v in manifest['edges']:adjacency[u].append(v);adjacency[v].append(u)
    dist={0:0};queue=deque([0])
    while queue:
        u=queue.popleft()
        for v in sorted(adjacency[u]):
            if v not in dist:dist[v]=dist[u]+1;queue.append(v)
    frontier=[[start]]
    while frontier:
        answers=[];new=[]
        for path in frontier:
            if path[-1]==target:answers.append(path);continue
            ranks=[(dist[u],u) for u in path]
            for v in sorted(adjacency[path[-1]]):
                if v in path:continue
                down=any(b>a for a,b in zip(ranks,ranks[1:]))
                if down and (dist[v],v)<ranks[-1]:continue
                new.append(path+[v])
        if answers:return min(answers)
        frontier=new
    raise AssertionError('oracle cannot reach destination')


def audit_routes(snapshot,manifest,results,out,transactions):
    expected=defaultdict(Counter); paths={}
    for p in snapshot['paths']:
        hid=results[p['host']]['tester']['host'];did=int(p['device'][3:])
        forward=[f'sw{i}' for i in oracle_path(manifest,manifest['host_switch'][hid],manifest['device_switch'][did])]
        reverse=[f'sw{i}' for i in oracle_path(manifest,manifest['device_switch'][did],manifest['host_switch'][hid])]
        assert p['request_switches']==forward and p['response_switches']==reverse
        paths[(p['host'],p['base'])]=p
    route_count=0
    for name,r in results.items():
        if r['kind']!='host':continue
        tx=[e for e in r['tester']['events'] if e['kind']=='tx']
        for e in tx:
            p=next(p for (host,base),p in paths.items() if host==name and base<=e['address']<base+p['size'])
            tag=1 if e['phase']=='initial' else e['index']+(2 if e['phase']=='write' else transactions+2)
            opcode=0 if e['phase']!='write' else (1 if e['length']==64 else 2)
            rsp=3 if opcode==0 else 4
            fw=p['request_switches'];rv=p['response_switches'];pid=p['host_pid'];dpid=p['device_pid'];ld=p['ld_id']
            hostidx=r['tester']['host'];deviceidx=int(p['device'][3:])
            for index,node in enumerate(fw):
                ingress=f'h{hostidx}' if index==0 else 'f'+fw[index-1][2:]
                port=next(i for i,v in enumerate(snapshot['nodes'][node]['ports']) if v['name']==ingress)
                key=(port,tag,opcode,0 if index==0 else 2,0 if index==0 else pid,0 if index==0 else dpid,0,e['address'])
                expected[node][key]+=1
            expected[p['device']][(0,tag,opcode,1,0,0,ld,e['address'])]+=1
            for index,node in enumerate(rv):
                ingress=f'd{deviceidx}' if index==0 else 'f'+rv[index-1][2:]
                port=next(i for i,v in enumerate(snapshot['nodes'][node]['ports']) if v['name']==ingress)
                expected[node][(port,tag,rsp,1 if index==0 else 2,0,0 if index==0 else pid,ld if index==0 else 0,0)]+=1
            expected[name][(0,tag,rsp,0,0,0,0,0)]+=1
            route_count+=1
    observed=defaultdict(Counter);dpa_checked=0;backend_checked=0
    backend_addresses={}
    for name,r in results.items():
        for line in (out/name/'fabric.jsonl').open():
            e=json.loads(line)
            if e['event']=='wire_recv':
                observed[name][tuple(e[k] for k in ('link','txn','opcode','format','spid','dpid','ld_id','address'))]+=1
            if e['event']=='device_hpa_to_dpa':
                ld=e['ld_id'];address=e['address']
                decoder=next(d for d in snapshot['nodes'][name]['ld_decoders'] if d['ld_id']==ld and d['base']<=address<d['base']+d['size'])
                assert e['aux']==address-decoder['base'],(name,e)
                backend_addresses[(name,ld,e['txn'])]=decoder['backing_base']+e['aux']
                dpa_checked+=1
            if e['event']=='device_backend_send':
                assert e['aux']==backend_addresses[(name,e['ld_id'],e['txn'])],(name,e)
                backend_checked+=1
        assert observed[name]==expected[name],(name,'per-port per-transaction routing mismatch',list((observed[name]-expected[name]).items())[:3],list((expected[name]-observed[name]).items())[:3])
    assert dpa_checked==backend_checked==route_count
    return dict(independent_graph_path_oracle='PASS',per_transaction_ingress_and_header_oracle='PASS',
        hpa_ld_backend_address_checks=backend_checked,transactions_checked=route_count,
        scope='Req/RwD/DRS/NDR; all hosts x all devices; normal routes, no fault injection')


def run(args,case,rep):
    folder=args.output/case['id']/f'repeat-{rep}';folder.mkdir(parents=True)
    started=time.monotonic();deadline=started+args.timeout
    source,manifest=make_topology(case['kind'],case['switches'],case['hosts'],case['devices'],different_hpa=case['different_hpa'])
    source['transport'].update(queue_depth=case['depth'],ring_entries=max(128,1<<(24*case['depth']+9).bit_length()),
        pack_timeout_ps=case['timeout_ps'],wall_timeout_ms=int(args.timeout*1000))
    # Idle fixture still runs minimal verified traffic before the measurement
    # horizon, so we measure synchronization overhead with data paths drained.
    procs={};logs={};commands={};samples=[];last_sample=0
    try:
        with tempfile.TemporaryDirectory(prefix='THLink-topo-') as channel:
            snapshot=compile_topology(source,channel);write(folder/'snapshot.json',snapshot);write(folder/'graph.json',manifest)
            barrier=folder/'start';launch_ns=time.monotonic_ns()
            stop=case['stop_tick']
            for name in snapshot['launch_order']:
                connectors=[Path(l['socket']) for l in snapshot['links'] if name in (l['a'].split('.')[0],l['b'].split('.')[0]) and l['listen'].split('.')[0]!=name]
                while not all(p.exists() for p in connectors):
                    if any(p.poll() is not None for p in procs.values()) or time.monotonic()>deadline:raise RuntimeError('startup failed')
                    time.sleep(.005)
                nodeout=folder/name;nodeout.mkdir()
                cmd=[str(args.gem5),'--listener-mode=off','--outdir',str(nodeout),str(REPO/'configs/simbricks/THLink_topology_node.py'),
                    '--snapshot',str(folder/'snapshot.json'),'--node',name,'--start-file',str(barrier),
                    '--transactions',str(case['transactions']),'--access-size',str(case['access_size']),
                    '--stop-tick',str(stop),'--host-pending-limit','64','--destination-order','round-robin',
                    '--read-start-ps','0','--native-media','simple','--native-queue-size','64',
                    '--flit-mode','packed','--flit-latency-ps','8000','--pack-timeout-ps',str(case['timeout_ps'])]
                if case['trace']:cmd.append('--trace')
                commands[name]=cmd;logs[name]=(nodeout/'process.log').open('w')
                procs[name]=subprocess.Popen(cmd,cwd=REPO,stdout=logs[name],stderr=subprocess.STDOUT,start_new_session=True)
            write(folder/'commands.json',commands)
            while not all((folder/n/'ready.json').exists() for n in procs):
                if any(p.poll() is not None for p in procs.values()) or time.monotonic()>deadline:raise RuntimeError('init barrier failed')
                time.sleep(.005)
            ready_ns=time.monotonic_ns();samples.append(sample_memory(procs));barrier.write_text('start\n')
            while any(p.poll() is None for p in procs.values()):
                if any(p.poll() not in (None,0) for p in procs.values()):raise RuntimeError('node failed')
                if time.monotonic()>deadline:raise TimeoutError('wall timeout')
                if time.monotonic()-last_sample>=.1:
                    samples.append(sample_memory(procs));last_sample=time.monotonic()
                time.sleep(.005)
            end_ns=time.monotonic_ns();results={n:json.loads((folder/n/'result.json').read_text()) for n in procs}
            checked=verify(snapshot,results,folder,SimpleNamespace(stop_tick=stop,transactions=case['transactions'],access_size=case['access_size'],native_mode='asic',native_media='simple'))
            for l in snapshot['links']:
                def get(ep):
                    n,p=ep.split('.');node=snapshot['nodes'][n]
                    i=0 if node['kind']!='switch' else next(i for i,v in enumerate(node['ports']) if v['name']==p)
                    return results[n]['model']['transport']['links'][i]
                left,right=get(l['a']),get(l['b'])
                assert left['actual_flits_sent']==right['actual_flits_received'] and right['actual_flits_sent']==left['actual_flits_received']
            if case['trace']:checked['trace_oracle']=audit_routes(snapshot,manifest,results,folder,case['transactions'])
            for name,result in results.items():
                if result['kind']=='host':
                    assert result['tester']['target_window_count']==case['devices']
                    assert result['tester']['destination_order']=='round-robin'
            perfs=[r['performance'] for r in results.values()]
            simulation_wall=(max(p['simulation_end_ns'] for p in perfs)-min(p['simulation_begin_ns'] for p in perfs))/1e9
            node_cpu=sum(p['simulation_user_s']+p['simulation_system_s'] for p in perfs)
            total_tx=sum(r['model']['accepted'] for r in results.values() if r['kind']=='host')
            flits=sum(l['actual_flits_sent'] for r in results.values() for l in r['model']['transport']['links'])
            simulated=max(r['stop_tick'] for r in results.values())/1e12
            stats=dict(case=case['id'],group=case['group'],repetition=rep,verified=True,
                switches=case['switches'],hosts=case['hosts'],devices=case['devices'],processes=len(procs),links=len(snapshot['links']),
                h2d_paths=len(snapshot['paths']),all_pairs_covered=True,transactions=total_tx,
                transactions_per_host_phase=case['transactions'],actual_hop_flits=flits,
                total_wall_s=(end_ns-launch_ns)/1e9,startup_wall_s=(ready_ns-launch_ns)/1e9,
                simulation_wall_s=simulation_wall,virtual_seconds=simulated,
                simulation_user_system_cpu_s=node_cpu,effective_cpu_cores=node_cpu/simulation_wall,
                transactions_per_wall_s=total_tx/simulation_wall,hop_flits_per_wall_s=flits/simulation_wall,
                simulated_us_per_wall_s=simulated*1e6/simulation_wall,
                peak_sum_pss_mib=max(s['pss_kib'] for s in samples)/1024,
                peak_sum_rss_mib=max(s['rss_kib'] for s in samples)/1024,
                peak_pss_at_ready_mib=samples[0]['pss_kib']/1024,
                sync_events=sum(l['sync_sent'] for r in results.values() for l in r['model']['transport']['links']),
                carry_flits=sum(l['carry_flits'] for r in results.values() for l in r['model']['transport']['links']),
                trace_enabled=case['trace'],depth=case['depth'],timeout_ps=case['timeout_ps'],
                route_table_rows=sum(len(n['params'].get('routes',[])) for n in snapshot['nodes'].values()),
                max_switch_hops=max(len(p['request_switches']) for p in snapshot['paths']))
            write(folder/'resource-samples.json',samples);write(folder/'verification.json',checked)
            write(folder/'metrics.json',stats);print(json.dumps(stats),flush=True);return stats
    except Exception as e:
        _terminate(procs);write(folder/'failure.json',dict(error=repr(e),case=case,logs={n:_tail(folder/n/'process.log') for n in procs}));raise
    finally:
        _terminate(procs)
        for f in logs.values():f.close()


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--group',choices=('correctness','large-correctness','strong','weak','idle','steady-strong','steady-weak','sync-floor','stress'),default='correctness')
    p.add_argument('--gem5',type=Path,default=REPO/'build/X86/gem5.opt')
    p.add_argument('--timeout',type=float,default=240)
    p.add_argument('--repeats',type=int,default=1)
    p.add_argument('--cases')
    a=p.parse_args();a.output=a.output.resolve();a.gem5=a.gem5.resolve()
    selected=cases(a.group)
    if a.cases:
        names=set(a.cases.split(','));selected=[c for c in selected if c['id'] in names]
        if names!={c['id'] for c in selected}:p.error('unknown case')
    a.output.mkdir(parents=True,exist_ok=False)
    files=set(SOURCE_FILES)|{'configs/simbricks/THLink_topology_factory.py','configs/simbricks/THLink_topology_node.py',
        'configs/simbricks/THLink_native_backend.py','scripts/run_THLink_topology_experiments.py','scripts/run_simbricks_THLink_pbr.py',
        'src/simbricks/THLink_test.cc','src/simbricks/THLink_test.hh','src/simbricks/THLinkFabricTest.py',
        'src/simbricks/THLink_pbr_host.hh','src/simbricks/THLink_pbr_switch.hh','src/simbricks/THLink_pbr_device.hh'}
    hashes=archive_sources(a.output,sorted(files));binary=sha(a.gem5)
    write(a.output/'provenance.json',dict(cases=selected,repeats=a.repeats,source_sha256=hashes,gem5_sha256=binary,
        machine=dict(cpu_count=os.cpu_count(),uname=list(os.uname()),meminfo=Path('/proc/meminfo').read_text()),
        measurements='start barrier after instantiate; time.monotonic_ns; CPU getrusage; aggregate sampled /proc/PID/smaps_rollup PSS and RSS',
        memory_warning='sum RSS double counts shared pages; report PSS; sampled peak is a lower bound',
        scope='single-machine multi-process actual FLIT simulation; weak and fixed-total workload distinguished'))
    records=[]
    for c in selected:
        for rep in range(1,a.repeats+1):
            records.append(run(a,c,rep));write(a.output/'measurements.json',records)
            assert sha(a.gem5)==binary and all(sha(REPO/n)==h for n,h in hashes.items())
    write(a.output/'provenance-end.json',dict(verified_runs=len(records),gem5_sha256=sha(a.gem5),source_sha256={n:sha(REPO/n) for n in hashes}))


if __name__=='__main__':main()
