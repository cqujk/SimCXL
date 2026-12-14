#!/usr/bin/env python3
"""Analyze actual SE gem5/SimBricks FLIT-policy experiments, not microbenchmarks."""
import argparse
import hashlib
import itertools
import json
from pathlib import Path

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt

REPO=Path(__file__).resolve().parents[1]
COLORS={'legacy':'#737373','immediate':'#278092','wait-2ns':'#6a9c5d',
    'wait-8ns':'#c99a3c','wait-16ns':'#c7793c','wait-32ns':'#b54a4a',
    'critical-32ns':'#6857a1','slot-aware-32ns':'#b56e97',
    'immediate-ndr-first':'#278092','wait-32ns-ndr-first':'#b54a4a',
    'critical-32ns-ndr-first':'#6857a1',
    'immediate-responses-first':'#278092','wait-32ns-responses-first':'#b54a4a',
    'critical-32ns-responses-first':'#6857a1'}


def load(p): return json.loads(p.read_text())


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data',type=Path,
        default=REPO/'output/experiments/THLink-flit-system-20261210')
    parser.add_argument('--figures',type=Path,
        default=REPO/'doc/figures/THLink-flit-system-20261210')
    a=parser.parse_args()
    summary=load(a.data/'summary.json')
    paths=[Path(p) for p in summary['trial_summaries']]
    trials=[load(p) for p in paths]
    good=[r for r in trials if r['verified']]
    if not good: raise RuntimeError('No verified system trials to analyze')
    groups=list(dict.fromkeys(r['case']['group'] for r in good))
    plt.rcParams.update({'font.family':'DejaVu Sans','font.size':9,
        'axes.spines.top':False,'axes.spines.right':False,
        'axes.grid':True,'grid.alpha':.2,'axes.axisbelow':True,
        'pdf.fonttype':42,'svg.fonttype':'none','savefig.dpi':180})
    fig,axes=plt.subplots(len(groups),2,figsize=(12,3.8*len(groups)),squeeze=False)
    fig.suptitle('gem5 / SimBricks: FLIT packing and shared-memory communication',
        fontsize=14,fontweight='bold',y=.99)
    fig.text(.5,.953,'Two single-core Timing CPUs; Classic WB; static two-switch/two-device fabric; native SimpleMemory',ha='center',fontsize=9)
    inversions=[]
    for row,group in enumerate(groups):
        selected=[r for r in good if r['case']['group']==group]
        # Show first trial of each deterministic config. Repeated trials are
        # retained in JSON, not converted into hardware confidence intervals.
        selected=list({r['case']['id']:r for r in reversed(selected)}.values())
        order=list(COLORS)
        selected.sort(key=lambda r:order.index(r['case']['id'][len(group)+1:]))
        left,right=axes[row]
        points={}
        for r in selected:
            name=r['case']['id'][len(group)+1:]
            point=(r['actual_flits_per_round'],r['round_trip_ns'])
            points.setdefault(point,[]).append(name)
        for point,names_at_point in points.items():
            first=names_at_point[0]
            label=' = '.join(names_at_point)
            left.scatter(*point,color=COLORS[first],s=48,
                marker='s' if first=='legacy' else 'o')
            left.annotate(label,point,xytext=(5,4),
                textcoords='offset points',fontsize=7.4)
        left.set(title=group+': wire / RTT trade-off',xlabel='Actual FLIT hops / application round',
                 ylabel='Application mean RTT (ns)')
        names=[r['case']['id'][len(group)+1:] for r in selected]
        right.bar(range(len(selected)),[r['bi_latency']['device']['p99'] for r in selected],
            color=[COLORS.get(n) for n in names])
        right.set(title=group+': device-observed BI tail',
                  ylabel='BISnp generation to BIRsp receipt, P99 (ns)')
        right.set_xticks(range(len(names)),names,rotation=35,ha='right')
        for x,y in itertools.permutations(selected,2):
            if x['actual_flits_per_round']<y['actual_flits_per_round'] and \
                    x['round_trip_ns']>y['round_trip_ns']:
                inversions.append(dict(group=group,fewer_flits_case=x['case']['id'],
                    faster_case=y['case']['id'],fewer_flits=x['actual_flits_per_round'],
                    more_flits=y['actual_flits_per_round'],slower_rtt_ns=x['round_trip_ns'],
                    faster_rtt_ns=y['round_trip_ns'],
                    note='observed closed-loop trade-off, not proof of arbitrary policy optimality'))
    fig.text(.5,.015,'RTT includes payload generation, cache/CPU work, polling, validation and ack; per-round markers use virtual ticks.\n'
        'BI quantiles are nearest-rank finite samples; background work is closed loop; no hardware calibration, CRC/FEC or replay.',
        ha='center',fontsize=8)
    fig.subplots_adjust(left=.085,right=.97,bottom=.115,top=.9,hspace=.6,wspace=.28)
    a.figures.mkdir(parents=True,exist_ok=True)
    figures=[]
    for suffix in ('png','pdf','svg'):
        p=a.figures/f'packing-shared-tradeoff.{suffix}'
        fig.savefig(p,bbox_inches='tight');figures.append(str(p))
    plt.close(fig)
    rows=[]
    for r in good:
        rows.append(dict(case=r['case'],repetition=r['repetition'],
            round_trip_ns=r['round_trip_ns'],actual_flits_per_round=r['actual_flits_per_round'],
            counters=r['counters'],bi_latency=r['bi_latency'],
            application_round_latency=r['application_round_latency'],
            background_ops=r['background_ops']))
    result=dict(kind='actual_SE_gem5_SimBricks_FLIT_policy_experiments',
        all_trials_verified=summary['verified'],trials=len(trials),verified_trials=len(good),
        sources={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths},
        script_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        figures=figures,tradeoff_pairs=inversions,measurements=rows,
        scope=summary['model_limits'])
    (a.data/'analysis.json').write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps({k:result[k] for k in ('all_trials_verified','trials','verified_trials','figures')},indent=2))


if __name__=='__main__': main()
