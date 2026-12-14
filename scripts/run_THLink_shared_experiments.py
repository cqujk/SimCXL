#!/usr/bin/env python3
"""Run measured THLink shared-message experiments, retaining complete raw evidence.

Each trial uses two TimingSimpleCPU SE processes with WB Classic caches, two
four-table switches and two native Type-3 backends. Warm-up is excluded using
m5 workbegin/workend. The producer's simulated interval includes payload stores,
release/acquire polling, consumer validation and acknowledgement; it is an
application round-trip measurement, not unloaded THLink link latency.
"""
import argparse
from collections import Counter
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import statistics
import subprocess
import sys
import tempfile
import time

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'configs/simbricks'))
from THLink_pbr_config import compile_topology, load_topology


def atomic_json(path, value):
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(value, indent=2, sort_keys=True) + '\n')
    tmp.replace(path)


def read_json(path):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def cases():
    baseline = dict(payload=64, padded=1, queue_depth=8, link_ps=10000,
                    route_ps=10000, placement='far')
    definitions = [('payload-64', {}), ('payload-8', dict(payload=8)),
        ('payload-256', dict(payload=256)), ('payload-4096', dict(payload=4096)),
        ('flags-packed-64', dict(padded=0)),
        ('flags-packed-8', dict(payload=8, padded=0)),
        ('depth-1', dict(queue_depth=1)),
        ('link-40ns', dict(link_ps=40000)),
        ('route-40ns', dict(route_ps=40000)),
        ('shared-near', dict(placement='near'))]
    return [dict(id=name, **(baseline | changed)) for name, changed in definitions]


def topology_for(args, case):
    source = load_topology(args.topology)
    t = source['transport']
    t['link_latency_ps'] = case['link_ps']
    t['route_latency_ps'] = case['route_ps']
    t['sync_interval_ps'] = min(10000, case['link_ps'])
    if case['placement'] == 'near':
        devices = {n['id']: n for n in source['nodes'] if n['kind'] == 'device'}
        one, two = devices['mem1'], devices['mem2']
        # Same hosts, switch fabric and message algorithm. Move the private and
        # shared backing profiles between the two physical device positions.
        for field in ('capacity', 'ld_decoders'):
            one[field], two[field] = two[field], one[field]
        for node in source['nodes']:
            if node['kind'] == 'switch':
                for d in node['decoders']:
                    if d['target_pid'] == 48: d['target_pid'] = 64
                    elif d['target_pid'] == 64: d['target_pid'] = 48
    return source


def terminate(processes):
    for p in processes.values():
        if p.poll() is None:
            try: os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError: pass
    for p in processes.values(): p.wait()


def verify(snapshot, results, case, rounds):
    if len({r['stop_tick'] for r in results.values()}) != 1:
        raise RuntimeError('common stop tick mismatch')
    for name, r in results.items():
        f = r['fabric']
        if not f['idle'] or any(f.get(k, 0) for k in
                ('errors', 'error_responses', 'decode_errors', 'access_errors')):
            raise RuntimeError(name + ': incomplete traffic or model error')
        if f['transport']['protocol_version'] != 3 or not f['transport']['sync']:
            raise RuntimeError('experiment requires synchronized v3 transport')
        for link in f['transport']['links']:
            if len(link['channels']) != 6 or any(c['rx_used'] or c['reserved'] or
                    c['tx_credits'] != case['queue_depth'] for c in link['channels']):
                raise RuntimeError(name + ': credit leak')
        if r['kind'] == 'host':
            if not r['passed'] or not r['cpu_drain_complete'] or not r['cacheable']:
                raise RuntimeError(name + ': host did not pass/drain')
            if f['accepted'] != f['completed'] or f['bi_received'] != f['bi_completed']:
                raise RuntimeError(name + ': request/BI incomplete')
        if r['kind'] == 'device' and not r['native_backend']['native_drain_complete']:
            raise RuntimeError(name + ': backend did not drain')
        if r['kind'] == 'switch' and (f['binding_count'] or f['local_bindings']):
            raise RuntimeError('experiment unexpectedly used virtual-port bindings')
    def link_state(endpoint):
        node_name, port_name = endpoint.split('.')
        node = snapshot['nodes'][node_name]
        index = (next(i for i, p in enumerate(node['ports']) if p['name'] == port_name)
                 if node['kind'] == 'switch' else 0)
        return results[node_name]['fabric']['transport']['links'][index]
    for link in snapshot['links']:
        a, b = link_state(link['a']), link_state(link['b'])
        if a['sent'] != b['received'] or b['sent'] != a['received']:
            raise RuntimeError('physical-link accounting mismatch')
    shared = [r['fabric'] for r in results.values() if r['kind'] == 'device' and
              r['fabric'].get('shared_backing')]
    if len(shared) != 1: raise RuntimeError('expected exactly one shared physical backend')
    d = shared[0]['dcoh']
    if not d['bisnp_sent'] or d['bisnp_sent'] != d['birsp_received'] or d['bi_inflight']:
        raise RuntimeError('BI handoff not observed/drained')
    if not sum(r['fabric'].get('bi_dirty_writebacks', 0) for r in results.values()):
        raise RuntimeError('no real dirty-cache snoop writeback')


