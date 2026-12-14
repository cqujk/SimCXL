#!/usr/bin/env python3
"""Reproducible, bounded paper-style private-pool experiments.

Uses real TimingSimpleCPU SE programs and native Type-3 DDR backends. These
are within-model sensitivity experiments, not calibrated device predictions.
One runner at a time; all performance values use simulated virtual time.
"""
from __future__ import annotations
import argparse
from copy import deepcopy
import csv
from datetime import datetime
import hashlib
import json
from pathlib import Path
import statistics
import subprocess
import sys
import time
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = REPO / 'output/experiments/THLink-paper-20261210/pool'


def write_json(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + '\n')
    temporary.replace(path)


def direct_private_topology():
    """Use the final-DSP-PID four-table graph, with isolated private backing."""
    source = json.loads((REPO/'configs/simbricks/topologies/pbr_shared.json').read_text())
    source['description'] = 'Private-pool experiment: four direct tables, final device DSP PIDs; no VCS/vPPB objects'
    source['features'].update(sharing=False, bi=False)
    quantum = 256 * 1024 * 1024
    for node in source['nodes']:
        if node['kind'] == 'host':
            for window in node['windows']:
                window.pop('coherent', None)
        elif node['kind'] == 'device':
            node['capacity'] = 2 * quantum
            for decoder in node['ld_decoders']:
                decoder.pop('coherent', None)
                decoder.pop('share_group', None)
                decoder['backing_base'] = decoder['ld_id'] * quantum
    return source


def cases():
    spec = []
    def add(name, group, benchmark='chase', placement='far', hosts=1,
            size=262144, transport=None, depth=8):
        spec.append(dict(name=name, group=group, benchmark=benchmark,
            placement=placement, hosts=hosts, bytes=size,
            transport=transport or {}, queue_depth=depth))
    for placement in ('local', 'near', 'far'):
        add('chase-'+placement, 'placement', placement=placement)
    for placement in ('local', 'near', 'far'):
        add('stream-'+placement, 'placement', 'stream', placement, size=786432)
    add('chase-far-two-hosts', 'multi-host', hosts=2)
    add('stream-far-two-hosts', 'multi-host', 'stream', hosts=2, size=786432)
    for placement in ('local', 'far'):
        add('chase-'+placement+'-cache-resident', 'cache-control', placement=placement, size=16384)
    for ns in (20, 40):
        add(f'chase-far-link-{ns}ns', 'link-latency', transport={'link_latency_ps':ns*1000})
    for ns in (5, 20, 40):
        add(f'chase-far-route-{ns}ns', 'switch-latency', transport={'route_latency_ps':ns*1000})
    for ns in (8, 32):
        add(f'chase-far-serializer-{ns}ns', 'serialization', transport={'send_latency_ps':ns*1000})
    for depth in (1, 2):
        add(f'chase-far-depth-{depth}', 'credit-depth', depth=depth)
    for repeat in (2, 3):
        add(f'chase-far-repeat-{repeat}', 'determinism')
    return spec


def measurements(case, raw):
    rows = []
    if raw.get('verified') is not True:
        return rows
    for host, result in raw['hosts'].items():
        rois = result['roi']
        elapsed_ns = sum(roi['elapsed_ticks'] for roi in rois)/1000
        delta = {key:sum(roi['fabric_delta'][key] for roi in rois)
                 for key in ('accepted','completed','reads','writes','flits_sent')}
        common = dict(case=case['name'], group=case['group'], host=host,
            benchmark=case['benchmark'], placement=case['placement'],
            hosts=case['hosts'], working_set_bytes=case['bytes'],
            queue_depth=case['queue_depth'], native_media=case['native_media'],
            link_latency_ps=case['effective_transport']['link_latency_ps'],
            route_latency_ps=case['effective_transport']['route_latency_ps'],
            send_latency_ps=case['effective_transport']['send_latency_ps'],
            roi_elapsed_ns=elapsed_ns, roi_instructions=sum(r['instructions'] for r in rois),
            roi_THLink_accepted=delta['accepted'], roi_THLink_completed=delta['completed'],
            roi_THLink_reads=delta['reads'], roi_THLink_writes=delta['writes'],
            roi_host_tx_flits=delta['flits_sent'],
            whole_program_THLink_accepted=result['fabric']['accepted'],
            wall_seconds=raw['wall_seconds'], summary=str(case['summary']))
        for program in result['benchmark']:
            if not program['validation']:
                raise RuntimeError('verified summary contains invalid program result')
            if case['benchmark']=='chase':
                rows.append(dict(common, metric='latency', kernel='dependent_pointer_ring',
                    value=program['ns_per_access'], unit='ns/access',
                    program_elapsed_ns=program['elapsed_ns'], steps=program['steps'],
                    warmup_steps=program['warmup_steps'], seed=program['seed']))
            else:
                for kernel in program['kernels']:
                    rows.append(dict(common, metric='bandwidth', kernel=kernel['name'],
                        value=kernel['bandwidth_MBps'], unit='MB/s (decimal)',
                        program_elapsed_ns=program['elapsed_ns'], iterations=program['iterations'],
                        reported_iterations=kernel['iterations'],
                        kernel_minimum_ns=kernel['minimum_ns'],
                        kernel_average_ns=kernel['average_ns'],
                        kernel_bytes_per_iteration=kernel['bytes_per_iteration'],
                        kernel_timings_ns=kernel['timings_ns']))
    return rows


