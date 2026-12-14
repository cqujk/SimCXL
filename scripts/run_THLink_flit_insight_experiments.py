#!/usr/bin/env python3
"""Controlled system experiments: packing-budget location and RX interaction.

Uses the existing checked gem5/SimBricks shared workload. Per-node deadlines
are installed in the compiled experiment snapshot and verified at every node.
No C++ model, CPU, coherence policy, serializer or backend changes in a sweep.
"""
import argparse
from bisect import bisect_right
from collections import defaultdict, deque
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import run_THLink_flit_system_experiments as system_exp

REPO = system_exp.REPO


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def cases():
    base = dict(payload=64, padded=1, queue_depth=8, link_ps=10000,
                route_ps=10000, placement='far', background_lines=0,
                mode='packed', timeout_ps=0, policy='fifo',
                rx_dispatch='responses-first')
    raw = []
    for location in ('near', 'far'):
        device = 'mem1' if location == 'near' else 'mem2'
        stages = [['hostA', 'hostB'], ['switch1']]
        if location == 'far':
            stages.append(['switch2'])
        stages.append([device])
        equal = {}
        parts = [32000 // len(stages)] * len(stages)
        parts[-1] += 32000 - sum(parts)
        for nodes, budget in zip(stages, parts):
            equal.update({n: budget for n in nodes})
        endpoints = {'hostA': 16000, 'hostB': 16000, device: 16000}
        interior = {'switch1': 32000} if location == 'near' else {
            'switch1': 16000, 'switch2': 16000}
        policies = [
            ('immediate', 0, {}), ('all32', 32000, {}),
            ('hosts32', 0, {'hostA': 32000, 'hostB': 32000}),
            ('first-switch32', 0, {'switch1': 32000}),
            ('last-switch32', 0, {stages[-2][0]: 32000}),
            ('device32', 0, {device: 32000}),
            ('endpoints-budget32', 0, endpoints),
            ('interior-budget32', 0, interior),
            ('distributed-budget32', 0, equal),
        ]
        for name, timeout, override in policies:
            raw.append(base | dict(id=f'budget-{location}-{name}',
                group='budget', placement=location, timeout_ps=timeout,
                node_timeouts_ps=override, budget_pattern=name))
    for location in ('near', 'far'):
        for payload in (8, 64, 256):
            for dispatch in ('slot-order', 'responses-first'):
                for policy, timeout in [('fifo', 0), ('critical', 32000)]:
                    raw.append(base | dict(
                        id=f'rx-{location}-p{payload}-{dispatch}-{policy}',
                        group='rx', placement=location, payload=payload,
                        rx_dispatch=dispatch, policy=policy, timeout_ps=timeout))
    # Identical configurations appear in both questions. Run them once and
    # retain aliases, rather than count a reused result as an independent run.
    unique, aliases = {}, {}
    for c in raw:
        key = json.dumps({k: v for k, v in c.items()
            if k not in ('id', 'group', 'budget_pattern') and
            not (k == 'node_timeouts_ps' and not v)}, sort_keys=True)
        if key in unique:
            aliases[c['id']] = unique[key]['id']
        else:
            unique[key] = c
    # The near first/last switch aliases have semantically equal maps but
    # separate labels. Canonicalization above handles identical maps.
    return list(unique.values()), aliases


def timer_scan_cases():
    base = dict(payload=64, padded=1, queue_depth=8, link_ps=10000,
        route_ps=10000, placement='far', background_lines=0, mode='packed',
        timeout_ps=0, policy='fifo', rx_dispatch='responses-first', group='timer-scan')
    return [base | dict(id=f'timer-{clock}-t{timeout}', host_clock=clock,
        node_timeouts_ps={'hostA':timeout*1000,'hostB':timeout*1000},
        local_timeout_ns=timeout)
        for clock, times in [('1GHz',(0,8,16,19,20,21,24,27,28,29,32)),
                             ('2GHz',(0,8,10,12,14,16,24))] for timeout in times]


def inspect_waiting(folder, begin, end):
    """Audit actual enqueue -> header-start waits; split busy overlap/idle."""
    per_node = {}
    for trace in folder.glob('*/fabric.jsonl'):
        queue = defaultdict(deque)
        busy_start = {}
        intervals = defaultdict(list)
        waits = []
        co_resident = total_bi = 0
        for line in trace.open():
            e = json.loads(line)
            event, tick, link = e['event'], e['tick'], e['link']
            if event == 'pack_enqueue':
                queue[(link, e['channel'])].append(e)
            elif event == 'flit_tx_start':
                assert link not in busy_start, 'overlapping serializer intervals'
                busy_start[link] = tick
                for slot in e['slots']:
                    for message in slot['messages']:
                        q = queue[(link, message['channel'])]
                        assert q, 'FLIT header without enqueue'
                        enqueued = q.popleft()
                        assert (enqueued['txn'], enqueued['opcode']) == (
                            message['tag'], message['opcode']), 'class order changed'
                        if begin <= enqueued['tick'] <= tick <= end:
                            waits.append((link, message['channel'], enqueued['tick'], tick))
            elif event == 'flit_send':
                start = busy_start.pop(link)
                assert tick - start == 8000, 'serializer budget changed'
                intervals[link].append((start, tick))
            elif event == 'flit_recv' and trace.parent.name.startswith('host') and begin <= tick <= end:
                messages = [m for slot in e['slots'] for m in slot['messages']]
                bi = sum(m['channel'] == 4 for m in messages)
                total_bi += bi
                if bi and any(m['channel'] in (2, 3) for m in messages):
                    co_resident += bi
        assert not busy_start and not any(queue.values()), 'TX not drained'
        prefixes = {}
        for link, pairs in intervals.items():
            starts = [a for a, _ in pairs]
            ends = [b for _, b in pairs]
            sums = [0]
            for a, b in pairs:
                sums.append(sums[-1] + b - a)
            prefixes[link] = (starts, ends, sums)

        def busy_until(link, tick):
            starts, ends, sums = prefixes[link]
            i = bisect_right(ends, tick)
            result = sums[i]
            if i < len(starts) and starts[i] < tick:
                result += tick - starts[i]
            return result

        by_class = defaultdict(lambda: dict(messages=0, total_ns=0., busy_ns=0., idle_ns=0., max_ns=0.))
        for link, channel, a, b in waits:
            d = by_class[channel]
            occupied = busy_until(link, b) - busy_until(link, a)
            assert 0 <= occupied <= b - a
            d['messages'] += 1
            d['total_ns'] += (b-a)/1000
            d['busy_ns'] += occupied/1000
            d['idle_ns'] += (b-a-occupied)/1000
            d['max_ns'] = max(d['max_ns'], (b-a)/1000)
        for row in by_class.values():
            row['mean_ns'] = row['total_ns']/row['messages']
            row['mean_idle_ns'] = row['idle_ns']/row['messages']
        per_node[trace.parent.name] = dict(classes=dict(by_class),
            bi_received_in_roi=total_bi, bi_with_response_in_same_flit=co_resident)
    return per_node


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output', type=Path, default=REPO/'output/experiments/THLink-flit-insight-20261210')
    p.add_argument('--gem5', type=Path, default=REPO/'build/X86/gem5.opt')
    p.add_argument('--topology', type=Path, default=REPO/'configs/simbricks/topologies/pbr_shared.json')
    p.add_argument('--rounds', type=int, default=64)
    p.add_argument('--warmup', type=int, default=8)
    p.add_argument('--timeout', type=float, default=180)
    p.add_argument('--max-ticks', type=int, default=20000000000)
    p.add_argument('--native-media', choices=('simple', 'ddr'), default='simple')
    p.add_argument('--cases', help='comma separated IDs for a preliminary subset')
    p.add_argument('--timer-scan', action='store_true', help='Follow up observed Req/BIRsp readiness thresholds at 1/2GHz')
    a = p.parse_args()
    selected, aliases = (timer_scan_cases(), {}) if a.timer_scan else cases()
    if a.cases:
        names = set(a.cases.split(','))
        selected = [c for c in selected if c['id'] in names]
        if names != {c['id'] for c in selected}:
            p.error('unknown case IDs (aliases excluded)')
    if min(a.rounds, a.timeout, a.max_ticks) <= 0 or a.warmup < 0:
        p.error('positive limits required')
    root = a.output.resolve()
    root.mkdir(parents=True, exist_ok=False)
    binary = root/'workload'
    subprocess.run(['cc', '-O2', '-Wall', '-Wextra', '-Werror', '-static',
        str(REPO/'tests/THLink_tests/THLink_flit_shared_experiment.c'), '-o', str(binary)], check=True)
    sources = tuple(system_exp.SOURCE_FILES) + ('scripts/run_THLink_flit_insight_experiments.py',)
    hashes = system_exp.archive_sources(root, sources)
    binary_sha = sha(a.gem5)
    system_exp.atomic_json(root/'invocation.json', dict(argv=sys.argv,
        gem5_sha256=binary_sha, source_sha256=hashes, cases=selected, aliases=aliases,
        rounds=a.rounds, warmup=a.warmup, workload_sha256=sha(binary)))
    records = []
    for c in selected:
        result = system_exp.trial(a, c, 1, binary, root)
        if result['verified']:
            folder = root/c['id']/'repeat-1'
            host = result['results']['hostA']
            expected_period = {'1GHz':1000, '2GHz':500}[c.get('host_clock','1GHz')]
            for name in ('hostA','hostB'):
                cfg = json.loads((folder/name/'config.json').read_text())
                assert cfg['system']['clk_domain']['clock'] == [expected_period], 'host clock not applied'
            result['queue_wait_audit'] = inspect_waiting(folder,
                host['roi_begin']['tick'], host['roi_end']['tick'])
            system_exp.atomic_json(folder/'wait-audit.json', result['queue_wait_audit'])
            system_exp.atomic_json(folder/'summary.json', result)
        records.append(result)
        system_exp.summarize(root, records, type('Summary', (),
            dict(repeats=1, rounds=a.rounds, warmup=a.warmup, native_media=a.native_media))())
        print(json.dumps(dict(case=c['id'], verified=result['verified'],
            rtt_ns=result.get('round_trip_ns'), flits=result.get('actual_flits_per_round'),
            error=result.get('error')), sort_keys=True), flush=True)
        if not result['verified']:
            raise RuntimeError('failed actual system experiment')
        assert sha(a.gem5) == binary_sha, 'binary changed during sweep'
        assert all(sha(REPO/name) == digest for name, digest in hashes.items()), 'source changed during sweep'
    system_exp.atomic_json(root/'provenance-end.json', dict(
        gem5_sha256=sha(a.gem5), source_sha256={n: sha(REPO/n) for n in hashes},
        verified_trials=len(records), aliases=aliases, checks='source/binary/queue/FLIT/credit/data/drain PASS'))


if __name__ == '__main__':
    main()
