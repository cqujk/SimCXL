#!/usr/bin/env python3
"""Run the actual C++ semantic slot codec in a saturated fixed-backlog bench.

No gem5 scheduling/CPU/network/DCOH claims. Credits and cross-message
dependency readiness are assumed. All arrival times are zero; reported waiting
is in emitted-FLIT indices, not cycle-calibrated end-to-end latency.
"""
import argparse
import csv
import hashlib
import json
import subprocess
import time
from collections import defaultdict
from pathlib import Path

REPO=Path(__file__).resolve().parents[1]


def sha(path): return hashlib.sha256(path.read_bytes()).hexdigest()


def selected_rows(rows):
    settings=[('BI-reply-dense','PBR','grouped',True,5),
              ('balanced-upstream','PBR','alternating',False,4),
              ('write-heavy','HBR','alternating',False,5),
              ('data-heavy','PBR','grouped',False,4)]
    selected=[]
    for profile,fmt,order,partial,control in settings:
        group=[r for r in rows if r['profile']==profile and r['format']==fmt and
               r['order']==order and r['half_RwD_partial']==partial]
        assert len(group)==3
        selected.append((group,control))
    return selected


def plot(output,rows):
    try:
        import matplotlib
        matplotlib.use('Agg')
        import matplotlib.pyplot as plt
    except ImportError:
        return []
    fig,axes=plt.subplots(1,2,figsize=(12.8,5.8))
    fig.subplots_adjust(left=.07,right=.985,bottom=.23,top=.78,wspace=.25)
    fig.suptitle('Same frozen backlog, different legal packing policies',fontsize=15,fontweight='bold',y=.975)
    fig.text(.5,.91,'Actual C++ production semantic slot codec — standalone, NOT gem5/network',ha='center',fontsize=10)
    labels=['BI replies\nPBR grouped\nhalf RwD partial','Balanced return\nPBR alternating',
            'Write heavy\nHBR alternating','Data heavy\nPBR grouped']
    colors=['#48789a','#258b80','#c27b3c']
    selected=selected_rows(rows)
    for pi,policy in enumerate(('fifo','slot-aware','critical')):
        flits=[];wait=[]
        for group,c in selected:
            r=next(r for r in group if r['policy']==policy)
            flits.append(r['flits'])
            control=r['classes'][c]
            wait.append(control['sum_first_header_flit']/control['messages'])
        for ax,values in ((axes[0],flits),(axes[1],wait)):
            ax.bar([i+(pi-1)*.25 for i in range(4)],values,width=.24,color=colors[pi],label=policy)
            for i,v in enumerate(values):
                ax.text(i+(pi-1)*.25,v+.8,f'{v:g}' if ax==axes[0] else f'{v:.1f}',
                        ha='center',va='bottom',fontsize=7.8)
    axes[0].set(title='A. Policy ranking changes with the class mix',ylabel='Transmitted 256 B FLITs',ylim=(0,155))
    axes[1].set(title='B. Control-message admission also changes',ylabel='Mean first-header FLIT index (0-based)',ylim=(0,140))
    for ax in axes:
        ax.set_xticks(range(4),labels,fontsize=8)
        ax.legend(loc='upper left',fontsize=8,ncol=3,frameon=False)
        ax.spines[['top','right']].set_visible(False)
        ax.set_axisbelow(True);ax.grid(axis='y',alpha=.2)
    fig.text(.5,.035,'512 messages all ready initially; 15 slots/FLIT, CKID=0, no EMD; unlimited credits. B: BIRsp for columns 1/3, BISnp for 2/4.\n'
             'Class FIFO, message fields, DATA/BE and complete drain verified. No closed-loop transaction dependencies, CPU, switch, backend or calibrated cycles.',
             ha='center',fontsize=8)
    result=[]
    for suffix in ('png','pdf','svg'):
        path=output/f'policy-ranking.{suffix}';fig.savefig(path,dpi=180,bbox_inches='tight');result.append(str(path))
    plt.close(fig)
    return result