def trial(args, case, rep, binary, root):
    output = root / case['id'] / f'repeat-{rep}'
    output.mkdir(parents=True, exist_ok=False)
    report = dict(verified=False, case=case, repetition=rep, rounds=args.rounds,
                  warmup_rounds=args.warmup)
    started = time.monotonic()
    deadline = started + args.timeout
    processes, logs, commands = {}, {}, {}
    stop = output / 'common.stop'
    try:
        with tempfile.TemporaryDirectory(prefix='THLink-shared-exp-') as channel:
            snapshot = compile_topology(topology_for(args, case), channel,
                queue_depth=case['queue_depth'], ring_entries=max(256, 32*case['queue_depth']+16))
            snapshot['transport']['wall_timeout_ms'] = max(30000, int(args.timeout*1000))
            snapshot_path = output / 'snapshot.json'
            atomic_json(snapshot_path, snapshot)
            for name in snapshot['launch_order']:
                node = snapshot['nodes'][name]
                sockets = [Path(link['socket']) for link in snapshot['links']
                    if name in (link['a'].split('.')[0], link['b'].split('.')[0])
                    and link['listen'].split('.')[0] != name]
                while not all(s.exists() for s in sockets):
                    if time.monotonic() > deadline or any(p.poll() is not None for p in processes.values()):
                        raise RuntimeError('listener startup failed')
                    time.sleep(.005)
                folder = output / name
                folder.mkdir()
                cmd = [str(args.gem5.resolve()), '--listener-mode=off', '-d', str(folder)]
                if node['kind'] == 'host':
                    cmd += [str(REPO/'configs/simbricks/THLink_shared_experiment_host.py'),
                        '--binary', str(binary), '--rounds', str(args.rounds),
                        '--warmup', str(args.warmup), '--payload', str(case['payload']),
                        '--padded', str(case['padded'])]
                else:
                    cmd += [str(REPO/'configs/simbricks/THLink_pbr_bench_endpoint.py'),
                            '--native-media', args.native_media]
                cmd += ['--snapshot', str(snapshot_path), '--node', name,
                    '--stop-file', str(stop), '--max-ticks', str(args.max_ticks),
                    '--status-interval-ticks', '10000000', '--trace']
                commands[name] = cmd
                logs[name] = (folder/'process.log').open('w')
                processes[name] = subprocess.Popen(cmd, cwd=REPO, stdout=logs[name],
                    stderr=subprocess.STDOUT, start_new_session=True)
            atomic_json(output/'commands.json', commands)
            hosts = [n for n, node in snapshot['nodes'].items() if node['kind'] == 'host']
            source_end = None
            while True:
                if time.monotonic() > deadline: raise TimeoutError('trial wall timeout')
                exited = [n for n,p in processes.items() if p.poll() is not None]
                if exited: raise RuntimeError('premature exit: '+str(exited))
                states = {n: read_json(output/n/'status.json') for n in processes}
                if all(states.get(n) and states[n]['program_done'] for n in hosts):
                    if source_end is None: source_end = max(states[n]['tick'] for n in hosts)
                    if all(s and s['tick'] >= source_end and s['fabric']['idle'] for s in states.values()):
                        tick = max(s['tick'] for s in states.values()) + 100000000
                        temp = stop.with_suffix('.tmp'); temp.write_text(str(tick)+'\n'); temp.replace(stop)
                        report['coordinated_stop_tick'] = tick
                        break
                time.sleep(.005)
            for name, proc in processes.items():
                proc.wait(timeout=max(.01, deadline-time.monotonic()))
                if proc.returncode: raise RuntimeError(name+' failed')
            results = {n: read_json(output/n/'result.json') for n in processes}
            verify(snapshot, results, case, args.rounds)
            producer = results['hostA']
            start, end = producer['roi_begin']['tick'], producer['roi_end']['tick']
            counts = Counter()
            for name in processes:
                with (output/name/'fabric.jsonl').open() as stream:
                    for line in stream:
                        event = json.loads(line)
                        if not start <= event['tick'] <= end: continue
                        counts[event['event']] += 1
                        if event['event'] == 'wire_send':
                            counts['all_traffic_message_hops'] += 1
                            counts['all_traffic_wire_bytes_all_hops'] += 256
                            if event.get('coherent'):
                                counts['shared_message_hops'] += 1
                                counts['shared_wire_bytes_all_hops'] += 256
                            counts['channel_'+str(event['channel'])+'_hops'] += 1
                            if name == 'hostA': counts['producer_wire_send'] += 1
                            if name.startswith('switch'):
                                counts['switch_wire_send'] += 1
            elapsed = end-start
            report.update(verified=True, roi_start_tick=start, roi_end_tick=end,
                roi_ticks=elapsed, roi_seconds=elapsed/1e12,
                round_trip_ns=elapsed/args.rounds/1000,
                useful_payload_Bps=case['payload']*args.rounds/(elapsed/1e12),
                useful_payload_bytes=case['payload']*args.rounds,
                counter_window='producer workbegin through workend, inclusive',
                counters=dict(counts), results=results,
                scope='SE TimingSimpleCPU / Classic WB / explicit warm message RTT')
            report['bi_per_message'] = counts['device_bisnp']/args.rounds
            report['dirty_writebacks_per_message'] = counts['host_bi_dirty_writeback']/args.rounds
            report['wire_amplification_all_hops'] = counts['shared_wire_bytes_all_hops']/(case['payload']*args.rounds)
    except Exception as exc:
        report['error'] = type(exc).__name__+': '+str(exc)
        for name in processes:
            p = output/name/'process.log'
            if p.exists():
                print(name+':\n'+'\n'.join(p.read_text(errors='replace').splitlines()[-12:]), file=sys.stderr)
    finally:
        terminate(processes)
        for log in logs.values(): log.close()
        report['commands'] = commands
        report['returncodes'] = {n:p.returncode for n,p in processes.items()}
        report['wall_seconds'] = time.monotonic()-started
        atomic_json(output/'summary.json', report)
    return report


