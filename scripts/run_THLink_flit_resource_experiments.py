#!/usr/bin/env python3
"""Hardware resource experiments with decoupled host admission and link credits.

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

import run_THLink_flit_pool_experiments as pool
import run_THLink_flit_system_experiments as shared

REPO = pool.REPO


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def cases(n=96):
    result = {}
    def add(depth=32, queue=64, latency=30, bandwidth="12.8GiB/s", policy="immediate"):
        label = bandwidth.split("GiB")[0].replace(".", "p")
        name = f"c{depth}-q{queue}-l{latency}-b{label}-{policy}"
        result[name] = dict(name=name, transactions=n, depth=depth,
            pending_limit=128, native_queue=queue, memory_latency_ns=latency,
            memory_bandwidth=bandwidth, access_size=64, policy=policy,
            gap_ps=0, offset_ps=0, order="alternating")
    for depth in (2,4,8,16,32,64):
        for policy in ("immediate","wait8","wait32"):
            add(depth=depth, policy=policy)
    for queue in (2,4,8,16,64):
        for latency in (30,120):
            for policy in ("immediate","wait32"):
                add(queue=queue, latency=latency, policy=policy)
    for bandwidth in ("3.2GiB/s","51.2GiB/s"):
        for policy in ("immediate","wait32"):
            add(bandwidth=bandwidth, policy=policy)
    for depth in (2,8,32,64):
        add(depth=depth, policy="legacy")
    return list(result.values())


def isolation_cases(n=96):
    result = []
    for queue in (2,8,64):
        for latency in (30,120):
            for policy in ('immediate','wait32'):
                result.append(dict(name=f'isolated-c128-q{queue}-l{latency}-{policy}',
                    transactions=n, depth=128, pending_limit=128,
                    native_queue=queue, memory_latency_ns=latency,
                    memory_bandwidth='12.8GiB/s', access_size=64, policy=policy,
                    gap_ps=0, offset_ps=0, order='alternating'))
    # A small request queue versus a small response-reservation window.
    for req,rsp in ((2,64),(64,2),(8,64),(64,8)):
        for policy in ('immediate','wait32'):
            result.append(dict(name=f'isolated-c128-req{req}-rsp{rsp}-{policy}',
                transactions=n, depth=128, pending_limit=128, native_queue=64,
                native_request_queue=req, native_response_queue=rsp,
                memory_latency_ns=30, memory_bandwidth='12.8GiB/s',
                access_size=64, policy=policy, gap_ps=0, offset_ps=0, order='alternating'))
    return result


def media_cases(n=96):
    return [dict(name=f'media-b{str(b).replace(".","p")}-{p}',
        transactions=n, depth=128, pending_limit=128, native_queue=128,
        memory_latency_ns=30, memory_bandwidth=f'{b}GiB/s',
        access_size=64, policy=p, gap_ps=0, offset_ps=0, order='alternating')
        for b in (3.2,12.8,51.2) for p in ('legacy','immediate','wait32')]


def cross_cases(n=96):
    result = [dict(name=f'cross-c{c}-q{q}-{p}', transactions=n,
        depth=c, pending_limit=128, native_queue=q, memory_latency_ns=30,
        memory_bandwidth='12.8GiB/s', access_size=64, policy=p,
        gap_ps=0, offset_ps=0, order='alternating')
        for c in (8,16,64) for q in (2,8,16)
        for p in ('immediate','wait32')]
    for q in (2,8):
        result.append(dict(name=f'legacy-isolated-q{q}', transactions=n,
            depth=128, pending_limit=128, native_queue=q, memory_latency_ns=30,
            memory_bandwidth='12.8GiB/s', access_size=64, policy='legacy',
            gap_ps=0, offset_ps=0, order='alternating'))
    return result


def run_case(args, case):
    out = args.output/case['name']
    out.mkdir()
    source = pool.load_topology(args.topology)
    mode, timeout, policy = pool.POLICIES[case['policy']]
    source['transport'].update(send_latency_ps=8000, slot_mode=mode,
        pack_timeout_ps=timeout, pack_policy=policy,
        wall_timeout_ms=int(args.timeout*1000))
    procs, logs, commands = {}, {}, {}
    check = type('Check', (), dict(stop_tick=50000000,
        transactions=case['transactions'], access_size=64, native_mode='asic', native_media='simple'))()
    start = time.monotonic()
    try:
        with tempfile.TemporaryDirectory(prefix='THLink-paced-') as channel:
            ring = max(1024, 1 << (24*case['depth']+8).bit_length())
            snapshot = pool.compile_topology(source, channel,
                queue_depth=case['depth'], ring_entries=ring, sync_interval_ps=10000)
            pool.write_json(out/'snapshot.json', snapshot)
            deadline = time.monotonic() + args.timeout
            for name in snapshot['launch_order']:
                connectors = [Path(l['socket']) for l in snapshot['links']
                    if name in (l['a'].split('.')[0], l['b'].split('.')[0])
                    and l['listen'].split('.')[0] != name]
                pool._wait(lambda: all(p.exists() for p in connectors), procs, deadline, name)
                folder = out/name
                folder.mkdir()
                cmd = [str(args.gem5), '--outdir', str(folder),
                    str(REPO/'configs/simbricks/THLink_flit_paced_node.py'),
                    '--snapshot', str(out/'snapshot.json'), '--node', name,
                    '--transactions', str(case['transactions']), '--access-size', '64',
                    '--stop-tick', '50000000', '--native-mode', 'asic',
                    '--native-media', 'simple', '--native-queue-size', str(case['native_queue']),
                    '--native-request-queue-size', str(case.get('native_request_queue',case['native_queue'])),
                    '--native-response-queue-size', str(case.get('native_response_queue',case['native_queue'])),
                    '--host-pending-limit', str(case['pending_limit']),
                    '--memory-latency-ns', str(case['memory_latency_ns']),
                    '--memory-bandwidth', case['memory_bandwidth'],
                    '--read-start-ps', '20000000',
                    '--flit-mode', mode, '--flit-latency-ps', '8000',
                    '--pack-timeout-ps', str(timeout), '--pack-policy', policy,
                    '--interval-ps', str(case['gap_ps']),
                    '--destination-order', case['order'],
                    '--host-offset-ps', str(case['offset_ps'])]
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
                for phase, epoch in [('write', 2000000), ('read', 20000000)]:
                    tx = sorted([e for e in tester['events']
                        if e['phase'] == phase and e['kind'] == 'tx'], key=lambda e:e['index'])
                    intended = [epoch + host_id*case['offset_ps'] + i*case['gap_ps']
                                for i in range(case['transactions'])]
                    assert [e['tick'] for e in tx] == intended, 'source schedule drift'
                    if phase == 'write':
                        checksums = sorted((e['address'], e['checksum']) for e in tx)
                schedules[name] = dict(write_intended=[2000000+host_id*case['offset_ps']+i*case['gap_ps'] for i in range(case['transactions'])],
                    read_intended=[20000000+host_id*case['offset_ps']+i*case['gap_ps'] for i in range(case['transactions'])],
                    canonical_write_address_checksum=checksums, retries=0)
            measured = pool.metrics(case, snapshot, results, out)
            resource = {name: dict(native=result.get('native_backend'),
                max_inflight=result['model'].get('max_inflight'),
                backend_rejects=result['model'].get('backend_request_rejects'),
                pending_limit=result['model'].get('pending_limit'))
                for name,result in results.items() if result['kind'] != 'switch'}
            for name,result in results.items():
                instantiated = json.loads((out/name/'config.json').read_text())['system']
                assert instantiated['fabric']['queue_depth'] == case['depth']
                if result['kind'] == 'host':
                    assert result['model']['pending_limit'] == case['pending_limit']
                    assert instantiated['fabric']['pending_limit'] == case['pending_limit']
                if result['kind'] == 'device':
                    assert result['native_backend']['queue_size'] == case['native_queue']
                    assert result['native_backend']['request_queue_size'] == case.get('native_request_queue',case['native_queue'])
                    assert result['native_backend']['response_queue_size'] == case.get('native_response_queue',case['native_queue'])
                    assert result['native_backend']['simple_memory_latency'] == str(case['memory_latency_ns'])+'ns'
                    assert result['native_backend']['simple_memory_bandwidth'] == case['memory_bandwidth']
                    native_config = instantiated['pc']['south_bridge']['THLink_device']
                    assert native_config['req_size'] == case.get('native_request_queue',case['native_queue'])
                    assert native_config['rsp_size'] == case.get('native_response_queue',case['native_queue'])
                    assert instantiated['THLink_native_memory']['latency'] == case['memory_latency_ns']*1000
                    configured_rate = float(case['memory_bandwidth'].removesuffix('GiB/s'))*(1<<30)
                    assert abs(float(instantiated['THLink_native_memory']['bandwidth'])-1e12/configured_rate) <= 1
            measured.update(resources=resource)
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
    p.add_argument('--output', type=Path, default=REPO/'output/experiments/THLink-flit-resources-20261210')
    p.add_argument('--timeout', type=float, default=120)
    p.add_argument('--transactions', type=int, default=96)
    p.add_argument('--matrix', choices=('main','isolation','media','cross'), default='main')
    p.add_argument('--finalize-existing', action='store_true',
        help='Rebuild aggregate export from checked per-case artifacts, without rerunning simulations')
    p.add_argument('--cases', help='comma separated case names for integration checks')
    a = p.parse_args()
    a.output = a.output.resolve()
    a.gem5 = a.gem5.resolve()
    if a.finalize_existing:
        records = json.loads((a.output/'measurements.json').read_text())
        provenance = json.loads((a.output/'provenance.json').read_text())
        assert len(records) == len(provenance['cases'])
        assert sha(a.gem5) == provenance['gem5_sha256']
        for path,digest in provenance['source_sha256'].items():
            assert sha(a.output/'source-snapshot'/path) == digest
        for record,case in zip(records,provenance['cases']):
            assert record['verified'] and record['source_schedule_verified']
            assert record == json.loads((a.output/case['name']/'metrics.json').read_text())
            summary = json.loads((a.output/case['name']/'summary.json').read_text())
            assert summary['actual_flit_conservation'] == summary['source_schedule'] == 'PASS'
        finalize(a.output, records)
        pool.write_json(a.output/'aggregation-recovery.json', dict(
            original_error='CSV fieldnames omitted optional native_request_queue/native_response_queue columns',
            simulations_rerun=False, verified_cases=len(records),
            artifact_and_source_snapshot_hash_checks='PASS',
            original_runner_sha256=provenance['source_sha256']['scripts/run_THLink_flit_resource_experiments.py'],
            exporter_sha256=sha(Path(__file__))))
        return
    if not 2 <= a.transactions <= 128 or a.transactions % 2:
        p.error('require an even transaction count in [2,128]')
    chosen = {'main':cases, 'isolation':isolation_cases, 'media':media_cases,
              'cross':cross_cases}[a.matrix](a.transactions)
    if a.cases:
        names = set(a.cases.split(','))
        chosen = [c for c in chosen if c['name'] in names]
        if names != {c['name'] for c in chosen}:
            p.error('unknown case')
    a.output.mkdir(parents=True, exist_ok=False)
    files = set(shared.SOURCE_FILES) | {
        'scripts/run_THLink_flit_resource_experiments.py',
        'configs/simbricks/THLink_native_backend.py',
        'src/simbricks/THLink_pbr_host.hh',
        'src/dev/x86/THLink_mem_ctrl.cc', 'src/dev/x86/THLink_mem_ctrl.hh',
        'src/mem/simple_mem.cc', 'src/mem/SimpleMemory.py',
        'configs/simbricks/topologies/pbr_pool.json',
        'scripts/run_THLink_flit_pool_experiments.py',
        'scripts/run_simbricks_THLink_pbr.py',
        'configs/simbricks/THLink_flit_paced_node.py',
        'src/simbricks/THLink_test.cc', 'src/simbricks/THLink_test.hh',
        'src/simbricks/THLinkFabricTest.py'}
    hashes = shared.archive_sources(a.output, sorted(files))
    binary = sha(a.gem5)
    pool.write_json(a.output/'provenance.json', dict(cases=chosen,
        gem5_sha256=binary, source_sha256=hashes,
        source=f'two hosts, fixed offered AND accepted schedules verified; {a.transactions} operations per phase',
        read_phase='fixed20us, writes required drained before read phase',
        data='same canonical per-host address -> value map across permutations',
        backend='native ASIC Type3 controller, SimpleMemory parameter sweep; see each case',
        credit_unit='per-message-class receive entries (not bytes/flits)',
        pending_limit='128 reads, up to256 writes; independent from link credit depth',
        counters='credit_blocked_attempts counts failed API calls, not cycles/time',
        verification='all accepted schedules identical, every route/LD/backend/credit/drain checked',
        serializer_ns=8, propagation_ns=10, switch_ns=10, response_reject_ns=7))
    records = []
    for c in chosen:
        records.append(run_case(a, c))
        pool.write_json(a.output/'measurements.json', records)
        assert sha(a.gem5) == binary
        assert all(sha(REPO/n) == h for n,h in hashes.items())
    finalize(a.output, records)
    pool.write_json(a.output/'provenance-end.json', dict(verified_cases=len(records),
        gem5_sha256=sha(a.gem5), source_sha256={n:sha(REPO/n) for n in hashes},
        schedule_and_address_value_checks='PASS', physical_link_message_flit_credit_backend_drain='PASS'))


def finalize(root, records):
    # Verify the full address/value set does not depend on hardware settings.
    canonical = {}
    for measured in records:
        for host, d in measured['canonical_input'].items():
            pairs = d['canonical_write_address_checksum']
            if host in canonical:
                assert canonical[host] == pairs
            canonical[host] = pairs
    rows = [r for m in records for r in m['aggregate_phase']]
    with (root/'measurements.csv').open('w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=list(dict.fromkeys(k for r in rows for k in r)))
        writer.writeheader(); writer.writerows(rows)


if __name__ == '__main__':
    main()
