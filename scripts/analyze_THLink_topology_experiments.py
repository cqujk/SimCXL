#!/usr/bin/env python3
"""Verify and plot static PBR graph correctness and host resource scaling."""
import argparse
from collections import Counter,defaultdict
from copy import deepcopy
import csv
import hashlib
import json
from pathlib import Path
import statistics
import sys

REPO=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(REPO/'configs/simbricks'))
from THLink_topology_factory import make_topology
from THLink_pbr_config import compile_topology


def read(path):return json.loads(path.read_text())
def write(path,value):path.write_text(json.dumps(value,indent=2,sort_keys=True)+'\n')
def sha(path):return hashlib.sha256(path.read_bytes()).hexdigest()


def negative_checks():
    checks=[]
    def reject(label,source,match):
        try:compile_topology(source,'/tmp/THLink-negative-audit')
        except ValueError as e:
            assert match in str(e),(label,str(e))
            checks.append(dict(case=label,rejected=True,reason=str(e)))
        else:raise AssertionError('unsafe configuration accepted: '+label)
    source,_=make_topology('ring',4,clockwise=True)
    reject('individually_loop_free_clockwise_ring_has_channel_dependency_cycle',source,'channel-dependency cycle')
    source,_=make_topology('mesh',9)
    for switch,ingress,egress in ((0,'h0','f1'),(0,'f3','f1'),(1,'f0','f4'),(4,'f1','f3'),(3,'f4','f0')):
        sw=next(n for n in source['nodes'] if n['id']==f'sw{switch}')
        row=next((r for r in sw['routes'] if r['ingress']==ingress and r['dpid']==72),None)
        if row is None:
            sw['routes'].append(dict(ingress=ingress,dpid=72,egress=egress))
        else:
            row['egress']=egress
    reject('actual_request_forwarding_loop',source,'request routing loop')
    source,_=make_topology('mesh',4);sw=next(n for n in source['nodes'] if n['id']=='sw0')
    sw['routes']=[r for r in sw['routes'] if not(r['ingress']=='h0' and r['dpid']==67)]
    reject('missing_forward_route',source,'missing route')
    source,_=make_topology('mesh',4);sw=next(n for n in source['nodes'] if n['id']=='sw3')
    sw['routes']=[r for r in sw['routes'] if not(r['ingress']=='d3' and r['dpid']==16)]
    reject('missing_return_route',source,'missing route')
    source,_=make_topology('mesh',4);sw=next(n for n in source['nodes'] if n['id']=='sw0')
    next(r for r in sw['routes'] if r['ingress']=='h0' and r['dpid']==67)['egress']='d0'
    reject('wrong_device_egress',source,'DPID must match')
    source,_=make_topology('mesh',4);sw=next(n for n in source['nodes'] if n['id']=='sw0')
    sw['ld_mappings'][1]['ld_id']=0
    reject('two_hosts_bound_to_one_ld_interface',source,'one private host binding')
    source,_=make_topology('ring',4)
    # Change physical socket-listener orientation into a directed startup cycle.
    for l in source['links']:
        if l['a'].startswith('sw') and '.f' in l['a']:
            u=int(l['a'].split('.')[0][2:]);v=int(l['b'].split('.')[0][2:])
            l['listen']=l['b'] if (v-u)%4==1 else l['a']
    reject('socket_startup_cycle_separate_from_route_cycle',source,'listener startup dependency cycle')
    return checks


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output',type=Path,default=REPO/'output/experiments/THLink-topology-analysis-20261210')
    p.add_argument('--figures',type=Path,default=REPO/'doc/figures/THLink-topology-20261210')
    a=p.parse_args();a.output.mkdir(parents=True,exist_ok=True);a.figures.mkdir(parents=True,exist_ok=True)
    roots={g:REPO/f'output/experiments/THLink-topology-final-{g}-20261210' for g in ('correctness','large-correctness','steady-strong','steady-weak','sync-floor','stress','shared')}
    records=[];coverage=[];hashes=set();sources={}
    for group,root in roots.items():
        begin,end=read(root/'provenance.json'),read(root/'provenance-end.json')
        assert begin['gem5_sha256']==end['gem5_sha256']
        assert begin['source_sha256']==end['source_sha256']
        hashes.add(begin['gem5_sha256']);sources[group]=begin['source_sha256']
        for path,h in begin['source_sha256'].items():assert sha(root/'source-snapshot'/path)==h
        if group=='shared':continue
        measured=read(root/'measurements.json')
        assert end['verified_runs']==len(measured)
        for m in measured:
            assert m['verified']
            folder=root/m['case']/f'repeat-{m["repetition"]}'
            v=read(folder/'verification.json');assert v['verified']
            if m['trace_enabled']:
                assert v['trace_oracle']['per_transaction_ingress_and_header_oracle']=='PASS'
                coverage.append(dict(case=m['case'],shape=m['case'].split('-')[0],switches=m['switches'],hosts=m['hosts'],devices=m['devices'],paths=m['h2d_paths'],
                    requests_checked=v['trace_oracle']['transactions_checked'],carry_flits=m['carry_flits'],depth=m['depth'],timeout_ps=m['timeout_ps']))
            records.append(m|dict(root=str(root)))
    assert len(hashes)==1
    binary=next(iter(hashes))
    assert sha(REPO/'build/X86/gem5.opt')==binary
    # Binary and production model are identical for all reported matrices;
    # the runner later adds the stress case without changing earlier cases.
    for path in ('src/simbricks/THLink_test.cc','src/simbricks/THLink_pbr_switch.cc','src/simbricks/THLink_transport.cc','configs/simbricks/THLink_topology_factory.py'):
        h={v[path] for v in sources.values() if path in v};assert len(h)==1,(path,h)
    grouped=defaultdict(list)
    for r in records:
        if not r['trace_enabled']:grouped[r['case']].append(r)
    summary=[]
    fields=('simulation_wall_s','startup_wall_s','total_wall_s','peak_sum_pss_mib','peak_sum_rss_mib',
        'simulation_user_system_cpu_s','effective_cpu_cores','transactions_per_wall_s','hop_flits_per_wall_s','simulated_us_per_wall_s')
    for case,rs in grouped.items():
        assert len(rs)==3
        for key in ('transactions','actual_hop_flits','sync_events','carry_flits','route_table_rows'):
            assert len({r[key] for r in rs})==1,(case,key,'virtual results changed across repeats')
        row={k:rs[0][k] for k in ('case','group','switches','hosts','devices','processes','links','h2d_paths','transactions','actual_hop_flits','sync_events','carry_flits','max_switch_hops','route_table_rows')}
        for f in fields:
            vals=[r[f] for r in rs];row[f+'_median']=statistics.median(vals);row[f+'_min']=min(vals);row[f+'_max']=max(vals)
        row['repetitions']=len(rs);summary.append(row)
    shared=[];shared_counts=Counter();idle_switches=[]
    for r in read(roots['shared']/'results.json'):
        assert r['verified']
        case=r['case'];folder=roots['shared']/case['id']/'repeat-1'
        audit=read(folder/'topology-shared-audit.json');assert audit['verified']
        snapshot=read(folder/'snapshot.json')
        for node in snapshot['nodes'].values():
            if node['kind']=='switch' and not node['params']['routes']:idle_switches.append(dict(case=case['id'],switch=node['id']))
        devices=[v for v in r['results'].values() if v['kind']=='device' and v['fabric'].get('shared_backing')]
        assert len(devices)==1;dcoh=devices[0]['fabric']['dcoh']
        dirty=sum(v['fabric'].get('bi_dirty_writebacks',0) for v in r['results'].values() if v['kind']=='host')
        assert dcoh['bisnp_sent']==dcoh['birsp_received'] and dcoh['bisnp_sent'] and dirty
        shared_counts.update({k:int(v) for k,v in audit['switch_transfers_by_opcode'].items()})
        shared.append(dict(case=case['id'],switches=case['switches'],rounds=r['rounds'],warmup=r['warmup_rounds'],rtt_ns=r['round_trip_ns'],
            bisnp=dcoh['bisnp_sent'],birsp=dcoh['birsp_received'],host_dirty_writebacks=dirty,verified=True))
    negative=negative_checks()
    result=dict(gem5_sha256=binary,private_correctness_cases=len(coverage),private_trace_transactions=sum(c['requests_checked'] for c in coverage),
        private_carry_flits=sum(c['carry_flits'] for c in coverage),scalability_runs=sum(len(rs) for rs in grouped.values()),
        shared_cpu_cases=len(shared),shared_message_rounds=sum(c['rounds'] for c in shared),negative_checks=negative,
        shared_switch_transfers_by_opcode=dict(shared_counts),empty_route_switches_initialized=idle_switches,
        source_provenance='all start/end source hashes match; common binary and production source hashes match',
        memory='aggregate sampled process PSS; excludes Python orchestrator, OS and cache; RSS double-counts shared mappings',
        interpretation='scaling the simulated fabric on one machine, not parallel strong/weak scaling of one fixed virtual topology')
    write(a.output/'evidence.json',result);write(a.output/'scalability.json',summary);write(a.output/'correctness.json',coverage);write(a.output/'shared.json',shared)
    for name,rows in [('scalability',summary),('correctness',coverage),('shared',shared)]:
        with (a.output/(name+'.csv')).open('w',newline='') as f:
            writer=csv.DictWriter(f,fieldnames=list(rows[0]));writer.writeheader();writer.writerows(rows)
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    import numpy as np
    plt.rcParams.update({'font.size':10,'axes.spines.top':False,'axes.spines.right':False,'savefig.bbox':'tight'})
    def save(fig,name):
        for suffix in ('png','pdf','svg'):fig.savefig(a.figures/f'{name}.{suffix}',dpi=180)
        plt.close(fig)
    def groups(group):return sorted([s for s in summary if s['group']==group],key=lambda s:s['processes'])
    def curve(ax,rs,key,label,**kw):
        x=[r['processes'] for r in rs];med=[r[key+'_median'] for r in rs]
        yerr=[[m-r[key+'_min'] for r,m in zip(rs,med)],[r[key+'_max']-m for r,m in zip(rs,med)]]
        ax.errorbar(x,med,yerr=yerr,marker='o',capsize=3,label=label,**kw)
    fig,axes=plt.subplots(1,2,figsize=(11,4.1))
    for g,label in [('steady-strong','Fixed total work'),('steady-weak','Fixed work/host'),('sync-floor','Minimal traffic + synchronization')]:
        rs=groups(g);curve(axes[0],rs,'simulation_wall_s',label);curve(axes[1],rs,'peak_sum_pss_mib',label)
    for ax in axes:ax.set_xlabel('gem5 processes (hosts + switches + devices)');ax.set_xticks((3,12,27,48))
    axes[0].set_ylabel('Wall seconds / 1ms simulated');axes[1].set_ylabel('Sampled peak aggregate PSS (MiB)')
    axes[0].legend(fontsize=8);axes[0].axvline(32,color='grey',ls='--',alpha=.6);axes[0].text(32.4,2.7,'32 logical CPUs',rotation=90,fontsize=8)
    fig.suptitle('Mesh1/4/9/16: median with min/max over 3 runs; packet tracing disabled')
    fig.tight_layout();save(fig,'mesh-scalability')
    fig,axes=plt.subplots(1,2,figsize=(11,4.1))
    rs=groups('steady-weak')
    curve(axes[0],rs,'startup_wall_s','Instantiate + handshake');curve(axes[0],rs,'simulation_wall_s','Timed simulation')
    curve(axes[0],rs,'total_wall_s','Launch through process exit')
    curve(axes[1],rs,'effective_cpu_cores','CPU seconds / wall second')
    axes[1].axhline(32,color='grey',ls='--',label='32 logical CPUs')
    axes[0].set_ylabel('Wall seconds');axes[1].set_ylabel('Effective utilized logical CPUs')
    for ax in axes:ax.set_xlabel('gem5 processes');ax.set_xticks((3,12,27,48));ax.legend(fontsize=8)
    fig.tight_layout();save(fig,'startup-and-cpu')
    fig,axes=plt.subplots(1,2,figsize=(11,4.1))
    rs=groups('steady-weak')+groups('stress');x=[r['processes'] for r in rs]
    curve(axes[0],rs,'simulation_wall_s','Measured runtime')
    curve(axes[1],rs,'peak_sum_pss_mib','Aggregate PSS')
    curve(axes[1],rs,'peak_sum_rss_mib','Aggregate RSS (shared pages counted repeatedly)')
    for ax in axes:ax.set_xlabel('gem5 processes');ax.set_xticks((3,12,27,48,66));ax.legend(fontsize=8)
    axes[0].set_ylabel('Wall seconds / 1ms simulated');axes[1].set_ylabel('MiB')
    fig.suptitle('66-process point: stress fixture with 16 hosts/25 switches/25 devices; different workload')
    fig.tight_layout();save(fig,'stress-and-memory')
    fig,axes=plt.subplots(2,3,figsize=(12,7))
    import math
    for ax,(kind,n) in zip(axes.flat,[('chain',4),('ring',4),('star',5),('tree',7),('mesh',9),('clique',4)]):
        topo,m=make_topology(kind,n)
        if kind=='mesh':pos={u:(xy[0],-xy[1]) for u,xy in m['coordinates'].items()}
        elif kind=='chain':pos={u:(u,0) for u in range(n)}
        elif kind=='tree':pos={0:(0,2),1:(-1,1),2:(1,1),3:(-1.5,0),4:(-.5,0),5:(.5,0),6:(1.5,0)}
        elif kind=='star':pos={0:(0,0)}|{u:(math.cos(2*math.pi*(u-1)/(n-1)),math.sin(2*math.pi*(u-1)/(n-1))) for u in range(1,n)}
        else:pos={u:(math.cos(2*math.pi*u/n),math.sin(2*math.pi*u/n)) for u in range(n)}
        for u,v in m['edges']:ax.plot([pos[u][0],pos[v][0]],[pos[u][1],pos[v][1]],color='#91a2b0',zorder=1)
        for u,(x,y) in pos.items():
            ax.scatter([x],[y],s=650,color='#e0eff9',edgecolor='#327aa0',zorder=2)
            ax.text(x,y,f'S{u}',ha='center',va='center',zorder=3,fontsize=9)
        ax.set_title(f'{kind}: {n} switches; {m["routing"]}');ax.margins(.25);ax.set_axis_off()
    fig.suptitle('Tested physical graphs: each switch also attaches a host and a Type3 device (not drawn)')
    fig.tight_layout();save(fig,'classic-topologies')
    print(json.dumps(result,indent=2))


if __name__=='__main__':main()