def report(out, entries, plan, started, argv):
    rows = [r for entry in entries for r in entry.get('measurements', [])]
    result = dict(scope='private-pool within-model SE TimingSimpleCPU experiments',
        date=datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(),
        passed=all(e['verified'] for e in entries) and len(entries)==len(plan),
        completed_cases=len(entries), planned_cases=len(plan),
        verified_cases=sum(e['verified'] for e in entries),
        command=argv, wall_seconds=time.monotonic()-started,
        timebase={'ticks_per_second':10**12,'performance_time':'simulated virtual time',
                  'wall_seconds':'simulation execution cost only'},
        model={'cpu':'1GHz TimingSimpleCPU; one core per host',
               'caches':'L1D 16KiB, L2 64KiB, 64B line, no prefetch',
               'routing':'four direct tables; final DSP PIDs; no VCS/vPPB objects',
               'ownership':'private LD slices; no shared backing in pool experiment',
               'flit':'one semantic message per charged 256B FLIT; no multi-message packing',
               'backend':'native SimTHLink Type-3 '+plan[0]['native_media']+' path'},
        limitations=['STREAM-derived scalar variant, not official STREAM result',
            'dependent ring is lmbench-inspired, not original lmbench binary',
            'repeated same-seed simulation checks reproducibility, not independent samples for hardware confidence intervals',
            'single-core TimingSimpleCPU cannot establish link saturation from low/no observed contention',
            'whole-program network traffic includes initialization/warmup and is never divided by ROI time',
            'not hardware calibrated; no claim to reproduce paper absolute performance'],
        cases=entries, measurements=rows, plan=plan)
    by_name={e['name']:e for e in entries if e['verified']}
    comparisons=[]
    def score(name, kernel='dependent_pointer_ring'):
        e=by_name.get(name)
        if not e:return None
        vals=[r['value'] for r in e['measurements'] if r['kernel']==kernel]
        return statistics.mean(vals) if vals else None
    local,near,far=(score('chase-'+p) for p in ('local','near','far'))
    if all(v is not None for v in (local,near,far)):
        comparisons.append(dict(question='Placement-dependent serialized read latency',
            near_over_local=near/local,far_over_local=far/local,
            far_minus_near_ns=far-near,local_ns=local,near_ns=near,far_ns=far))
    for bench,kernel in [('chase','dependent_pointer_ring'),('stream','Triad')]:
        single,dual=score(bench+'-far',kernel),score(bench+'-far-two-hosts',kernel)
        if single is not None and dual is not None:
            comparisons.append(dict(question='Concurrent private pooling per-host '+kernel,
                single_host_score=single,two_host_mean_score=dual,
                two_host_over_single=dual/single,
                overlap_ns=by_name[bench+'-far-two-hosts']['roi_overlap_ns'],
                saturation_claim=False))
    repeat=[score(n) for n in ('chase-far','chase-far-repeat-2','chase-far-repeat-3')]
    if all(v is not None for v in repeat):
        comparisons.append(dict(question='Same-seed model reproducibility',samples_ns=repeat,
            mean_ns=statistics.mean(repeat),stdev_ns=statistics.stdev(repeat),
            independent_hardware_samples=False))
    result['comparisons']=comparisons
    isolated_names=('chase-far','chase-far-link-20ns','chase-far-route-20ns')
    if plan[0]['native_media']=='simple' and all(name in by_name for name in isolated_names):
        planned={case['name']:case for case in plan}
        baseline=json.loads(Path(planned['chase-far']['topology']).read_text())
        checks=[]
        for name,key,expected in [('chase-far-link-20ns','link_latency_ps',60.0),
                                  ('chase-far-route-20ns','route_latency_ps',40.0)]:
            other=json.loads(Path(planned[name]['topology']).read_text())
            before,after=baseline['transport'][key],other['transport'][key]
            other['transport'][key]=before
            actual=score(name)-score('chase-far')
            checks.append(dict(case=name,changed_parameter=key,before_ps=before,after_ps=after,
                all_other_topology_parameters_identical=other==baseline,
                expected_increment_ns=expected,measured_increment_ns=actual,
                absolute_error_ns=abs(actual-expected)))
        crosscheck=dict(passed=all(c['all_other_topology_parameters_identical'] and
                                  c['absolute_error_ns']<0.01 for c in checks),
            baseline_ns_per_access=score('chase-far'),checks=checks,
            timing_model='SimpleMemory deterministic30ns; native THLink controller retained',
            assumptions='far dependent read: three physical links and two switches each way; sync10ns and serializer2ns unchanged')
        result['isolated_latency_budget']=crosscheck
        write_json(out/'latency-crosscheck.json',crosscheck)
    write_json(out/'summary.json',result)
    if rows:
        fields=list(dict.fromkeys(k for row in rows for k in row))
        with (out/'measurements.csv').open('w',newline='') as f:
            w=csv.DictWriter(f,fieldnames=fields);w.writeheader();w.writerows(rows)
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output',type=Path,default=DEFAULT_OUTPUT)
    p.add_argument('--cases',help='Comma-separated case names; omission runs the entire matrix')
    p.add_argument('--timeout-per-case',type=float,default=90)
    p.add_argument('--native-media',choices=('simple','ddr'),default='ddr')
    p.add_argument('--plan-only',action='store_true')
    p.add_argument('--resume',action='store_true',help='Reuse only fully verified case summaries')
    a=p.parse_args()
    plan=cases()
    if a.cases:
        selected=set(a.cases.split(','));unknown=selected-{x['name'] for x in plan}
        if unknown:p.error('unknown cases: '+str(sorted(unknown)))
        plan=[x for x in plan if x['name'] in selected]
    out=a.output.resolve();out.mkdir(parents=True,exist_ok=True)
    topo_dir=out/'topologies';topo_dir.mkdir(exist_ok=True)
    base=direct_private_topology()
    for case in plan:
        topology=deepcopy(base);topology['transport'].update(case['transport'])
        case['native_media']=a.native_media
        case['effective_transport']=deepcopy(topology['transport'])
        case['effective_transport']['queue_depth']=case['queue_depth']
        case['topology']=str(topo_dir/(case['name']+'.json'))
        case['summary']=str(out/case['name']/'summary.json')
        write_json(Path(case['topology']),topology)
    write_json(out/'plan.json',plan)
    if a.plan_only:
        print(json.dumps({'planned_cases':len(plan),'output':str(out)},sort_keys=True));return 0
    binary_dir=out/'bin'
    if not (a.resume and (binary_dir/'THLink_mem_bench').exists()):
        subprocess.run([sys.executable,str(REPO/'tests/THLink_tests/benchmarks/build.py'),
                        '--output',str(binary_dir)],cwd=REPO,check=True,stdout=subprocess.DEVNULL)
    entries=[];started=time.monotonic()
    for index,case in enumerate(plan,1):
        summary=Path(case['summary'])
        raw=json.loads(summary.read_text()) if a.resume and summary.exists() else None
        reused=raw is not None and raw.get('verified') is True
        if not reused:
            if summary.parent.exists():
                raise RuntimeError(f'existing unverified case directory: {summary.parent}; retain evidence and choose a new output directory')
            command=[sys.executable,str(REPO/'scripts/run_simbricks_THLink_bench.py'),
                '--topology',case['topology'],'--binary',str(binary_dir/'THLink_mem_bench'),
                '--output',str(summary.parent),'--benchmark',case['benchmark'],
                '--placement',case['placement'],'--hosts',str(case['hosts']),
                '--bytes',str(case['bytes']),'--iterations','3','--steps','4096',
                '--native-media',case['native_media'],'--queue-depth',str(case['queue_depth']),
                '--ring-entries','256','--timeout',str(a.timeout_per_case)]
            print(f'[{index}/{len(plan)}] {case["name"]}',flush=True)
            with (out/(case['name']+'.runner.log')).open('w') as log:
                status=subprocess.run(command,cwd=REPO,stdout=log,stderr=subprocess.STDOUT).returncode
            raw=json.loads(summary.read_text()) if summary.exists() else {'verified':False,'error':'no case summary'}
        entry=dict(name=case['name'],group=case['group'],verified=raw.get('verified') is True,
            reused=reused,summary=str(summary),
            summary_sha256=hashlib.sha256(summary.read_bytes()).hexdigest() if summary.exists() else None,
            wall_seconds=raw.get('wall_seconds'),error=raw.get('error'),
            roi_overlap_ns=raw.get('roi_overlap_ns'),parameters=raw.get('parameters'),
            measurements=measurements(case,raw))
        entries.append(entry)
        result=report(out,entries,plan,started,[sys.executable,*sys.argv])
        if not entry['verified']:
            print('FAILED '+case['name']+': '+str(entry['error']),flush=True)
    result=report(out,entries,plan,started,[sys.executable,*sys.argv])
    print(json.dumps({'passed':result['passed'],'verified_cases':result['verified_cases'],
                      'planned_cases':len(plan),'wall_seconds':result['wall_seconds'],'output':str(out)},sort_keys=True))
    return 0 if result['passed'] else 1


if __name__=='__main__':
    sys.exit(main())
