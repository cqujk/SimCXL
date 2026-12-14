#!/usr/bin/env python3
"""Audit actual fixed-input hardware experiments and render paper figures."""
import argparse
from collections import Counter
import csv
import hashlib
import json
from pathlib import Path
import statistics

REPO = Path(__file__).resolve().parents[1]


def read(path):
    return json.loads(path.read_text())


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def events(folder, node):
    return [json.loads(line) for line in (folder/node/'fabric.jsonl').open()]


def summarize(record, folder):
    c = record['aggregate_phase'][0]
    row = {k:v for k,v in c.items() if k not in ('phase','useful_bytes','makespan_ns','useful_GBps')}
    row['all_hop_flits'] = record['actual_flits_all_hops']
    row['credit_blocked_attempts'] = sum(ch['credit_blocked_attempts']
        for p in record['ports'] for ch in p['channels'])
    row['backend_rejects'] = sum(d['backend_rejects'] or 0 for d in record['resources'].values())
    for phase in ('write','read'):
        aggregate = next(p for p in record['aggregate_phase'] if p['phase'] == phase)
        row[phase+'_ns'] = aggregate['makespan_ns']
        row[phase+'_GBps'] = aggregate['useful_GBps']
        row[phase+'_hop_flits'] = record['phase_wire_accounting']['all_hop_flit_phase_sets'][phase]
    row['read_forward_flits'] = 0
    counts = record['phase_wire_accounting']['per_node_port']
    for node,links in counts.items():
        for link,d in links.items():
            if node in ('hostA','hostB') or (node=='switch1' and link in ('2','3')) or (node=='switch2' and link=='1'):
                row['read_forward_flits'] += d.get('read',0)
    row['read_return_flits'] = row['read_hop_flits'] - row['read_forward_flits']
    row['request_queue'] = c.get('native_request_queue', c['native_queue'])
    row['response_queue'] = c.get('native_response_queue', c['native_queue'])
    row['case_path'] = str(folder)
    return row


