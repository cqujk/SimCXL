#!/usr/bin/env python3
"""Actual Classic WB CPUs and DCOH BI over cyclic PBR graph topologies."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

import run_THLink_flit_system_experiments as system
from run_THLink_topology_experiments import write, sha, archive_sources, SOURCE_FILES
sys.path.insert(0,str(system.REPO/'configs/simbricks'))
from THLink_topology_factory import make_topology
from run_THLink_topology_experiments import oracle_path


def audit_shared(folder,snapshot):
    from collections import Counter
    checked=Counter();port_coverage=Counter()
    fields=('link','txn','opcode','format','spid','dpid','ld_id','address','length','status','coherent','exclusive','bi_id','bi_tag')
    for name,node in snapshot['nodes'].items():
        if node['kind']!='switch':continue
        ports=node['ports'];expected=Counter();observed=Counter()
        for line in (folder/name/'fabric.jsonl').open():
            e=json.loads(line)
            if e['event']=='wire_recv':
                t={k:e[k] for k in fields};source=ports[t['link']]
                if source['kind']=='host':
                    t.update(format=2,spid=source['pid'],ld_id=0)
                    if t['opcode']==6:
                        t['dpid']=t['bi_id'];t['bi_id']=0
                    else:
                        match=[d.split(',') for d in node['params']['decoders']]
                        target=[int(d[3]) for d in match if int(d[0])==source['pid'] and int(d[1])<=t['address']<int(d[1])+int(d[2])]
                        assert len(target)==1;t['dpid']=target[0]
                elif source['kind']=='mld':
                    ld=t['bi_id'] if t['opcode']==5 else t['ld_id']
                    mappings=[list(map(int,d.split(','))) for d in node['params']['ld_mappings']]
                    matches=[d[1] for d in mappings if d[0]==t['link'] and d[2]==ld]
                    assert len(matches)==1
                    t.update(format=2,dpid=matches[0],spid=source['pid'] if t['opcode']==5 else 0,ld_id=0,bi_id=0)
                routes=[list(map(int,row.split(','))) for row in node['params']['routes']]
                outputs=[row[2] for row in routes if row[0]==t['link'] and row[1]==t['dpid']]
                assert len(outputs)==1
                target=ports[outputs[0]];t['link']=outputs[0]
                if target['kind']=='host':
                    if t['opcode']==5:t['bi_id']=t['spid']
                    t.update(format=0,spid=0,dpid=0,ld_id=0)
                elif target['kind']=='mld':
                    mappings=[list(map(int,d.split(','))) for d in node['params']['ld_mappings']]
                    ld=[d[2] for d in mappings if d[0]==outputs[0] and d[1]==t['spid']]
                    assert len(ld)==1
                    if t['opcode']==6:t.update(bi_id=ld[0],ld_id=0)
                    else:t['ld_id']=ld[0]
                    t.update(format=1,spid=0,dpid=0)
                expected[tuple(t[k] for k in fields)]+=1
            elif e['event']=='wire_send':
                observed[tuple(e[k] for k in fields)]+=1
                checked[e['opcode']]+=1;port_coverage[(name,e['link'])]+=1
        assert expected==observed,(name,'shared BI/response/forward rewrite mismatch')
    assert checked[5] and checked[6] and checked[1]
    return dict(verified=True,method='per-message ingress -> four-table lookup -> HBR/PBR/LD/BI-ID rewrite -> observed egress multiset',
        switch_transfers_by_opcode=dict(checked),active_switch_outputs=len(port_coverage),
        dirty_data_separate_from_birsp=True)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--gem5',type=Path,default=system.REPO/'build/X86/gem5.opt')
    p.add_argument('--timeout',type=float,default=240)
    p.add_argument('--rounds',type=int,default=16)
    p.add_argument('--warmup',type=int,default=4)
    p.add_argument('--max-ticks',type=int,default=20000000000)
    p.add_argument('--native-media',default='simple',choices=('simple','ddr'))
    a=p.parse_args();a.output=a.output.resolve();a.gem5=a.gem5.resolve()
    a.output.mkdir(parents=True,exist_ok=False)
    binary=a.output/'workload'
    subprocess.run(['cc','-O2','-Wall','-Wextra','-Werror','-static',str(system.REPO/'tests/THLink_tests/THLink_flit_shared_experiment.c'),'-o',str(binary)],check=True)
    files=set(SOURCE_FILES)|{'scripts/run_THLink_topology_shared_experiments.py',
        'configs/simbricks/THLink_topology_factory.py','configs/simbricks/THLink_native_backend.py',
        'src/simbricks/THLink_test.cc','src/simbricks/THLink_test.hh','src/simbricks/THLinkFabricTest.py'}
    hashes=archive_sources(a.output,sorted(files));bhash=sha(a.gem5)
    cases=[]
    for kind,n in [('ring',4),('tree',7),('mesh',4),('mesh',9)]:
        for depth,timeout in ((1,0),(8,32000)):
            cases.append(dict(id=f'shared-{kind}{n}-c{depth}-t{timeout//1000}',group='topology-shared',kind=kind,switches=n,
                payload=64,padded=1,queue_depth=depth,link_ps=10000,route_ps=10000,
                placement='far',background_lines=0,mode='packed',timeout_ps=timeout,
                policy='fifo',rx_dispatch='responses-first'))
    write(a.output/'provenance.json',dict(cases=cases,gem5_sha256=bhash,source_sha256=hashes,rounds=a.rounds,warmup=a.warmup,
        scope='two actual Classic WB CPUs, private+shared memory, different HPA aliases, static cyclic PBR graph; no Ruby/no simultaneous S replicas'))
    records=[]
    for c in cases:
        source,manifest=make_topology(c['kind'],c['switches'],2,2,shared=True,different_hpa=True)
        topology=a.output/(c['id']+'-topology.json');write(topology,source);a.topology=topology
        r=system.trial(a,c,1,binary,a.output)
        write(a.output/c['id']/'graph.json',manifest)
        records.append(r);write(a.output/'results.json',records)
        print(json.dumps(dict(case=c['id'],verified=r['verified'],error=r.get('error'),rtt=r.get('round_trip_ns'))),flush=True)
        if not r['verified']:raise RuntimeError(c['id'])
        folder=a.output/c['id']/'repeat-1'
        audit=audit_shared(folder,json.loads((folder/'snapshot.json').read_text()))
        write(folder/'topology-shared-audit.json',audit)
        assert sha(a.gem5)==bhash and all(sha(system.REPO/n)==h for n,h in hashes.items())
    write(a.output/'provenance-end.json',dict(verified_runs=len(records),gem5_sha256=sha(a.gem5),source_sha256={n:sha(system.REPO/n) for n in hashes}))


if __name__=='__main__':main()
