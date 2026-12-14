#!/usr/bin/env python3
"""Analyze actual-system timer-placement, RX and controlled locality evidence."""
from collections import Counter, defaultdict, deque
import hashlib
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
EXP = REPO/'output/experiments'


def read(path):
    return json.loads(path.read_text())


def main():
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    import numpy as np
    plt.rcParams.update({'font.size': 10, 'axes.spines.top': False,
        'axes.spines.right': False, 'pdf.fonttype': 42, 'svg.fonttype': 'none'})
    shared_root = EXP/'THLink-flit-insight-20261210'
    shared = {p.parent.parent.name:read(p) for p in shared_root.glob('*/repeat-1/summary.json')}
    assert len(shared) == 38 and all(x['verified'] for x in shared.values())
    localities = {}
    for n in (24,48,96):
        folder = EXP/('THLink-flit-locality-20261210' if n==24 else f'THLink-flit-locality-n{n}-20261210')
        assert read(folder/'provenance-end.json')['schedule_and_address_value_checks']=='PASS'
        localities[n] = {m['aggregate_phase'][0]['name']:m for m in read(folder/'measurements.json')}
        assert len(localities[n]) == (48 if n==24 else 6)
    out = REPO/'doc/figures/THLink-flit-insight-round2-20261210'
    out.mkdir(parents=True,exist_ok=True)
    findings = dict(shared_cases=len(shared), locality_cases=sum(map(len,localities.values())),
        scope='actual gem5/SimBricks; semantic Standard256B, not wire-bit/PHY/hardware calibration')

    def S(name): return shared[name]
    def L(n,gap,offset,order,policy='immediate'):
        return localities[n][f'g{gap}-o{offset}-{order}-{policy}']
    def phase_flits(m,phase):
        d=m['phase_wire_accounting']['all_hop_flit_phase_sets']
        assert not any('+' in p or ',' in p for p in d), 'unexpected mixed phase'
        assert set(d) <= {'initial','read','write'}
        return d[phase]
    def duration(m,phase='read'):
        return next(r['makespan_ns'] for r in m['aggregate_phase'] if r['phase']==phase)
    def save(fig,name):
        for ext in ('png','pdf','svg'):
            fig.savefig(out/f'{name}.{ext}',dpi=180,bbox_inches='tight')
        plt.close(fig)

    labels = [('immediate','Immediate','#267c8a'), ('all32','All nodes: 32 ns','#bb4b4d'),
        ('hosts32','Hosts: 32 ns','#486fb1'), ('first-switch32','First switch: 32 ns','#ba8a3d'),
        ('device32','Device: 32 ns','#82749c'),
        ('distributed-budget32','Distributed total 32 ns','#548d56')]
    fig,axes=plt.subplots(1,2,figsize=(12.7,5.5))
    fig.subplots_adjust(left=.085,right=.97,bottom=.22,top=.79,wspace=.3)
    fig.suptitle('Where aggregation waits matters as much as the timeout',fontsize=16,fontweight='bold',y=.98)
    fig.text(.5,.91,'Actual gem5 CPU / Classic WB / DCOH; 64 measured rounds, 64 B shared messages; responses-first RX',ha='center',fontsize=10)
    offsets={'immediate':(6,7),'all32':(6,7),'hosts32':(6,-18),'first-switch32':(6,7),
             'device32':(-87,7),'distributed-budget32':(6,7)}
    for pattern,label,color in labels:
        r=S('budget-far-'+pattern)
        x,y=r['actual_flits_per_round'],r['round_trip_ns']
        axes[0].scatter(x,y,s=80,color=color,zorder=3)
        axes[0].annotate(label,(x,y),xytext=offsets[pattern],textcoords='offset points',fontsize=8.5)
    axes[0].set(title='A. Far shared device: per-node deadlines',xlabel='Actual hop-FLITs / application round',ylabel='Application RTT (ns)',xlim=(77,87),ylim=(3150,6200))
    coefficients=[]
    for loc,color in [('near','#6b9b74'),('far','#486fb1')]:
        base=S('budget-'+loc+'-immediate')['round_trip_ns']
        pats=['hosts32','first-switch32','device32']
        coef=[(S('budget-'+loc+'-'+p)['round_trip_ns']-base)/32 for p in pats]
        axes[1].bar([i+(-.17 if loc=='near' else .17) for i in range(3)],coef,width=.32,label=loc,color=color)
        coefficients.append(dict(placement=loc,timer_locations=pats,measured_delta_rtt_per_ns_timeout=coef))
    axes[1].set(title='B. RTT sensitivity to one local timer',ylabel='Added RTT / added local timeout (ns/ns)',xticks=[0,1,2],xticklabels=['Both hosts','First switch','Target device'],ylim=(0,30))
    axes[1].legend(frameon=False)
    for ax in axes: ax.grid(axis='y',alpha=.2);ax.set_axisbelow(True)
    fig.text(.5,.035,'Each label changes only the stated timers. Distributed budget: 8 ns at each of four far-path stages.\n'
        'The measured coefficients are workload-specific, not THLink protocol constants. FLITs include all hops/directions in the producer ROI.\n'
        'No BIConflict in this placement experiment; finite deterministic samples, not hardware confidence intervals.',ha='center',fontsize=8)
    save(fig,'timer-placement')
    findings['timer_coefficients']=coefficients

    # Verify per-link equality, not just an equal aggregate across links.
    def roi_port_counts(name):
        r=S(name);host=r['results']['hostA'];a,b=host['roi_begin']['tick'],host['roi_end']['tick']
        counts=Counter()
        for p in (shared_root/name/'repeat-1').glob('*/fabric.jsonl'):
            for line in p.open():
                e=json.loads(line)
                if e['event']=='flit_send' and a<=e['tick']<=b:
                    counts[f'{p.parent.name}:{e["link"]}']+=1
        return dict(counts)
    def roi_slot_stream_hashes(name):
        r=S(name);host=r['results']['hostA'];a,b=host['roi_begin']['tick'],host['roi_end']['tick']
        digest={}
        for p in (shared_root/name/'repeat-1').glob('*/fabric.jsonl'):
            for line in p.open():
                e=json.loads(line)
                if e['event']=='flit_send' and a<=e['tick']<=b:
                    key=f'{p.parent.name}:{e["link"]}'
                    digest.setdefault(key,hashlib.sha256()).update(
                        json.dumps(e['slots'],sort_keys=True,separators=(',',':')).encode()+b'\n')
        return {k:h.hexdigest() for k,h in digest.items()}
    all_ports=roi_port_counts('budget-far-all32')
    host_ports=roi_port_counts('budget-far-hosts32')
    assert all_ports==host_ports
    all_stream=roi_slot_stream_hashes('budget-far-all32')
    assert all_stream==roi_slot_stream_hashes('budget-far-hosts32')
    findings['same_wire_different_wait']=dict(all32_rtt_ns=S('budget-far-all32')['round_trip_ns'],
        hosts32_rtt_ns=S('budget-far-hosts32')['round_trip_ns'],
        hop_flits_per_round=S('budget-far-all32')['actual_flits_per_round'],
        every_direction_roi_flit_counts_identical=all_ports,
        every_direction_ordered_slot_header_hashes_identical=all_stream,
        rtt_reduction_fraction=1-S('budget-far-hosts32')['round_trip_ns']/S('budget-far-all32')['round_trip_ns'])
    findings['same_path_budget32']=[dict(pattern=p,rtt_ns=S('budget-far-'+p)['round_trip_ns'],
        hop_flits=S('budget-far-'+p)['actual_flits_per_round'])
        for p in ('hosts32','device32','endpoints-budget32','interior-budget32','distributed-budget32')]
    # Identify where the actual message aggregation occurs. Incoming raw
    # slots are never assigned an added identity; these are TX header traces.
    source_pairs={}
    for name in ('budget-far-immediate','budget-far-hosts32'):
        r=S(name);host=r['results']['hostA'];begin,end=host['roi_begin']['tick'],host['roi_end']['tick']
        patterns=Counter();gaps=Counter()
        for node in ('hostA','hostB'):
            queue=defaultdict(deque)
            for line in (shared_root/name/'repeat-1'/node/'fabric.jsonl').open():
                e=json.loads(line)
                if e['event']=='pack_enqueue':queue[(e['link'],e['channel'])].append(e)
                elif e['event']=='flit_tx_start':
                    heads=[]
                    for slot in e['slots']:
                        for m in slot['messages']:
                            en=queue[(e['link'],m['channel'])].popleft()
                            assert (en['txn'],en['opcode'])==(m['tag'],m['opcode'])
                            heads.append((m,en))
                    if begin<=e['tick']<=end:
                        pattern=tuple(m['channel'] for m,en in heads)
                        patterns[str(pattern)]+=1
                        if pattern==(5,0):
                            gaps[str((heads[1][1]['tick']-heads[0][1]['tick'])/1000)]+=1
        source_pairs[name]=dict(header_channel_patterns=dict(patterns),
            BIRsp_to_Req_enqueue_gap_ns=dict(gaps))
    findings['source_class_pairing']=source_pairs

    fig,ax=plt.subplots(2,2,figsize=(12.7,8.5))
    fig.subplots_adjust(left=.085,right=.96,bottom=.14,top=.85,hspace=.48,wspace=.3)
    fig.suptitle('Destination locality has no uniform FLIT benefit',fontsize=16,fontweight='bold',y=.98)
    fig.text(.5,.93,'Actual six-process gem5 fabric; fixed issue schedules, identical address/value sets; zero request retries',ha='center',fontsize=10)
    a,b=L(24,0,0,'alternating'),L(24,0,0,'grouped')
    def write_port(m,node,port):
        return m['phase_wire_accounting']['per_node_port'][node][str(port)].get('write',0)
    # Return and forward subsets are separate, explicitly not stacked.
    flows=[]
    for m in (a,b):
        flows.append([write_port(m,'switch1',3)+write_port(m,'switch2',1),
            write_port(m,'switch1',0)+write_port(m,'switch1',1),phase_flits(m,'write')])
    for i,(values,label,color) in enumerate(zip(flows,['Alternating','Grouped'],['#267c8a','#bb8050'])):
        ax[0,0].bar([k+(i-.5)*.32 for k in range(3)],values,width=.31,label=label,color=color)
        for k,v in enumerate(values):ax[0,0].text(k+(i-.5)*.32,v+2,str(v),ha='center',fontsize=9)
    ax[0,0].set(title='A. Local savings can be lost on the return path',ylabel='Actual write-phase FLIT transmissions',xticks=[0,1,2],xticklabels=['Two forward\nremote segments','Last-switch\nresponses to hosts','All-hop\nwrite total'],ylim=(0,145))
    ax[0,0].legend(frameon=False)
    heat=[]
    for gap in (0,4000,16000):
        heat.append([L(24,gap,o,'grouped')['actual_flits_all_hops']-
                     L(24,gap,o,'alternating')['actual_flits_all_hops'] for o in (0,48000)])
    image=ax[0,1].imshow(heat,cmap='RdBu_r',vmin=-60,vmax=60,aspect='auto')
    for i,row in enumerate(heat):
        for j,v in enumerate(row):ax[0,1].text(j,i,f'{v:+d}',ha='center',va='center',fontsize=14,color='white' if abs(v)>32 else 'black')
    ax[0,1].set(title='B. Grouped minus alternating: hop-FLITs',xticks=[0,1],xticklabels=['Synchronous','Host B +48 ns'],yticks=[0,1,2],yticklabels=['Burst','4 ns gap','16 ns gap'])
    fig.colorbar(image,ax=ax[0,1],fraction=.05,pad=.03,label='Positive: grouping uses more FLITs')
    for policy,color in [('immediate','#267c8a'),('wait8','#bc9446'),('wait32','#775f9f')]:
        values=[L(24,gap,0,'grouped',policy)['actual_flits_all_hops']-
                L(24,gap,0,'alternating',policy)['actual_flits_all_hops'] for gap in (0,4000,16000)]
        ax[1,0].plot([0,4,16],values,marker='o',label=policy,color=color)
    ax[1,0].axhline(0,color='#777777',linewidth=.8)
    ax[1,0].set(title='C. Packing policy changes the locality ranking',xlabel='Per-host issue gap (ns), synchronous hosts',ylabel='Grouped minus alternating: hop-FLITs',xticks=[0,4,16])
    ax[1,0].legend(frameon=False,ncols=3,fontsize=8)
    repeats=[]
    for n in (24,48,96):
        aa,bb=L(n,0,0,'alternating'),L(n,0,0,'grouped')
        repeats.append(dict(n=n,alternating=aa['actual_flits_all_hops'],grouped=bb['actual_flits_all_hops'],
            alternating_read_ns=duration(aa),grouped_read_ns=duration(bb)))
    for label,key,color in [('Alternating','alternating','#267c8a'),('Grouped','grouped','#bb8050')]:
        ax[1,1].plot([r['n'] for r in repeats],[r[key] for r in repeats],marker='o',label=label,color=color)
    ax[1,1].set(title='D. Synchronous-burst counterexample persists',xlabel='Operations per host in each phase',ylabel='Actual hop-FLITs (initial + write + read)',xticks=[24,48,96])
    ax[1,1].legend(frameon=False)
    for panel in [ax[0,0],ax[1,0],ax[1,1]]:panel.grid(axis='y',alpha=.2);panel.set_axisbelow(True)
    fig.text(.5,.025,'A/B/C: N24, depth32/class. D: N24/48/96 with depth32/64/128; each accepts the identical intended schedule.\n'
        'Two private hosts, two devices, fixed SimpleMemory30 ns; read phase starts at 6 us after writes drain.\n'
        'Panels A/B/C describe separate accounting views, not additive categories. Header/slot trace, DATA and credit/drain checks pass.',ha='center',fontsize=8.1)
    save(fig,'locality-is-not-monotonic')
    findings['local_link_vs_fabric']=dict(alternating=flows[0],grouped=flows[1],
        categories=['remote_forward_segments','responses_to_hosts','write_all_hops'])
    findings['locality_phase_interaction']=dict(gaps_ps=[0,4000,16000],host_offsets_ps=[0,48000],grouped_minus_alternating=heat)
    findings['longer_burst_checks']=repeats
    findings['locality_fewer_flits_slower']=[]
    for n in (24,48,96):
        aa,bb=L(n,4000,48000,'alternating'),L(n,4000,48000,'grouped')
        findings['locality_fewer_flits_slower'].append(dict(n=n,
            alternating_flits=aa['actual_flits_all_hops'],grouped_flits=bb['actual_flits_all_hops'],
            alternating_read_ns=duration(aa),grouped_read_ns=duration(bb),
            flit_reduction_fraction=1-bb['actual_flits_all_hops']/aa['actual_flits_all_hops']))

    rx=[]
    for loc in ('near','far'):
        for payload in (8,64,256):
            slot=S(f'rx-{loc}-p{payload}-slot-order-fifo')
            response=S(f'budget-{loc}-immediate' if payload==64 else
                       f'rx-{loc}-p{payload}-responses-first-fifo')
            counts=Counter()
            folder=shared_root/slot['case']['id']/'repeat-1'
            host=slot['results']['hostA'];start,end=host['roi_begin']['tick'],host['roi_end']['tick']
            shared_base=0x110000000
            for name in ('hostA','hostB'):
                for line in (folder/name/'fabric.jsonl').open():
                    e=json.loads(line)
                    if start<=e['tick']<=end and e['event']=='pack_enqueue' and e.get('opcode')==10:
                        counts[str(e['address']-shared_base)]+=1
            assert set(counts)=={'0','64'}
            rx.append(dict(placement=loc,payload_bytes=payload,
                added_rtt_ns=slot['round_trip_ns']-response['round_trip_ns'],
                late_conflicts_per_round=slot['counters']['host_bi_late']/64,
                conflict_address_offsets=counts,bi_per_round=slot['bi_per_message']))
    findings['control_line_conflict_tax']=rx
    fig,axes=plt.subplots(1,2,figsize=(12,4.7))
    fig.subplots_adjust(left=.085,right=.98,bottom=.22,top=.78,wspace=.28)
    fig.suptitle('A control-line conflict cost need not scale with payload',fontsize=15,fontweight='bold',y=.98)
    for loc,color in [('near','#6b9b74'),('far','#486fb1')]:
        rows=[r for r in rx if r['placement']==loc]
        axes[0].plot([8,64,256],[r['added_rtt_ns'] for r in rows],marker='o',label=loc,color=color)
        axes[1].plot([8,64,256],[r['late_conflicts_per_round'] for r in rows],marker='o',label=loc,color=color)
    axes[0].set(title='Same input and FIFO0; only host RX dispatch changes',xlabel='Payload bytes',ylabel='Slot-order minus responses-first RTT (ns)',ylim=(0,300))
    axes[1].set(title='BIConflict addresses: sequence and acknowledgement',xlabel='Payload bytes',ylabel='Late BIConflict / application round',ylim=(0,3))
    for ax in axes:ax.set_xticks([8,64,256]);ax.legend(frameon=False);ax.grid(alpha=.2)
    fig.text(.5,.035,'64 measured rounds/case; all conflicts at shared-base+0/+64, no payload-line conflicts in these runs.\n'
        'Cacheable shared reads conservatively request exclusive. This is a dispatch-sensitive microarchitecture result, not a THLink constant.',ha='center',fontsize=8.2)
    save(fig,'control-line-conflict-tax')

    scan_root=EXP/'THLink-flit-readiness-scan-20261210'
    scan={p.parent.parent.name:read(p) for p in scan_root.glob('*/repeat-1/summary.json')}
    assert len(scan)==18 and all(r['verified'] for r in scan.values())
    long_root=EXP/'THLink-flit-readiness-scan-long-20261210'
    long={p.parent.parent.name:read(p) for p in long_root.glob('*/repeat-1/summary.json')}
    assert len(long)==2 and all(r['verified'] for r in long.values())
    fig,axes=plt.subplots(1,2,figsize=(12.5,5.1))
    fig.subplots_adjust(left=.085,right=.98,bottom=.22,top=.8,wspace=.26)
    fig.suptitle('A longer coalescing deadline can transmit more FLITs',fontsize=16,fontweight='bold',y=.98)
    for clock,color in [('1GHz','#267c8a'),('2GHz','#bb8050')]:
        rows=sorted((r for r in scan.values() if r['case']['host_clock']==clock),key=lambda r:r['case']['local_timeout_ns'])
        times=[r['case']['local_timeout_ns'] for r in rows]
        axes[0].plot(times,[r['actual_flits_per_round'] for r in rows],marker='o',color=color,label=clock,markersize=4)
        base=rows[0]['round_trip_ns']
        axes[1].plot(times,[r['round_trip_ns']-base for r in rows],marker='o',color=color,label=clock,markersize=4)
    axes[0].annotate('20 → 21 ns:\n78.09 → 81.09 FLITs',xy=(21,81.09375),xytext=(5,82.5),
        arrowprops=dict(arrowstyle='->',color='#555555'),fontsize=9)
    axes[0].set(title='A. Closed-loop pairing depends on CPU readiness',xlabel='Host-only coalescing deadline (ns)',ylabel='Actual hop-FLITs / application round',ylim=(77,86))
    axes[1].set(title='B. RTT still increases across these points',xlabel='Host-only coalescing deadline (ns)',ylabel='Added RTT over same-clock immediate (ns)')
    for ax in axes:ax.legend(frameon=False);ax.grid(alpha=.22);ax.set_axisbelow(True)
    fig.text(.5,.035,'64 measured rounds, 64 B message, far shared device; switch/device deadlines zero; responses-first RX and no BIConflict.\n'
        '1 GHz 20/21 ns pair also verified over 256 rounds. Lines connect sampled settings; transition locations are model/workload specific.\n'
        'Clock changes CPU/cache timing together. This demonstrates feedback sensitivity, not a universal hardware resonance.',ha='center',fontsize=8)
    save(fig,'longer-wait-more-flits')
    pair_a=scan['timer-1GHz-t20'];pair_b=scan['timer-1GHz-t21']
    findings['timer_scan']=dict(verified_cases=len(scan),long_cases=len(long),
        measurements=[dict(id=k,clock=r['case']['host_clock'],timeout_ns=r['case']['local_timeout_ns'],
            rtt_ns=r['round_trip_ns'],flits_per_round=r['actual_flits_per_round']) for k,r in scan.items()],
        nonmonotonic_pair_64=[dict(timeout_ns=r['case']['local_timeout_ns'],
            flits_per_round=r['actual_flits_per_round'],rtt_ns=r['round_trip_ns']) for r in (pair_a,pair_b)],
        long_256=[dict(id=k,flits_per_round=r['actual_flits_per_round'],rtt_ns=r['round_trip_ns']) for k,r in long.items()])
    pairing={}
    for name in ('timer-1GHz-t20','timer-1GHz-t21'):
        r=scan[name];host=r['results']['hostA'];a,b=host['roi_begin']['tick'],host['roi_end']['tick']
        patterns=Counter();next_req=Counter()
        from bisect import bisect_left
        for node in ('hostA','hostB'):
            events=[json.loads(line) for line in (scan_root/name/'repeat-1'/node/'fabric.jsonl').open()]
            enqueue=[e for e in events if e['event']=='pack_enqueue']
            req=[e['tick'] for e in enqueue if e['channel']==0]
            for e in enqueue:
                if e['channel']==5 and a<=e['tick']<=b:
                    i=bisect_left(req,e['tick'])
                    if i<len(req) and req[i]<=b:
                        delta=(req[i]-e['tick'])/1000
                        if delta<100:next_req[f'{node}:{delta}']+=1
            for e in events:
                if e['event']=='flit_send' and a<=e['tick']<=b:
                    patterns[str(tuple(m['channel'] for s in e['slots'] for m in s['messages']))]+=1
        pairing[name]=dict(source_header_patterns=dict(patterns),
            BIRsp_to_next_Req_gap_below_100ns=dict(next_req))
    findings['timer_scan_pairing_mechanism']=pairing

    sources=[shared_root/'summary.json',shared_root/'provenance-end.json']
    sources.extend([scan_root/'summary.json',scan_root/'provenance-end.json',
        long_root/'summary.json',long_root/'provenance-end.json'])
    for n in (24,48,96):
        folder=EXP/('THLink-flit-locality-20261210' if n==24 else f'THLink-flit-locality-n{n}-20261210')
        sources.extend([folder/'measurements.json',folder/'provenance-end.json'])
    findings['source_sha256']={str(p.relative_to(REPO)):hashlib.sha256(p.read_bytes()).hexdigest() for p in sources}
    findings['figures']=[str(p.relative_to(REPO)) for p in out.glob('*.png')]
    findings['negative_controls']='legacy locality changes latency too; simple traffic distribution effects are not attributed solely to FLIT packing'
    (shared_root/'insight-analysis.json').write_text(json.dumps(findings,indent=2)+'\n')
    print(json.dumps(findings,indent=2))


if __name__=='__main__':
    main()
