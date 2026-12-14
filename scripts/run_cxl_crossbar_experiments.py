#!/usr/bin/env python3
"""Run fixed-load PBR trials and independently replay switch resource use."""
import argparse
from collections import Counter
import json
from pathlib import Path

import run_cxl_flit_locality_experiments as locality

REPO = locality.REPO
write_json = locality.pool.write_json


def replay(folder, spec):
    model = json.loads((folder / 'result.json').read_text())['model']
    stats = model['crossbar']
    inputs, outputs = set(), {}
    occupied, finished = Counter(), Counter()
    peak_parallel = peak_buffered = grants = beats = 0
    cycle, width = spec['cycle_ps'], spec['beat_bytes']
    with (folder / 'fabric.jsonl').open() as trace:
        for line in trace:
            row = json.loads(line)
            event = row['event']
            if event not in ('xbar_start', 'xbar_finish', 'switch_tx_start'):
                continue
            tick, src, dst = row['tick'], row['aux'], row['link']
            slot = dst, row['channel']
            key = tuple(sorted((k, v) for k, v in row.items()
                               if k not in ('event', 'tick', 'relative_tick')))
            if event == 'xbar_start':
                if tick % cycle or src in inputs or dst in outputs:
                    raise ValueError(f'{folder}: invalid grant: {row}')
                # MemWr, MemWrPtl, MemData, BIConflict carry a data line.
                op = row['opcode']
                size = 16 + 64 * (op in (1, 2, 3, 10)) + 8 * (op == 2)
                count = (size + width - 1) // width
                grants += 1
                beats += count
                inputs.add(src)
                outputs[dst] = key, tick + count * cycle
                occupied[slot] += 1
                peak_parallel = max(peak_parallel, len(inputs))
                peak_buffered = max(peak_buffered, occupied[slot])
                if occupied[slot] > spec['depth']:
                    raise ValueError(f'{folder}: exceeded buffer capacity: {row}')
            elif event == 'xbar_finish':
                if outputs.pop(dst, None) != (key, tick):
                    raise ValueError(f'{folder}: unexpected completion: {row}')
                inputs.remove(src)
                finished[key] += 1
            else:
                if not finished[key] or not occupied[slot]:
                    raise ValueError(f'{folder}: invalid TX admission: {row}')
                finished[key] -= 1
                occupied[slot] -= 1
    expected = dict(mode=spec['mode'], cycle_ticks=cycle, grants=grants,
                    completions=grants, beats=beats, peak_parallel=peak_parallel,
                    peak_buffered_per_class=peak_buffered)
    if (not grants or not model['idle'] or inputs or outputs or any(occupied.values())
            or any(finished.values()) or not expected.items() <= stats.items()):
        raise ValueError(f'{folder}: drain or counter mismatch: {expected} vs {stats}')
    return stats


def run(args, case, spec):
    topology = json.loads((REPO / 'configs/simbricks/topologies/pbr_pool.json').read_text())
    switches = [n for n in topology['nodes'] if n['kind'] == 'switch']
    for node in switches:
        node['crossbar'] = spec
    args.topology = args.output / (case['name'] + '.json')
    write_json(args.topology, topology)
    metrics = locality.run_case(args, case)
    folder = args.output / case['name']
    stats = {n['id']: replay(folder / n['id'], spec) for n in switches}
    return dict(name=case['name'], config=spec, switches=stats,
                phases=metrics['aggregate_phase'], flits=metrics['actual_flits_all_hops'],
                wall_seconds=metrics['wall_seconds'])


def workloads():
    cases = {c['name']: c for c in locality.cases()}
    for mode in ('fifo', 'voq'):
        for name, cycle, width, depth in [
                ('g0-o0-alternating-immediate', 1000, 16, 2),
                ('g0-o0-grouped-wait8', 1000, 16, 2),
                ('g4000-o48000-alternating-legacy', 750, 12, 1)]:
            case = dict(cases[name], name=f'{mode}-{name}')
            spec = dict(mode=mode, cycle_ps=cycle, beat_bytes=width, depth=depth)
            yield case, spec


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--gem5', type=Path, default=REPO / 'build/X86/gem5.opt')
    parser.add_argument('--timeout', type=float, default=120)
    args = parser.parse_args()
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=False)
    args.gem5 = args.gem5.resolve()
    results = []
    for case, spec in workloads():
        results.append(run(args, case, spec))
        write_json(args.output / 'verified.json', results)
    print(f'PASS: {len(results)} verified six-process trials')


if __name__ == '__main__':
    main()