def write_readme(output,rows,findings):
    lines=['# Production semantic codec: fixed-backlog policy experiment','',
        '**Standalone C++ production Packer/Decoder, not a gem5 network experiment.**', '',
        'Each case supplies the same frozen 512-message queue at FLIT index0. Credits and cross-message dependency readiness are assumed. '
        'M2S Req/RwD/BIRsp and S2M DRS/NDR/BISnp are tested separately, in HBR and PBR, at CKID0 without EMD. '
        'Ordering is preserved within each class; all fields, DATA, BE, counts and receive drain are checked.', '',
        f"Executed {findings['cases']} cases / {findings['same_trace_comparisons']} comparisons to FIFO: "
        f"{findings['flit_count_better']} fewer FLITs, {findings['flit_count_worse']} more, {findings['flit_count_identical']} equal.", '',
        '| Profile / format / order / partial | FIFO FLITs | Slot-aware FLITs | Critical FLITs |',
        '| --- | ---: | ---: | ---: |']
    for group,_ in selected_rows(rows):
        first=group[0];by={r['policy']:r for r in group}
        lines.append(f"| {first['profile']} / {first['format']} / {first['order']} / {first['half_RwD_partial']} | "
                     f"{by['fifo']['flits']} | {by['slot-aware']['flits']} | {by['critical']['flits']} |")
    lines+=['','The named `slot-aware` policy is a particular bounded-wait heuristic, not the optimal legal packer. '
        'It can help downstream BI-reply-dense traffic but hurt balanced upstream traffic. In the latter PBR/alternating case, '
        'FIFO leaves only6 empty slots (69FLIT), whereas the heuristic leaves306 (89FLIT). '
        'Preferring DRS/NDR can postpone BISnp and leave a control-heavy tail constrained by rolling message-rate limits.', '',
        'Equal FLIT counts do not imply equal arbitration delay: the write-heavy HBR/alternating case sends136FLIT under all policies, '
        'but mean BIRsp first-header indices are6.156(FIFO),2.375(slot-aware),2.813(critical). '
        'Indices are not calibrated cycles or application latency.', '',
        'This bench tests saturated readiness; it does not assert that every synthetic request and response can exist simultaneously '
        'in a particular closed-loop workload. Real BI dependencies, finite credits, cache state and network arrival phases may reduce or reverse gains. '
        'The current engine also omits optional HBR G6 BISnp+NDR mixed packing, so this is not a complete optimal-packing study.', '',
        'Files: results.json (full per-class counters), summary.json/csv, classes.json/csv, comparisons.json/csv, findings.json, provenance.json; '
        'optional policy-ranking.png/pdf/svg. Source/compiler/binary hashes and exact commands are recorded.', '',
        'Reproduce: `python3 scripts/run_THLink_flit_policy_experiments.py`; use a Python with matplotlib to export figures.','']
    (output/'README.md').write_text('\n'.join(lines))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,default=REPO/'output/experiments/THLink-flit-policy-20261210')
    args=parser.parse_args();args.output.mkdir(parents=True,exist_ok=True)
    sources=[REPO/'tests/simbricks/THLink_flit_policy_bench.cc',
             REPO/'src/simbricks/THLink_flit_engine.hh',
             REPO/'src/simbricks/THLink_pbr_protocol.hh',Path(__file__).resolve()]
    start_hash={str(p.relative_to(REPO)):sha(p) for p in sources}
    binary=args.output/'THLink_flit_policy_bench'
    command=['g++','-std=c++17','-O2','-Wall','-Wextra','-Werror','-I',str(REPO/'src'),str(sources[0]),'-o',str(binary)]
    subprocess.run(command,check=True,cwd=REPO)
    begun=time.monotonic()
    completed=subprocess.run([str(binary)],check=True,text=True,capture_output=True,cwd=REPO)
    rows=[json.loads(line) for line in completed.stdout.splitlines()]
    assert len(rows)==216 and all(r['messages']==512 for r in rows)
    assert all(r['occupied_slots']+r['empty_slots']==15*r['flits'] for r in rows)
    assert all(r['wire_bytes']==256*r['flits'] for r in rows)
    grouped=defaultdict(list)
    for r in rows:
        grouped[tuple(r[k] for k in ('profile','direction','format','order','half_RwD_partial'))].append(r)
    comparisons=[]
    for key,group in grouped.items():
        assert len(group)==3
        by={r['policy']:r for r in group}
        fifo=by['fifo']
        for policy in ('slot-aware','critical'):
            r=by[policy]
            comparisons.append({**dict(zip(('profile','direction','format','order','half_RwD_partial'),key)),
                'policy':policy,'fifo_flits':fifo['flits'],'policy_flits':r['flits'],
                'flit_change_pct':100*(r['flits']/fifo['flits']-1),
                'fifo_empty_slots':fifo['empty_slots'],'policy_empty_slots':r['empty_slots'],
                'identical_flit_count':r['flits']==fifo['flits']})
    class_rows=[]
    for r in rows:
        for c in r['classes']:
            if not c['messages']:continue
            class_rows.append({k:v for k,v in r.items() if k not in ('classes','validation')}|c|{
                'mean_first_header_flit':c['sum_first_header_flit']/c['messages'],
                'mean_reassembly_flit':c['sum_reassembly_flit']/c['messages']})
    reduced=[{k:v for k,v in r.items() if k!='classes'} for r in rows]
    for name,value in [('results',rows),('summary',reduced),('classes',class_rows),('comparisons',comparisons)]:
        (args.output/f'{name}.json').write_text(json.dumps(value,indent=2)+'\n')
        if name!='results':
            with (args.output/f'{name}.csv').open('w',newline='') as h:
                w=csv.DictWriter(h,fieldnames=list(value[0]));w.writeheader();w.writerows(value)
    assert start_hash=={str(p.relative_to(REPO)):sha(p) for p in sources},'source changed during run'
    better=[r for r in comparisons if r['policy_flits']<r['fifo_flits']]
    worse=[r for r in comparisons if r['policy_flits']>r['fifo_flits']]
    identical=[r for r in comparisons if r['identical_flit_count']]
    findings={'cases':len(rows),'same_trace_comparisons':len(comparisons),
              'flit_count_better':len(better),'flit_count_worse':len(worse),'flit_count_identical':len(identical),
              'largest_reductions':sorted(better,key=lambda r:r['flit_change_pct'])[:8],
              'largest_increases':sorted(worse,key=lambda r:r['flit_change_pct'],reverse=True)[:8]}
    provenance={'kind':'standalone_actual_production_semantic_codec_NOT_gem5_network',
        'compiler':subprocess.check_output(['g++','--version'],text=True).splitlines()[0],
        'compile_command':command,'run_command':[str(binary)],'source_sha256':start_hash,
        'binary_sha256':sha(binary),'experiment_wall_seconds':time.monotonic()-begun,
        'messages_per_case':512,'cases':len(rows),'shuffle_seed':9471,
        'scope':'Standard256B CKID0 noEMD; M2S Req/RwD/BIRsp or S2M DRS/NDR/BISnp separately; HBR/PBR',
        'arrival':'all512messages ready at index0, unlimitedcredits; FIFO preserved within each class',
        'metrics':'actualFLITcount, slots and per-class firstheader/reassembly FLITindices; NOT CPU/application latency',
        'unsupported':'no MAC/CRC/FEC bits, no replay, no finite receivebuffers, no switch, no backend or transaction causal dependencies',
        'conservation':'all messagefields + DATA + BE roundtrip, per-classFIFO, messagecount, slots and complete drain checked'}
    (args.output/'provenance.json').write_text(json.dumps(provenance,indent=2)+'\n')
    (args.output/'findings.json').write_text(json.dumps(findings,indent=2)+'\n')
    plot(args.output,rows)
    write_readme(args.output,rows,findings)
    print(json.dumps(findings,indent=2))


if __name__=='__main__':main()
