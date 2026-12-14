#!/usr/bin/env python3
"""Actual six-process CXL experiments with identical, verified issue schedules.

Both private hosts touch the same per-host address set and values under each
permutation. Writes start at a fixed time; reads start at a separate fixed time
after all writes must have drained. A trial fails if backpressure changes any
intended acceptance time. Source concurrency is intentionally sufficient.
"""
import argparse
import csv
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import time

import run_cxl_flit_pool_experiments as pool
import run_cxl_flit_system_experiments as shared

REPO = pool.REPO


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def cases(n=24, depth=32):
    return [dict(name=f'g{gap}-o{offset}-{order}-{policy}', transactions=n,
        depth=depth, access_size=64, policy=policy, gap_ps=gap,
        offset_ps=offset, order=order)
        for gap in (0, 4000, 16000) for offset in (0, 48000)
        for order in ('alternating', 'grouped')
        for policy in ('legacy', 'immediate', 'wait8', 'wait32')]


def run_case(args, case):
    out = args.output/case['name']
    out.mkdir()
    source = pool.load_topology(args.topology)
    mode, timeout, policy = pool.POLICIES[case['policy']]
    source['transport'].update(send_latency_ps=8000, slot_mode=mode,
        pack_timeout_ps=timeout, pack_policy=policy,
        wall_timeout_ms=int(args.timeout*1000))
    procs, logs, commands = {}, {}, {}
    check = type('Check', (), dict(stop_tick=10000000,
        transactions=case['transactions'], access_size=64, native_mode='asic', native_media='simple'))()
    start = time.monotonic()
    try:
        with tempfile.TemporaryDirectory(prefix='cxl-paced-') as channel:
            ring = max(1024, 1 << (24*case['depth']+8).bit_length())
            snapshot = pool.compile_topology(source, channel,
                queue_depth=case['depth'], ring_entries=ring, sync_interval_ps=10000)
            pool.write_json(out/'snapshot.json', snapshot)
            deadline = time.monotonic() + args.timeout
            for name in snapshot['launch_order']:
                connectors = [Path(l['socket']) for l in snapshot['links']
                    if name in (l['a'].split('.')[0], l['b'].split('.')[0])
                    and l['listen'].split('.')[0] != name]
                if not getattr(args, 'parallel_start', False):
                    pool._wait(lambda: all(p.exists() for p in connectors), procs, deadline, name)
                folder = out/name
                folder.mkdir()
                cmd = [str(args.gem5), '--outdir', str(folder),
                    str(REPO/'configs/simbricks/cxl_flit_paced_node.py'),
                    '--snapshot', str(out/'snapshot.json'), '--node', name,
                    '--transactions', str(case['transactions']), '--access-size', '64',
                    '--stop-tick', '10000000', '--native-mode', 'asic',
                    '--native-media', 'simple', '--native-queue-size', '64',
                    '--flit-mode', mode, '--flit-latency-ps', '8000',
                    '--pack-timeout-ps', str(timeout), '--pack-policy', policy,
                    '--interval-ps', str(case['gap_ps']),
                    '--destination-order', case['order'],
                    '--host-offset-ps', str(case['offset_ps'])]
                if getattr(args, 'parallel_start', False):
                    cmd.append('--parallel-start')
                commands[name] = cmd
                logs[name] = (folder/'process.log').open('w')
                procs[name] = subprocess.Popen(cmd, cwd=REPO, stdout=logs[name],
                    stderr=subprocess.STDOUT, start_new_session=True)
            pool.write_json(out/'commands.json', commands)
            while any(p.poll() is None for p in procs.values()):
                if any(p.poll() not in (0, None) for p in procs.values()):
                    raise RuntimeError('model process failed')
                if time.monotonic() > deadline:
                    raise TimeoutError('six-process experiment timed out')
                time.sleep(.01)
            results = {}
            for name in procs:
                logs[name].flush()
                assert procs[name].returncode == 0
                assert pool.PASS in (out/name/'process.log').read_text()
                results[name] = json.loads((out/name/'result.json').read_text())
            verified = pool.verify(snapshot, results, out, check)
            pool.verify_actual_links(snapshot, results, mode)
            schedules = {}
            for name, result in results.items():
                if result['kind'] != 'host':
                    continue
                tester = result['tester']
                host_id = tester['host']
                assert tester['retries'] == 0, 'not a controlled open-loop trace'
                assert tester['request_interval_ticks'] == case['gap_ps']
                assert tester['destination_order'] == case['order']
                checksums = {}
                for phase, epoch in [('write', 2000000), ('read', 6000000)]:
                    tx = sorted([e for e in tester['events']
                        if e['phase'] == phase and e['kind'] == 'tx'], key=lambda e:e['index'])
                    intended = [epoch + host_id*case['offset_ps'] + i*case['gap_ps']
                                for i in range(case['transactions'])]
                    assert [e['tick'] for e in tx] == intended, 'source schedule drift'
                    if phase == 'write':
                        checksums = sorted((e['address'], e['checksum']) for e in tx)
                schedules[name] = dict(write_intended=[2000000+host_id*case['offset_ps']+i*case['gap_ps'] for i in range(case['transactions'])],
                    read_intended=[6000000+host_id*case['offset_ps']+i*case['gap_ps'] for i in range(case['transactions'])],
                    canonical_write_address_checksum=checksums, retries=0)
            measured = pool.metrics(case, snapshot, results, out)
            measured.update(verified=True, source_schedule_verified=True,
                canonical_input=schedules, wall_seconds=time.monotonic()-start)
            pool.write_json(out/'metrics.json', measured)
            pool.write_json(out/'summary.json', dict(verified=verified,
                case=case, actual_flit_conservation='PASS', source_schedule='PASS'))
            print(json.dumps(dict(case=case['name'], flits=measured['actual_flits_all_hops'],
                phases=measured['aggregate_phase'], verified=True)), flush=True)
            return measured
    except Exception as error:
        pool._terminate(procs)
        pool.write_json(out/'failure.json', dict(error=str(error), case=case,
            logs={n: pool._tail(out/n/'process.log') for n in procs}))
        raise
    finally:
        pool._terminate(procs)
        for log in logs.values():
            log.close()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--gem5', type=Path, default=REPO/'build/X86/gem5.opt')
    p.add_argument('--topology', type=Path, default=REPO/'configs/simbricks/topologies/pbr_pool.json')
    p.add_argument('--output', type=Path, default=REPO/'output/experiments/cxl-flit-locality-20261210')
    p.add_argument('--parallel-start', action='store_true')
    p.add_argument('--timeout', type=float, default=120)
    p.add_argument('--transactions', type=int, default=24)
    p.add_argument('--depth', type=int, default=32)
    p.add_argument('--cases', help='comma separated case names for integration checks')
    a = p.parse_args()
    a.output = a.output.resolve()
    a.gem5 = a.gem5.resolve()
    if not 2 <= a.transactions <= a.depth <= 128 or a.transactions % 2:
        p.error('require an even transaction count and 2 <= transactions <= depth <=128')
    chosen = cases(a.transactions, a.depth)
    if a.cases:
        names = set(a.cases.split(','))
        chosen = [c for c in chosen if c['name'] in names]
        if names != {c['name'] for c in chosen}:
            p.error('unknown case')
    a.output.mkdir(parents=True, exist_ok=False)
    files = set(shared.SOURCE_FILES) | {
        'scripts/run_cxl_flit_locality_experiments.py',
        'scripts/run_cxl_flit_pool_experiments.py',
        'scripts/run_simbricks_cxl_pbr.py',
        'configs/simbricks/cxl_flit_paced_node.py',
        'src/simbricks/cxl_test.cc', 'src/simbricks/cxl_test.hh',
        'src/simbricks/CXLFabricTest.py'}
    hashes = shared.archive_sources(a.output, sorted(files))
    binary = sha(a.gem5)
    pool.write_json(a.output/'provenance.json', dict(cases=chosen,
        gem5_sha256=binary, source_sha256=hashes,
        source=f'two hosts, fixed offered AND accepted schedules verified; {a.transactions} operations per phase',
        read_phase='fixed6us, writes required drained before read phase',
        data='same canonical per-host address -> value map across permutations',
        backend='native ASIC Type3, SimpleMemory30ns, queue64',
        serializer_ns=8, propagation_ns=10, switch_ns=10, response_reject_ns=7))
    records = []
    for c in chosen:
        records.append(run_case(a, c))
        pool.write_json(a.output/'measurements.json', records)
        assert sha(a.gem5) == binary
        assert all(sha(REPO/n) == h for n,h in hashes.items())
    # Verify the full address/value set does not depend on destination order.
    canonical = {}
    for measured in records:
        for host, d in measured['canonical_input'].items():
            pairs = d['canonical_write_address_checksum']
            if host in canonical:
                assert canonical[host] == pairs
            canonical[host] = pairs
    rows = [r for m in records for r in m['aggregate_phase']]
    with (a.output/'measurements.csv').open('w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader(); writer.writerows(rows)
    pool.write_json(a.output/'provenance-end.json', dict(verified_cases=len(records),
        gem5_sha256=sha(a.gem5), source_sha256={n:sha(REPO/n) for n in hashes},
        schedule_and_address_value_checks='PASS', physical_link_message_flit_credit_backend_drain='PASS'))


if __name__ == '__main__':
    main()
