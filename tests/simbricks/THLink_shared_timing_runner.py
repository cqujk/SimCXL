#!/usr/bin/env python3
"""Run two real SE CPUs through the four-table switches and device DCOH."""
import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

REPO=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(REPO/'configs/simbricks'))
from THLink_pbr_config import compile_topology,load_topology


def atomic_json(path,value):
    tmp=path.with_suffix(path.suffix+'.tmp');tmp.write_text(json.dumps(value,indent=2,sort_keys=True)+'\n');tmp.replace(path)


def read_json(path):
    try:return json.loads(path.read_text())
    except FileNotFoundError:return None


def verify(snapshot,results,rounds):
    if len({r['stop_tick'] for r in results.values()})!=1:raise RuntimeError('stop ticks disagree')
    for name,r in results.items():
        f=r['fabric']
        if not f['idle']:raise RuntimeError(f'{name} not idle')
        if any(f.get(k,0) for k in ('errors','error_responses','decode_errors','access_errors')):
            raise RuntimeError(f'{name} reports errors')
        transport=f['transport']
        if not transport['sync'] or transport['protocol_version']!=3:raise RuntimeError('requires synchronous protocol v3')
        for link in transport['links']:
            if len(link['channels'])!=6:raise RuntimeError('missing six independent credit classes')
            for c in link['channels']:
                if c['rx_used'] or c['reserved'] or c['tx_credits']!=snapshot['transport']['queue_depth']:
                    raise RuntimeError(f'{name}: credit leak')
        if snapshot['nodes'][name]['kind']=='host':
            if not r['passed'] or not r['cpu_drain_complete'] or not r['cacheable'] or not r['shared_no_explicit_cache_maintenance'] or not r['private_cache_flush']:
                raise RuntimeError(f'{name}: CPU program did not pass/drain')
            if f['accepted']!=f['completed']:raise RuntimeError('host requests incomplete')
            if f.get('bi_received',0)!=f.get('bi_completed',0):raise RuntimeError('host BI did not complete')
    for link in snapshot['links']:
        a,ap=link['a'].split('.');b,bp=link['b'].split('.')
        def port_index(name,port):
            node=snapshot['nodes'][name]
            return next(i for i,p in enumerate(node['ports']) if p['name']==port) if node['kind']=='switch' else 0
        al=results[a]['fabric']['transport']['links'][port_index(a,ap)]
        bl=results[b]['fabric']['transport']['links'][port_index(b,bp)]
        if al['sent']!=bl['received'] or bl['sent']!=al['received']:
            raise RuntimeError(f'link data imbalance {a} {b}')
    switches=[r['fabric'] for name,r in results.items() if snapshot['nodes'][name]['kind']=='switch']
    if any(s.get('local_bindings',0) or s.get('binding_count',0) for s in switches):
        raise RuntimeError('shared route unexpectedly used virtual-port bindings')
    if not all(s.get('bi_snoops',0)>0 and s.get('bi_responses',0)>0 for s in switches):
        raise RuntimeError('BI path did not traverse both switches')
    dirty=sum(r['fabric'].get('bi_dirty_writebacks',0) for name,r in results.items() if snapshot['nodes'][name]['kind']=='host')
    if not dirty:raise RuntimeError('no dirty data returned by actual host cache snoops')
    devices={name:r['fabric'] for name,r in results.items() if snapshot['nodes'][name]['kind']=='device'}
    shared=devices['mem2']
    for name,r in results.items():
        if snapshot['nodes'][name]['kind']=='device' and not r.get('native_backend',{}).get('native_drain_complete'):
            raise RuntimeError(f'{name}: native backend did not drain')
    dcoh=shared['dcoh']
    if not shared.get('shared_backing') or not dcoh['coherent_requests']:
        raise RuntimeError('no device shared coherence traffic')
    if not dcoh['bisnp_sent'] or dcoh['bisnp_sent']!=dcoh['birsp_received'] or dcoh['bi_inflight']:
        raise RuntimeError('BI requests did not complete')
    if not dcoh['writebacks_during_bi']:
        raise RuntimeError('no real dirty cache handoff during BI')
    return dict(verified=True,rounds=rounds,scope='synchronous-TimingSimpleCPU-Classic-WB-shared',
        private_pool_checked=True,shared_payload_checked=True,shared_no_cache_flush=True,private_cache_flush=True,
        six_credit_classes=True,four_direct_tables=True,dirty_handoff_verified=True,
        conflicts_observed=dcoh['conflicts'],host_dirty_snoop_writebacks=dirty,devices=devices,results=results)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--gem5',type=Path,default=REPO/'build/X86/gem5.opt')
    p.add_argument('--topology',type=Path,default=REPO/'configs/simbricks/topologies/pbr_shared.json')
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--queue-depth',type=int,default=1)
    p.add_argument('--rounds',type=int,default=8)
    p.add_argument('--timeout',type=float,default=180)
    p.add_argument('--max-ticks',type=int,default=10000000000)
    p.add_argument('--native-media',choices=('simple','ddr'),default='simple')
    p.add_argument('--trace',action='store_true')
    p.add_argument('--different-hpa',action='store_true',help='hostB maps shared backing at a different HPA; exercises BI reverse mapping')
    a=p.parse_args()
    if min(a.queue_depth,a.rounds,a.timeout,a.max_ticks)<=0:p.error('counts and limits must be positive')
    out=a.output.resolve();out.mkdir(parents=True,exist_ok=False)
    binary=out/'THLink_shared_se'
    subprocess.run(['gcc','-O2','-Wall','-Wextra','-Werror','-static',str(REPO/'tests/THLink_tests/THLink_shared_se.c'),'-o',str(binary)],check=True)
    processes={};logs={};commands={};deadline=time.monotonic()+a.timeout
    report=dict(verified=False,commands=commands,rounds=a.rounds,queue_depth=a.queue_depth,different_hpa=a.different_hpa)
    stop=out/'common.stop'
    def kill():
        for proc in processes.values():
            if proc.poll() is None:
                try:os.killpg(proc.pid,signal.SIGKILL)
                except ProcessLookupError:pass
        for proc in processes.values():proc.wait()
    try:
        with tempfile.TemporaryDirectory(prefix='THLink-shared-se-') as channel:
            source=load_topology(a.topology)
            if a.different_hpa:
                host=next(n for n in source['nodes'] if n['id']=='hostB')
                window=next(w for w in host['windows'] if w.get('coherent',False))
                original=window['base'];window['base']+=256<<20
                for node in source['nodes']:
                    if node['kind']=='switch':
                        for d in node['decoders']:
                            if d['host_pid']==host['pid'] and d['base']==original:d['base']=window['base']
                    elif node['id']=='mem2':
                        for d in node['ld_decoders']:
                            if d['ld_id']==1 and d['base']==original:d['base']=window['base']
            snapshot=compile_topology(source,channel,queue_depth=a.queue_depth,ring_entries=max(128,32*a.queue_depth+16))
            snapshot['transport']['wall_timeout_ms']=max(30000,int(a.timeout*1000))
            snapshot_path=out/'snapshot.json';atomic_json(snapshot_path,snapshot)
            for name in snapshot['launch_order']:
                node=snapshot['nodes'][name]
                sockets=[Path(link['socket']) for link in snapshot['links']
                    if name in (link['a'].split('.')[0],link['b'].split('.')[0]) and link['listen'].split('.')[0]!=name]
                while not all(s.exists() for s in sockets):
                    if time.monotonic()>deadline or any(proc.poll() is not None for proc in processes.values()):raise RuntimeError('listener startup failed')
                    time.sleep(.01)
                directory=out/name;directory.mkdir()
                cmd=[str(a.gem5.resolve()),'--listener-mode=off','-d',str(directory)]
                if node['kind']=='host':
                    cmd += [str(REPO/'tests/simbricks/THLink_shared_timing.py'),'--binary',str(binary),'--rounds',str(a.rounds)]
                else:
                    cmd += [str(REPO/'configs/simbricks/THLink_pbr_bench_endpoint.py'),'--native-media',a.native_media]
                cmd += ['--snapshot',str(snapshot_path),'--node',name,'--stop-file',str(stop),'--max-ticks',str(a.max_ticks),'--status-interval-ticks','1000000']
                if a.trace:cmd+=['--trace']
                commands[name]=cmd;log=(directory/'process.log').open('w');logs[name]=log
                processes[name]=subprocess.Popen(cmd,cwd=REPO,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
            atomic_json(out/'commands.json',commands)
            hosts=[name for name,n in snapshot['nodes'].items() if n['kind']=='host']
            while True:
                if time.monotonic()>deadline:raise TimeoutError('shared regression wall timeout')
                exited=[name for name,proc in processes.items() if proc.poll() is not None]
                if exited:raise RuntimeError(f'premature exit: {exited}')
                statuses={name:read_json(out/name/'status.json') for name in processes}
                if all(statuses.get(name) and statuses[name].get('program_done') for name in hosts):
                    if all(s and s.get('fabric',{}).get('idle') for s in statuses.values()):
                        tick=max(s['tick'] for s in statuses.values())+100000000
                        atomic=stop.with_suffix('.tmp');atomic.write_text(str(tick)+'\n');atomic.replace(stop)
                        report['coordinated_stop_tick']=tick
                        break
                time.sleep(.01)
            for name,proc in processes.items():
                proc.wait(timeout=max(.01,deadline-time.monotonic()))
                if proc.returncode:raise RuntimeError(f'{name} exit={proc.returncode}')
            results={name:read_json(out/name/'result.json') for name in processes}
            report.update(verify(snapshot,results,a.rounds))
    except Exception as e:
        report['error']=f'{type(e).__name__}: {e}'
        kill()
        for log in logs.values():log.flush()
        for name in processes:
            path=out/name/'process.log'
            print(name+'\n'+'\n'.join(path.read_text(errors='replace').splitlines()[-35:]),file=sys.stderr)
        print(report['error'],file=sys.stderr)
    finally:
        kill()
        for log in logs.values():log.close()
        report['returncodes']={name:proc.returncode for name,proc in processes.items()}
        report['status']={name:read_json(out/name/'status.json') for name in processes}
        atomic_json(out/'summary.json',report)
    print('THLink_SHARED_TIMING_RESULT '+json.dumps(dict(verified=report['verified'],output=str(out))))
    return 0 if report['verified'] else 1

if __name__=='__main__':sys.exit(main())
