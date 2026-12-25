#!/usr/bin/env python3
"""Run two or four real SE CPUs through the four-table switches and device DCOH."""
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
from cxl_pbr_config import compile_topology,load_topology
from cxl_replay import prepare
from cxl_group_topology import LAYOUTS, four_hosts


def atomic_json(path,value):
    tmp=path.with_suffix(path.suffix+'.tmp');tmp.write_text(json.dumps(value,indent=2,sort_keys=True)+'\n');tmp.replace(path)


def read_json(path):
    try:return json.loads(path.read_text())
    except FileNotFoundError:return None


def verify(snapshot,results,rounds):
    replay=snapshot.get('replay_placement')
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
            if not r['passed'] or not r['cpu_drain_complete'] or not r['cacheable'] or not r['shared_no_explicit_cache_maintenance'] or not (replay or r['private_cache_flush']):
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
    if not replay and not all(s.get('bi_snoops',0)>0 and s.get('bi_responses',0)>0 for s in switches):
        raise RuntimeError('BI path did not traverse both switches')
    dirty=sum(r['fabric'].get('bi_dirty_writebacks',0) for name,r in results.items() if snapshot['nodes'][name]['kind']=='host')
    if not replay and not dirty:raise RuntimeError('no dirty data returned by actual host cache snoops')
    devices={name:r['fabric'] for name,r in results.items() if snapshot['nodes'][name]['kind']=='device'}
    shared=devices['mem2']
    for name,r in results.items():
        if snapshot['nodes'][name]['kind']=='device' and not r.get('native_backend',{}).get('native_drain_complete'):
            raise RuntimeError(f'{name}: native backend did not drain')
    dcoh=shared['dcoh']
    if (dcoh['group_hits'] + dcoh['root_lookups'] != dcoh['coherent_requests'] or
            dcoh['group_revokes'] != dcoh['group_acks'] or
            dcoh['local_bis'] + dcoh['remote_bis'] != dcoh['bisnp_sent']):
        raise RuntimeError('unbalanced directory requests, group ACKs or leaf BIs')
    hosts=[r['fabric'] for name,r in results.items() if snapshot['nodes'][name]['kind']=='host']
    for h in hosts:
        if not replay and h['permission_policy']=='shared-first' and not h['grants_s']:
            raise RuntimeError('shared-first never received S')
        if h['permission_policy']=='eager-x' and h['grants_s']:
            raise RuntimeError('unexpected grant for eager-x')
    if not replay and all(h['permission_policy']=='shared-first' for h in hosts) and not sum(h['s_to_x'] for h in hosts):
        raise RuntimeError('read-shared then write did not exercise an upgrade')
    if (sum(h['grants_s'] for h in hosts)!=dcoh['shared_grants'] or
            sum(h['grants_x'] for h in hosts)!=dcoh['exclusive_grants']):
        raise RuntimeError('host grants disagree with device directory')
    early=sum(h['early_conflicts'] for h in hosts)
    late=sum(h['late_conflicts'] for h in hosts)
    if early+late!=dcoh['conflicts']:
        raise RuntimeError('BIConflict acknowledgements disagree with DCOH')
    for name,node in snapshot['nodes'].items():
        if node['params'].get('xbar_mode')!='cell-voq':continue
        sw=results[name]['fabric']; x=sw['crossbar']
        if (x['mode']!='cell-voq' or x['completions']!=sw['requests']+sw['responses'] or
                x['beats']<x['completions'] or (not replay and x['beats']==x['completions']) or
                x['peak_cells']>x['capacity_cells'] or
                x['peak_buffered_per_class']>node['params']['xbar_depth']):
            raise RuntimeError(f'{name}: inconsistent cell accounting')
    if replay:
        target,other=('mem1','mem2') if replay=='pool' else ('mem2','mem1')
        if (not all(h['accepted'] for h in hosts) or devices[other]['accepted'] or
                not devices[target]['accepted'] or
                devices[target]['accepted']!=devices[target]['completed'] or
                bool(dcoh['coherent_requests'])!=(replay=='shared')):
            raise RuntimeError('wrong trace destination or incomplete device traffic')
        if dcoh['bisnp_sent']!=dcoh['birsp_received'] or dcoh['bi_inflight']:
            raise RuntimeError('unfinished trace BI')
        return dict(verified=True,scope='SE-CPU-address-replay',placement=replay,
            read_hash_checked=replay=='pool',conflicts_observed=dcoh['conflicts'],
            replay={name:r['replay'] for name,r in results.items() if 'replay' in r},
            devices=devices,results=results)
    if not shared.get('shared_backing') or not dcoh['coherent_requests']:
        raise RuntimeError('no device shared coherence traffic')
    if not dcoh['bisnp_sent'] or dcoh['bisnp_sent']!=dcoh['birsp_received'] or dcoh['bi_inflight']:
        raise RuntimeError('BI requests did not complete')
    if not dcoh['writebacks_during_bi']:
        raise RuntimeError('no real dirty cache handoff during BI')
    return dict(verified=True,rounds=rounds,scope='synchronous-TimingSimpleCPU-Classic-WB-shared',
        private_pool_checked=True,shared_payload_checked=True,shared_no_cache_flush=True,private_cache_flush=True,
        six_credit_classes=True,four_direct_tables=True,dirty_handoff_verified=True,
        conflicts_observed=dcoh['conflicts'],early_conflicts=early,late_conflicts=late,
        host_dirty_snoop_writebacks=dirty,devices=devices,results=results)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--gem5',type=Path,default=REPO/'build/X86/gem5.opt')
    p.add_argument('--topology',type=Path,default=REPO/'configs/simbricks/topologies/pbr_shared.json')
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--four-hosts', choices=LAYOUTS,
                   help='four-writer ring: flat, pairs AB/CD, striped AC/BD, or single group')
    p.add_argument('--root-lookup-ps', type=int, default=0,
                   help='extra directory lookup time for the four-host experiment')
    p.add_argument('--policy',choices=('shared-first','eager-x','mixed'))
    p.add_argument('--cell-voq',action='store_true')
    p.add_argument('--require-bi-conflicts',action='store_true',
                   help='fail if the workload did not exercise BIConflict')
    p.add_argument('--queue-depth',type=int,default=1)
    p.add_argument('--rounds',type=int,help='shared regression rounds (default 8, not used for replay)')
    p.add_argument('--timeout',type=float)
    p.add_argument('--max-ticks',type=int)
    p.add_argument('--native-media',choices=('simple','ddr'),default='simple')
    p.add_argument('--trace',action='store_true',help='write fabric.jsonl output on each node')
    p.add_argument('--replay',type=Path,nargs=2,metavar=('HOST_A','HOST_B'),
                   help='input CPU memory traces: R/W byte_offset size, optionally gzip')
    p.add_argument('--placement',choices=('pool','shared'),
                   help='pool (default) isolates hosts; shared aliases their input offsets')
    p.add_argument('--limit',type=int,help='maximum input records per host (before splitting)')
    p.add_argument('--different-hpa',action='store_true',help='hostB maps shared backing at a different HPA; exercises BI reverse mapping')
    a=p.parse_args()
    if a.four_hosts and a.replay:
        p.error('the four-host ring cannot use two replay traces')
    if a.root_lookup_ps < 0 or (a.root_lookup_ps and not a.four_hosts):
        p.error('root lookup delay requires --four-hosts and a nonnegative value')
    if not a.replay and (a.limit is not None or a.placement):
        p.error('--limit and --placement require --replay')
    if a.replay and a.rounds is not None:p.error('use --limit instead of --rounds with --replay')
    a.placement=a.placement or 'pool'
    if a.rounds is None:a.rounds=8
    if a.timeout is None:a.timeout=480 if a.replay else 180
    if a.max_ticks is None:a.max_ticks=150000000000 if a.replay else 10000000000
    if a.limit is not None and a.limit<=0:p.error('--limit must be positive')
    if a.replay and a.placement=='pool' and (a.require_bi_conflicts or a.different_hpa):
        p.error('BI and different shared HPA options require shared replay')
    if min(a.queue_depth,a.rounds,a.timeout,a.max_ticks)<=0:p.error('counts and limits must be positive')
    out=a.output.resolve();out.mkdir(parents=True,exist_ok=False)
    binary=out/('cxl_group_se' if a.four_hosts else 'cxl_trace_replay' if a.replay else 'cxl_shared_se')
    subprocess.run(['gcc','-O2','-Wall','-Wextra','-Werror','-static',str(REPO/'tests/cxl_tests'/(binary.name+'.c')),'-o',str(binary)],check=True)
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
        with tempfile.TemporaryDirectory(prefix='cxl-shared-se-') as channel:
            source=load_topology(a.topology)
            if a.four_hosts:
                four_hosts(source, a.four_hosts, a.root_lookup_ps)
                report.update(layout=a.four_hosts, root_lookup_ps=a.root_lookup_ps)
            if a.cell_voq:
                source['transport']['slot_mode']='packed'
            for node in source['nodes']:
                if node['kind']=='host' and a.policy:
                    node['permission_policy']=(a.policy if a.policy!='mixed' else
                        ('shared-first' if node['host_id']==0 else 'eager-x'))
                if node['kind']=='switch' and a.cell_voq:
                    node['crossbar']=dict(mode='cell-voq',cycle_ps=1000,beat_bytes=16,depth=a.queue_depth,execution='cycle')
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
            if a.replay:
                report.pop('rounds')
                snapshot['replay_placement']=a.placement
                for host,name in enumerate(('hostA','hostB')):
                    node=snapshot['nodes'][name]
                    if node['test']['host_id']!=host:raise ValueError('expected hostA=0, hostB=1')
                    window=next(w for w in node['windows'] if w.get('coherent',False)==(a.placement=='shared'))
                    (out/name).mkdir()
                    node['replay']=prepare(a.replay[host],out/name/'ops.bin',host,
                        a.placement,a.limit,window['size'])
            if a.four_hosts:
                for node in snapshot['nodes'].values():
                    if node['kind']=='host':
                        node['group_ring']=True
            snapshot['transport']['wall_timeout_ms']=max(30000,int(a.timeout*1000))
            snapshot_path=out/'snapshot.json';atomic_json(snapshot_path,snapshot)
            for name in snapshot['launch_order']:
                node=snapshot['nodes'][name]
                sockets=[Path(link['socket']) for link in snapshot['links']
                    if name in (link['a'].split('.')[0],link['b'].split('.')[0]) and link['listen'].split('.')[0]!=name]
                while not all(s.exists() for s in sockets):
                    if time.monotonic()>deadline or any(proc.poll() is not None for proc in processes.values()):raise RuntimeError('listener startup failed')
                    time.sleep(.01)
                directory=out/name;directory.mkdir(exist_ok=True)
                cmd=[str(a.gem5.resolve()),'--listener-mode=off','-d',str(directory)]
                if node['kind']=='host':
                    cmd += [str(REPO/'tests/simbricks/cxl_shared_timing.py'),'--binary',str(binary),'--rounds',str(a.rounds)]
                else:
                    cmd += [str(REPO/'configs/simbricks/cxl_pbr_bench_endpoint.py'),'--native-media',a.native_media]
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
            checked=verify(snapshot,results,a.rounds)
            if a.four_hosts:
                d = checked['devices']['mem2']['dcoh']
                if d['grouped'] != (a.four_hosts != 'flat'):
                    raise RuntimeError('unexpected grouping mode')
                rois = [results[h]['group_roi'] for h in hosts]
                checked['group_roi_ticks'] = (max(r['workend'] for r in rois) -
                                              min(r['workbegin'] for r in rois))
                if a.four_hosts == 'pairs':
                    if not (d['group_x_hits'] and d['local_bis'] and d['remote_bis']):
                        raise RuntimeError('missing local X reuse or BI coverage')
                    if (all(results[h]['fabric']['permission_policy'] == 'shared-first'
                            for h in hosts) and d['remote_bis'] <= d['group_acks']):
                        raise RuntimeError('missing multi-member group recall')
            if a.require_bi_conflicts and not checked['conflicts_observed']:
                raise RuntimeError('no BIConflict observed; try queue depth 4')
            report.update(checked)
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
    print('CXL_SHARED_TIMING_RESULT '+json.dumps(dict(verified=report['verified'],output=str(out))))
    return 0 if report['verified'] else 1

if __name__=='__main__':sys.exit(main())