def audit_isolation(root):
    keys = ('tick','link','txn','host','address','length','type','spid','dpid','ld_id','opcode','status','coherent','exclusive')
    witnesses = {}
    for policy in ('immediate','wait32'):
        groups = []
        for q in (2,8,64):
            for latency in (30,120):
                groups.append(f'isolated-c128-q{q}-l{latency}-{policy}')
        for req,rsp in ((2,64),(64,2),(8,64),(64,8)):
            groups.append(f'isolated-c128-req{req}-rsp{rsp}-{policy}')
        reference = None
        cases = {}
        for case in groups:
            folder = root/case
            evidence = {}
            m = read(folder/'metrics.json')
            assert sum(ch['credit_blocked_attempts'] for p in m['ports'] for ch in p['channels']) == 0
            for node in ('mem1','mem2'):
                ev = events(folder,node)
                incoming = [{k:e.get(k) for k in keys} for e in ev if e['event']=='wire_recv']
                times = [e['tick'] for e in ev if e['event']=='device_backend_response' and 20000000 <= e['tick'] < 40000000]
                evidence[node] = dict(input_count=len(incoming), input_sha256=digest(incoming),
                    response_gaps_ps=dict(Counter(b-a for a,b in zip(times,times[1:]))),
                    first_read_response_offsets_ps=[t-times[0] for t in times[:20]])
            forward = {}
            for node in ('hostA','hostB','switch1','switch2'):
                ev = events(folder,node)
                fw = [{k:e[k] for k in ('tick','link','slots','carry_in','carry_out','occupied_slots')}
                    for e in ev if e['event']=='flit_tx_start' and
                    (node in ('hostA','hostB') or (node=='switch1' and e['link'] in (2,3)) or (node=='switch2' and e['link']==1))]
                forward[node] = digest(fw)
            signature = dict(device_input={n:d['input_sha256'] for n,d in evidence.items()}, forward_flit=forward)
            if reference is None:
                reference = signature
            assert signature == reference, (case,'input or forward FLIT trace changed')
            cases[case] = dict(signature=signature, devices=evidence)
        witnesses[policy] = dict(same_input_timestamp_header_and_forward_flit_layout=True, zero_credit_blocked_attempts=True, cases=cases)
    return witnesses


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--prefix', default='THLink-flit-hardware-final')
    p.add_argument('--figures', type=Path, default=REPO/'doc/figures/THLink-flit-hardware-20261210')
    a = p.parse_args()
    roots = {label: REPO/f'output/experiments/{a.prefix}-{label}-20261210'
        for label in ('main','isolation','media','cross','n128')}
    a.figures.mkdir(parents=True,exist_ok=True)
    rows = []
    provenance = {}
    expected = dict(main=44,isolation=20,media=9,cross=20,n128=6)
    binaries = set()
    for label,root in roots.items():
        data = read(root/'measurements.json')
        start,end = read(root/'provenance.json'),read(root/'provenance-end.json')
        assert len(data)==expected[label]==end['verified_cases']
        assert start['gem5_sha256']==end['gem5_sha256']
        assert start['source_sha256']==end['source_sha256']
        binaries.add(start['gem5_sha256'])
        for path,h in start['source_sha256'].items():
            assert hashlib.sha256((root/'source-snapshot'/path).read_bytes()).hexdigest()==h
        for record in data:
            assert record['verified'] and record['source_schedule_verified']
            folder = root/record['aggregate_phase'][0]['name']
            rows.append(summarize(record,folder)|dict(matrix=label))
        provenance[label] = dict(verified_cases=len(data), source_and_binary_stable=True, path=str(root))
    assert len(binaries)==1
    # Independent earlier-binary repetition: the subsequent rebuild adds only
    # a pending-limit validation guard; compare observed quantities, not hashes.
    repeat = {}
    oldnames = dict(main='THLink-flit-resources-20261210',isolation='THLink-flit-resources-isolation-20261210',
        media='THLink-flit-resources-media-20261210',cross='THLink-flit-resources-cross-20261210',n128='THLink-flit-resources-n128-20261210')
    for label,oldname in oldnames.items():
        old = {r['aggregate_phase'][0]['name']:r for r in read(REPO/'output/experiments'/oldname/'measurements.json')}
        for row in [r for r in rows if r['matrix']==label]:
            original = summarize(old[row['name']],Path(row['case_path']))
            for key in ('all_hop_flits','read_ns','write_ns','read_hop_flits','write_hop_flits','credit_blocked_attempts','backend_rejects'):
                assert row[key]==original[key], (label,row['name'],key)
        repeat[label] = dict(cases=len(old), metric_repeatability='identical')
    witnesses = audit_isolation(roots['isolation'])
    audit = dict(verified_cases=len(rows), gem5_sha256=next(iter(binaries)),
        provenance=provenance, independent_repetition=repeat, isolation=witnesses,
        units=dict(time='ns', credit='message-class entry', all_hop_flits='256B transfers summed over links; initial included',
            read_hop_flits='read phase only, excluding initial', backend_queue='separate native req/rsp slots; not equal silicon cost'))
    reportroot = REPO/'output/experiments/THLink-flit-hardware-analysis-20261210'
    reportroot.mkdir(parents=True,exist_ok=True)
    (reportroot/'evidence.json').write_text(json.dumps(audit,indent=2,sort_keys=True)+'\n')
    (reportroot/'measurements.json').write_text(json.dumps(rows,indent=2,sort_keys=True)+'\n')
    with (reportroot/'measurements.csv').open('w',newline='') as f:
        w=csv.DictWriter(f,fieldnames=list(dict.fromkeys(k for row in rows for k in row)))
        w.writeheader();w.writerows(rows)
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    import numpy as np
    plt.rcParams.update({'font.size':10,'axes.spines.top':False,'axes.spines.right':False,'savefig.bbox':'tight'})
    def save(fig,name):
        for suffix in ('png','pdf','svg'):
            fig.savefig(a.figures/f'{name}.{suffix}',dpi=180)
        plt.close(fig)
    def get(matrix,name):
        return next(r for r in rows if r['matrix']==matrix and r['name']==name)
    fig,axes=plt.subplots(1,2,figsize=(11,3.9))
    for policy,label in [('legacy','one message/FLIT'),('immediate','immediate'),('wait8','wait8ns'),('wait32','wait32ns')]:
        cs=(2,8,32,64) if policy=='legacy' else (2,4,8,16,32,64)
        rs=[get('main',f'c{c}-q64-l30-b12p8-{policy}') for c in cs]
        for ax,key in zip(axes,('read_ns','all_hop_flits')):
            ax.plot(cs,[r[key] for r in rs],marker='o',label=label)
            ax.set_xscale('log',base=2);ax.set_xticks((2,4,8,16,32,64),labels=(2,4,8,16,32,64));ax.set_xlabel('Link credits per message class')
    axes[0].set_ylabel('Read batch completion (ns)');axes[1].set_ylabel('All-hop FLIT transfers (incl. initial)')
    axes[0].legend(fontsize=8);fig.suptitle('Fixed host admission window: more credits can reduce wire traffic after latency saturates')
    fig.tight_layout();save(fig,'credit-knee')
    fig,axes=plt.subplots(2,2,figsize=(11,7))
    for col,policy in enumerate(('immediate','wait32')):
        for line,key in enumerate(('read_ns','read_hop_flits')):
            grid=[]
            for q in (2,8,16,64):
                group=[]
                for c in (8,16,32,64):
                    matrix='main' if c==32 or q==64 else 'cross'
                    name=f'c{c}-q{q}-l30-b12p8-{policy}' if matrix=='main' else f'cross-c{c}-q{q}-{policy}'
                    group.append(get(matrix,name)[key])
                grid.append(group)
            ax=axes[line,col];im=ax.imshow(grid,origin='lower',aspect='auto',cmap='viridis')
            for iy,vals in enumerate(grid):
                for ix,v in enumerate(vals):ax.text(ix,iy,f'{v:.0f}',ha='center',va='center',color='white' if v<max(map(max,grid))*.6 else 'black')
            ax.set_xticks(range(4),labels=(8,16,32,64));ax.set_yticks(range(4),labels=(2,8,16,64))
            ax.set_xlabel('Link credits/class');ax.set_ylabel('Native req and rsp capacity (each)')
            ax.set_title(f'{policy}: '+('read completion (ns)' if line==0 else 'read-phase all-hop FLITs'))
            fig.colorbar(im,ax=ax,shrink=.8)
    fig.tight_layout();save(fig,'resource-surface')
    fig,axes=plt.subplots(1,2,figsize=(11,3.9))
    names=['req2-rsp64','req64-rsp2','req8-rsp64','req64-rsp8']
    for shift,policy in ((-.18,'immediate'),(.18,'wait32')):
        rs=[get('isolation',f'isolated-c128-{name}-{policy}') for name in names]
        for ax,key in zip(axes,('read_ns','read_return_flits')):
            bars=ax.bar(np.arange(4)+shift,[r[key] for r in rs],width=.35,label=policy)
            ax.bar_label(bars,padding=2,fontsize=8,fmt='%.0f')
    for ax in axes:
        ax.set_xticks(range(4),labels=['Req2 / Rsp64','Req64 / Rsp2','Req8 / Rsp64','Req64 / Rsp8'],rotation=12)
    axes[0].set_ylabel('Read batch completion (ns)');axes[1].set_ylabel('Read-return all-hop FLITs')
    axes[0].legend();fig.suptitle('Request queue and response reservations are not interchangeable (equal entry counts)')
    fig.tight_layout();save(fig,'request-response-budget')
    fig,axes=plt.subplots(2,1,figsize=(11,5.2),sharex=True)
    from matplotlib.patches import Rectangle
    for ax,q in zip(axes,(2,64)):
        folder=roots['isolation']/f'isolated-c128-q{q}-l30-immediate'
        ev=events(folder,'mem2')
        times=[e['tick'] for e in ev if e['event']=='device_backend_response' and e['tick']>=20000000]
        origin=times[0]
        for e in ev:
            if e['event']=='flit_tx_start' and origin <= e['tick'] < origin+300000:
                ax.add_patch(Rectangle(((e['tick']-origin)/1000,0),8,e['occupied_slots'],color='#3d83a6',alpha=.75))
        ts=[(t-origin)/1000 for t in times if t<origin+300000]
        ax.scatter(ts,[-1]*len(ts),marker='|',s=100,color='#cd4c42',label='Backend completion')
        ax.set_ylim(-2,16);ax.set_yticks((0,5,10,15));ax.set_ylabel('Occupied slots');ax.set_title(f'Native queues={q}, immediate TX, no link credit stalls')
    axes[0].legend(loc='upper right');axes[-1].set_xlim(-2,300);axes[-1].set_xlabel('ns from first read completion at remote device; rectangles = 8ns FLIT serialization')
    fig.tight_layout();save(fig,'response-cadence')
    fig,axes=plt.subplots(1,2,figsize=(11,3.9))
    for policy,label in [('legacy','one message/FLIT'),('immediate','immediate'),('wait32','wait32ns')]:
        rs=[get('media',f'media-b{str(b).replace(".","p")}-{policy}') for b in (3.2,12.8,51.2)]
        for ax,key in zip(axes,('read_ns','read_return_flits')):
            ax.plot((3.2,12.8,51.2),[r[key] for r in rs],marker='o',label=label)
            ax.set_xscale('log',base=4);ax.set_xticks((3.2,12.8,51.2),labels=(3.2,12.8,51.2));ax.set_xlabel('Configured media bandwidth (GiB/s)')
    axes[0].set_ylabel('Read batch completion (ns)');axes[1].set_ylabel('Read-return all-hop FLITs')
    axes[0].legend();fig.suptitle('Fixed 30ns media latency, queue=128, credit=128: service cadence changes packetization')
    fig.tight_layout();save(fig,'media-packetization')
    print(json.dumps(dict(verified_cases=len(rows), repeated_cases=sum(x['cases'] for x in repeat.values()), figures=str(a.figures), evidence=str(reportroot)),indent=2))


if __name__=='__main__':
    main()
