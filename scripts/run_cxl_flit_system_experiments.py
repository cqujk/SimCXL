#!/usr/bin/env python3
"""Run real gem5/SimBricks FLIT-policy shared-message experiments.

Warm ROI uses two WB Classic TimingSimpleCPU hosts and a static four-table
fabric. Actual FLIT counters are kept distinct from semantic message counters.
Optional private-stream work is closed loop; identical algorithms/configuration
need not issue identical message traces as timing changes.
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
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'configs/simbricks'))
from cxl_pbr_config import compile_topology, load_topology

SOURCE_FILES = (
    'scripts/run_cxl_flit_system_experiments.py',
    'tests/cxl_tests/cxl_flit_shared_experiment.c',
    'configs/simbricks/cxl_flit_experiment_host.py',
    'configs/simbricks/cxl_flit_experiment_endpoint.py',
    'configs/simbricks/cxl_pbr_config.py',
    'src/simbricks/CXLPbr.py',
    'src/simbricks/cxl_flit_engine.hh',
    'src/simbricks/cxl_transport.cc',
    'src/simbricks/cxl_transport.hh',
    'src/simbricks/cxl_transport_message.hh',
    'src/simbricks/cxl_pbr_protocol.hh',
    'src/simbricks/cxl_pbr_wire.hh',
    'src/simbricks/cxl_pbr_host.cc',
    'src/simbricks/cxl_pbr_device.cc',
    'src/simbricks/cxl_pbr_switch.cc',
    'src/simbricks/cxl_pbr_switch.hh',
    'src/simbricks/cxl_crossbar.hh',
)


def sha256(path): return hashlib.sha256(path.read_bytes()).hexdigest()


def archive_sources(root, paths):
    hashes={}
    for relative in paths:
        source=REPO/relative
        destination=root/'source-snapshot'/relative
        destination.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(source,destination)
        hashes[relative]=sha256(source)
    return hashes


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
                    route_ps=10000, placement='far', background_lines=0,
                    mode='packed', timeout_ps=0, policy='fifo',rx_dispatch='slot-order')
    modes = [('legacy', dict(mode='legacy')),
             ('immediate', {}),
             ('wait-2ns', dict(timeout_ps=2000)),
             ('wait-8ns', dict(timeout_ps=8000)),
             ('wait-16ns', dict(timeout_ps=16000)),
             ('wait-32ns', dict(timeout_ps=32000)),
             ('critical-32ns', dict(timeout_ps=32000, policy='critical')),
             ('slot-aware-32ns', dict(timeout_ps=32000, policy='slot-aware'))]
    result=[]
    for group, change in [('shared64', {}), ('shared256', dict(payload=256)),
                           ('shared64-bg4', dict(background_lines=4))]:
        for name, changes in modes:
            result.append(dict(id=group+'-'+name, group=group,
                               **(baseline | change | changes)))
    for existing in list(result):
        if existing['id'] in ('shared64-immediate','shared64-wait-32ns',
                              'shared64-critical-32ns'):
            for dispatch in ('ndr-first','responses-first'):
                result.append(existing | dict(id=existing['id']+'-'+dispatch,
                    rx_dispatch=dispatch,optional_ablation=True))
    return result


def topology_for(args, case):
    source = load_topology(args.topology)
    t = source['transport']
    t['link_latency_ps'] = case['link_ps']
    t['route_latency_ps'] = case['route_ps']
    t['sync_interval_ps'] = min(10000, case['link_ps'])
    t['send_latency_ps'] = 8000
    t['slot_mode'] = case['mode']
    t['pack_timeout_ps'] = case['timeout_ps']
    t['pack_policy'] = case['policy']
    t['rx_dispatch'] = case['rx_dispatch']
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
        if f['transport']['protocol_version'] < 3 or not f['transport']['sync']:
            raise RuntimeError('experiment requires synchronized v3 transport')
        if f['transport'].get('rx_dispatch','slot-order')!=case['rx_dispatch']:
            raise RuntimeError('receiver dispatch policy not applied')
        expected_timeout = case.get('node_timeouts_ps', {}).get(name, case['timeout_ps'])
        if f['transport'].get('pack_timeout_ticks') != expected_timeout:
            raise RuntimeError(name + ': per-node packing deadline not applied')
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
        if case['mode']=='packed':
            if a['actual_flits_sent']!=b['actual_flits_received'] or \
                    b['actual_flits_sent']!=a['actual_flits_received']:
                raise RuntimeError('actual FLIT physical-link accounting mismatch')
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
        with tempfile.TemporaryDirectory(prefix='cxl-shared-exp-') as channel:
            snapshot = compile_topology(topology_for(args, case), channel,
                queue_depth=case['queue_depth'], ring_entries=max(256, 32*case['queue_depth']+16))
            overrides = case.get('node_timeouts_ps', {})
            if not isinstance(overrides, dict) or set(overrides) - set(snapshot['nodes']):
                raise ValueError('invalid per-node timeout experiment map')
            if any(type(v) is not int or v < 0 for v in overrides.values()):
                raise ValueError('per-node packing deadlines must be nonnegative integer ps')
            snapshot['experiment_node_timeouts_ps'] = overrides
            snapshot['experiment_host_clock'] = case.get('host_clock', '1GHz')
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
                    cmd += [str(REPO/'configs/simbricks/cxl_flit_experiment_host.py'),
                        '--binary', str(binary), '--rounds', str(args.rounds),
                        '--warmup', str(args.warmup), '--payload', str(case['payload']),
                        '--padded', str(case['padded']),
                        '--background-lines', str(case['background_lines'])]
                else:
                    cmd += [str(REPO/'configs/simbricks/cxl_flit_experiment_endpoint.py'),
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
            bi_samples = dict(device=[], host=[])
            actual_events = 0
            for name in processes:
                starts = {}
                with (output/name/'fabric.jsonl').open() as stream:
                    for line in stream:
                        event = json.loads(line)
                        kind = event['event']
                        # Track BI intervals even when one endpoint lies
                        # outside ROI; only fully contained samples are used.
                        if kind in ('device_bisnp', 'host_bi_recv'):
                            key = (event.get('bi_id'), event.get('bi_tag'))
                            if key in starts:
                                raise RuntimeError('overlapping BI tag reuse')
                            starts[key] = event['tick']
                        elif kind in ('device_birsp', 'host_bi_complete'):
                            key = (event.get('bi_id'), event.get('bi_tag'))
                            begin = starts.pop(key, None)
                            if begin is None:
                                raise RuntimeError('BI end without start')
                            if start <= begin <= event['tick'] <= end:
                                bi_samples['device' if kind=='device_birsp' else 'host'].append(
                                    (event['tick']-begin)/1000)
                        if not start <= event['tick'] <= end: continue
                        counts[kind] += 1
                        if kind == 'flit_send':
                            if event.get('flit_bytes')!=256 or \
                                    not 0<event.get('occupied_slots',0)<=15:
                                raise RuntimeError('invalid Standard256B FLIT trace')
                            if event['occupied_slots']!=sum(event.get(x,0) for x in
                                    ('header_slots','data_slots','trailer_slots')):
                                raise RuntimeError('slot counters do not partition occupancy')
                            if event.get('headers')!=sum(len(slot.get('messages',[]))
                                    for slot in event.get('slots',[])):
                                raise RuntimeError('header/message slot accounting mismatch')
                            counts['actual_flit_hops'] += 1
                            counts['actual_wire_bytes_all_hops'] += 256
                            for field in ('occupied_slots','header_slots','data_slots',
                                          'trailer_slots','headers','carry_in','carry_out'):
                                counts['actual_'+field] += event.get(field,0)
                            coherent_headers=sum(int(m.get('coherent',False))
                                for slot in event.get('slots',[])
                                for m in slot.get('messages',[]))
                            counts['flit_coherent_headers'] += coherent_headers
                            if coherent_headers:
                                counts['flits_containing_shared_header'] += 1
                            actual_events += 1
                        if kind == 'wire_send':
                            counts['semantic_message_hops'] += 1
                            if event.get('coherent'):
                                counts['shared_message_hops'] += 1
                            counts['channel_'+str(event['channel'])+'_hops'] += 1
                            if name == 'hostA': counts['producer_message_send'] += 1
                            if name.startswith('switch'):
                                counts['switch_message_send'] += 1
            # Legacy mode is explicitly one-message-one-FLIT. Packed mode
            # must emit real FLIT events; no fallback to message*256 is valid.
            if case['mode'] == 'legacy' and not actual_events:
                counts['actual_flit_hops'] = counts['semantic_message_hops']
                counts['actual_wire_bytes_all_hops'] = 256*counts['semantic_message_hops']
                flit_count_source = 'legacy_explicit_one_message_one_flit'
            else:
                if not actual_events:
                    raise RuntimeError('packed run emitted no actual flit_send events')
                flit_count_source = 'flit_send trace events'
            bi_summary = {}
            for who, sample in bi_samples.items():
                if not sample:
                    raise RuntimeError('no measured BI interval samples for '+who)
                ss=sorted(sample)
                bi_summary[who] = dict(count=len(ss), mean=statistics.mean(ss),
                    minimum=min(ss), maximum=max(ss),
                    p50=ss[max(0,math.ceil(.50*len(ss))-1)],
                    p95=ss[max(0,math.ceil(.95*len(ss))-1)],
                    p99=ss[max(0,math.ceil(.99*len(ss))-1)], unit='ns',
                    interval='BISnp generation to BIRsp receipt' if who=='device'
                        else 'host BI receive to host BIRsp enqueue')
            background_ops={}
            import re
            for host in hosts:
                stdout=(output/host/'program.stdout').read_text()
                found=re.search(r'roi_background_ops=(\d+)',stdout)
                if not found: raise RuntimeError('missing background work count')
                background_ops[host]=int(found.group(1))
            elapsed = end-start
            sample=sorted(x['ns'] for x in producer['round_intervals'])
            application_rounds=dict(count=len(sample),mean=statistics.mean(sample),
                minimum=min(sample),maximum=max(sample),
                p50=sample[max(0,math.ceil(.50*len(sample))-1)],
                p95=sample[max(0,math.ceil(.95*len(sample))-1)],
                p99=sample[max(0,math.ceil(.99*len(sample))-1)],unit='ns',
                quantile_method='nearest rank; finite deterministic samples, not statistical CI',
                interval='producer per-round payload stores through matching ack receipt')
            report.update(verified=True, roi_start_tick=start, roi_end_tick=end,
                roi_ticks=elapsed, roi_seconds=elapsed/1e12,
                round_trip_ns=elapsed/args.rounds/1000,
                useful_payload_Bps=case['payload']*args.rounds/(elapsed/1e12),
                useful_payload_bytes=case['payload']*args.rounds,
                counter_window='producer workbegin through workend, inclusive; event-window traffic, not per-request attribution',
                counters=dict(counts), results=results, bi_latency=bi_summary,
                actual_flit_count_source=flit_count_source, background_ops=background_ops,
                application_round_latency=application_rounds,
                scope='SE TimingSimpleCPU / Classic WB / explicit warm message RTT')
            report['bi_per_message'] = counts['device_bisnp']/args.rounds
            report['dirty_writebacks_per_message'] = counts['host_bi_dirty_writeback']/args.rounds
            report['wire_amplification_all_hops'] = counts['actual_wire_bytes_all_hops']/(case['payload']*args.rounds)
            report['actual_flits_per_round'] = counts['actual_flit_hops']/args.rounds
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
                'bi_per_message','dirty_writebacks_per_message','wire_amplification_all_hops','actual_flits_per_round','wall_seconds')},
            **{k:r['case'][k] for k in ('payload','padded','queue_depth','link_ps','route_ps','placement','background_lines','mode','timeout_ps','policy','rx_dispatch')}))
    with (root/'trials.csv').open('w', newline='') as stream:
        writer=csv.DictWriter(stream,fieldnames=list(rows[0]));writer.writeheader();writer.writerows(rows)
    aggregate=[]
    for name in dict.fromkeys(r['case']['id'] for r in records):
        rr=[r for r in records if r['case']['id']==name and r['verified']]
        if not rr: continue
        values=[r['round_trip_ns'] for r in rr]
        a=dict(case=name, repetitions=len(rr), case_parameters=rr[0]['case'])
        for metric in ('round_trip_ns','useful_payload_Bps','bi_per_message',
                       'dirty_writebacks_per_message','wire_amplification_all_hops','actual_flits_per_round'):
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
            'semantic Standard256B slot subset; no full wire bit codec, CRC/FEC or replay', 'actual wire amplification counts all message classes/private background during producer ROI; no per-request attribution',
            'private-stream background is closed loop; iteration count changes with timing; not fixed offered-load trace',
            'same-line flag experiment includes read polling and write sharing; padding need not improve conservative-X policy'],
        cases=aggregate, trial_summaries=[str(root/r['case']['id']/f"repeat-{r['repetition']}"/'summary.json') for r in records])
    atomic_json(root/'summary.json',report)
    return report


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--gem5', type=Path, default=REPO/'build/X86/gem5.opt')
    p.add_argument('--topology',type=Path,default=REPO/'configs/simbricks/topologies/pbr_shared.json')
    p.add_argument('--output',type=Path,default=REPO/'output/experiments/cxl-flit-system-20261210')
    p.add_argument('--cases',help='comma-separated case IDs; default primary24 (NDR-first ablations opt-in)')
    p.add_argument('--repeats',type=int,default=1)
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
    else:
        chosen=[c for c in chosen if not c.get('optional_ablation',False)]
    root=a.output.resolve();root.mkdir(parents=True,exist_ok=False)
    binary=root/'cxl_flit_shared_experiment'
    subprocess.run(['cc','-O2','-Wall','-Wextra','-Werror','-static',
        str(REPO/'tests/cxl_tests/cxl_flit_shared_experiment.c'),'-o',str(binary)],check=True)
    sources=archive_sources(root,SOURCE_FILES)
    gem5_start_hash=sha256(a.gem5)
    atomic_json(root/'invocation.json',dict(argv=sys.argv,gem5=str(a.gem5.resolve()),
        binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
        cases=chosen,rounds=a.rounds,warmup=a.warmup,repeats=a.repeats,
        gem5_sha256=gem5_start_hash,source_hashes=sources,
        source_snapshot='source-snapshot',
        provenance='source snapshots copied before launch; binary/source stability checked at end'))
    records=[]
    for case in chosen:
        for rep in range(1,a.repeats+1):
            r=trial(a,case,rep,binary,root);records.append(r)
            print('CXL_FLIT_SYSTEM_EXPERIMENT '+json.dumps({k:r.get(k) for k in
                ('verified','repetition','round_trip_ns','bi_per_message','error') } | {'case':case['id']}),flush=True)
            summarize(root,records,a)
            if not r['verified']: return 1
    gem5_end_hash=sha256(a.gem5)
    source_end={relative:sha256(REPO/relative) for relative in SOURCE_FILES}
    stable=gem5_end_hash==gem5_start_hash and sources==source_end
    atomic_json(root/'provenance-end.json',dict(gem5_sha256=gem5_end_hash,
        source_hashes=source_end,unchanged_during_execution=stable))
    if not stable: raise RuntimeError('binary or source changed during experiment matrix')
    return 0

if __name__=='__main__': sys.exit(main())