def summarize(root, records, args):
    rows = []
    for r in records:
        rows.append(dict(case=r['case']['id'], repetition=r['repetition'], verified=r['verified'],
            **{k:r.get(k) for k in ('round_trip_ns','useful_payload_Bps','roi_ticks',
                'bi_per_message','dirty_writebacks_per_message','wire_amplification_all_hops','wall_seconds')},
            **{k:r['case'][k] for k in ('payload','padded','queue_depth','link_ps','route_ps','placement')}))
    with (root/'trials.csv').open('w', newline='') as stream:
        writer=csv.DictWriter(stream,fieldnames=list(rows[0]));writer.writeheader();writer.writerows(rows)
    aggregate=[]
    for name in dict.fromkeys(r['case']['id'] for r in records):
        rr=[r for r in records if r['case']['id']==name and r['verified']]
        if not rr: continue
        values=[r['round_trip_ns'] for r in rr]
        a=dict(case=name, repetitions=len(rr), case_parameters=rr[0]['case'])
        for metric in ('round_trip_ns','useful_payload_Bps','bi_per_message',
                       'dirty_writebacks_per_message','wire_amplification_all_hops'):
            vv=[r[metric] for r in rr]
            a[metric]=dict(median=statistics.median(vv),minimum=min(vv),maximum=max(vv),
                mean=statistics.mean(vv),stdev=statistics.stdev(vv) if len(vv)>1 else 0)
        a['execution_repeatability_exact']=len(set(values))==1
        aggregate.append(a)
    report=dict(verified=all(r['verified'] for r in records), trials=len(records),
        repetitions=args.repeats, rounds=args.rounds, warmup_rounds=args.warmup,
        tick_frequency_hz=1e12, native_media=args.native_media,
        measurement='producer m5 workbegin/workend after warmup; round trip includes consumer validation and ack',
        repetitions_meaning='same deterministic workload/config: execution repeatability, not independent workload samples or statistical confidence',
        model_limits=['one core per host; SE not Linux', 'cacheable reads conservatively request exclusive; no multi-host retained S copies',
            'one semantic 256B FLIT per message; no slot coalescing', 'amplification counts only coherent shared-message hops during producer ROI, not private traffic or unique payload bytes',
            'same-line flag experiment includes read polling and write sharing; padding need not improve conservative-X policy'],
        cases=aggregate, trial_summaries=[str(root/r['case']['id']/f"repeat-{r['repetition']}"/'summary.json') for r in records])
    atomic_json(root/'summary.json',report)
    return report


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--gem5', type=Path, default=REPO/'build/X86/gem5.opt')
    p.add_argument('--topology',type=Path,default=REPO/'configs/simbricks/topologies/pbr_shared.json')
    p.add_argument('--output',type=Path,default=REPO/'output/experiments/THLink-paper-20261210/shared')
    p.add_argument('--cases',help='comma-separated case IDs; default all ten')
    p.add_argument('--repeats',type=int,default=3)
    p.add_argument('--rounds',type=int,default=32)
    p.add_argument('--warmup',type=int,default=4)
    p.add_argument('--timeout',type=float,default=180)
    p.add_argument('--max-ticks',type=int,default=20000000000)
    p.add_argument('--native-media',choices=('simple','ddr'),default='simple')
    a=p.parse_args()
    if min(a.repeats,a.rounds,a.timeout,a.max_ticks)<=0 or a.warmup<0:
        p.error('positive limits required')
    chosen=cases()
    if a.cases:
        names=a.cases.split(',');chosen=[c for c in chosen if c['id'] in names]
        if set(names)!={c['id'] for c in chosen}:p.error('unknown case ID')
    root=a.output.resolve();root.mkdir(parents=True,exist_ok=False)
    binary=root/'THLink_shared_experiment'
    subprocess.run(['cc','-O2','-Wall','-Wextra','-Werror','-static',
        str(REPO/'tests/THLink_tests/THLink_shared_experiment.c'),'-o',str(binary)],check=True)
    atomic_json(root/'invocation.json',dict(argv=sys.argv,gem5=str(a.gem5.resolve()),
        binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
        cases=chosen,rounds=a.rounds,warmup=a.warmup,repeats=a.repeats))
    records=[]
    for case in chosen:
        for rep in range(1,a.repeats+1):
            r=trial(a,case,rep,binary,root);records.append(r)
            print('THLink_SHARED_EXPERIMENT '+json.dumps({k:r.get(k) for k in
                ('verified','repetition','round_trip_ns','bi_per_message','error') } | {'case':case['id']}),flush=True)
            summarize(root,records,a)
            if not r['verified']: return 1
    return 0

if __name__=='__main__': sys.exit(main())
