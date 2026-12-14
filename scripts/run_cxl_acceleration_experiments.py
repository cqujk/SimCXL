#!/usr/bin/env python3
"""Paired, trace-checked wall-clock measurements of six-process PBR runs."""
import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path
from statistics import median

from run_cxl_crossbar_experiments import REPO, run, workloads, write_json

VARIANTS = [('cycle', False), ('event', False), ('sparse', False), ('sparse', True)]


def signature(folder):
    """Ignore implementation work counts, never simulated timestamps or payloads."""
    streams = defaultdict(hashlib.sha256)
    paths = sorted(folder.glob('*/result.json'))
    if len(paths) != 6:
        raise ValueError(f'{folder}: expected six node results')
    for path in paths:
        name = path.parent.name
        result = json.loads(path.read_text())
        model = result['model']
        model['transport'].pop('gate_events')
        if 'crossbar' in model:
            model['crossbar'].pop('execution', None)  # absent on the microarchitecture branch
            for key in ('events', 'input_conflicts', 'output_conflicts', 'buffer_blocks'):
                model['crossbar'].pop(key)
        streams[name + ':result'].update(json.dumps(result, sort_keys=True).encode())
        with (path.parent / 'fabric.jsonl').open('rb') as trace:
            for line in trace:
                e = json.loads(line)
                # Inbound pumps on independent links may interleave differently.
                # Preserve global crossbar order and per-link RX and TX order.
                if e['event'].startswith('xbar_'):
                    stream = 'xbar'
                else:
                    direction = 'rx' if e['event'].endswith('_recv') else 'tx'
                    stream = f"{e['link']}:{direction}"
                streams[f'{name}:{stream}'].update(line)
    return {key: value.hexdigest() for key, value in streams.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--gem5', type=Path, default=REPO / 'build/X86/gem5.opt')
    parser.add_argument('--repeats', type=int, default=3)
    parser.add_argument('--reference', type=Path,
                        help='Also compare against run_cxl_crossbar_experiments.py output')
    parser.add_argument('--timeout', type=float, default=120)
    args = parser.parse_args()
    if args.repeats < 1 or not __debug__:
        parser.error('require positive repeats and enabled Python assertions')
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=False)
    args.gem5 = args.gem5.resolve()
    reference, rows = {}, []
    if args.reference:
        for case, _ in workloads():
            reference[case['name']] = signature(args.reference / case['name'])
    totals, callbacks = defaultdict(list), defaultdict(list)
    for trial in range(args.repeats):
        for engine, parallel in (VARIANTS if trial % 2 == 0 else VARIANTS[::-1]):
            variant = engine + ('-parallel' if parallel else '')
            args.parallel_start = parallel
            args.output = root / f'{trial}-{variant}'
            args.output.mkdir()
            wall, events = 0.0, 0
            for case, spec in workloads():
                name = case['name']
                record = run(args, case, dict(spec, execution=engine))
                if any(s['execution'] != engine for s in record['switches'].values()):
                    raise ValueError(f'{name}: wrong crossbar engine')
                sig = signature(args.output / name)
                expected = reference.setdefault(name, sig)
                if sig != expected:
                    diff = [k for k in sig.keys() | expected.keys() if sig.get(k) != expected.get(k)]
                    raise ValueError(f'{trial}/{variant}/{name}: changed semantics: {diff}')
                wall += record['wall_seconds']
                events += sum(s['events'] for s in record['switches'].values())
                rows.append(dict(trial=trial, variant=variant, **record))
                write_json(root / 'verified.json', rows)
            totals[variant].append(wall)
            callbacks[variant].append(events)
            print(f'{trial} {variant}: {wall:.4f}s, {events} crossbar events', flush=True)
    summary = {k: dict(wall_seconds=v, crossbar_events=callbacks[k], median_seconds=median(v),
                       speedup=median(totals['cycle']) / median(v)) for k, v in totals.items()}
    write_json(root / 'signatures.json', reference)
    write_json(root / 'summary.json', summary)
    print(json.dumps(summary, indent=2))


if __name__ == '__main__':
    main()
