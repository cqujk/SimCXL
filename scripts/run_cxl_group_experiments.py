#!/usr/bin/env python3
"""Compare four permission partitions and isolate the handoff line from flags."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import csv
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / 'tests/simbricks/cxl_shared_timing_runner.py'


def measure(case):
    layout, delay, rounds, base = case
    out = base / f'{layout}-{delay}'
    cmd = [sys.executable, str(RUNNER), '--four-hosts', layout, '--rounds', str(rounds),
           '--policy', 'shared-first', '--queue-depth', '8', '--different-hpa',
           '--cell-voq', '--trace', '--root-lookup-ps', str(delay), '--output', str(out)]
    with out.with_suffix('.log').open('w') as log:
        subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, check=True)
    result = json.loads((out / 'summary.json').read_text())
    mem = result['devices']['mem2']
    d = mem['dcoh']
    link = mem['transport']['links'][0]
    # Device events carry the decoded backend line in aux, not the host HPA.
    events = Counter()
    writers = []
    with (out / 'mem2/fabric.jsonl').open() as trace:
        for line in trace:
            ev = json.loads(line)
            if ev.get('aux') != mem['backend_base']:
                continue
            events[ev['event']] += 1
            if ev['event'] == 'device_dcoh_grant' and ev['exclusive']:
                writers.append(ev['ld_id'])
    if not result['verified'] or writers != [0, 1, 2, 3] * rounds:
        raise RuntimeError(f'{out}: unexpected handoff order {writers}')
    row = dict(layout=layout, root_ps=delay, rounds=rounds, roi_ps=result['group_roi_ticks'])
    for key in ('coherent_requests', 'root_lookups', 'group_hits', 'group_x_hits',
                'group_revokes', 'group_acks', 'bisnp_sent', 'local_bis', 'remote_bis',
                'writebacks_during_bi', 'bi_inflight'):
        row[key] = d[key]
    row.update(early=result['early_conflicts'], late=result['late_conflicts'],
               tx_flits=link['actual_flits_sent'], rx_flits=link['actual_flits_received'],
               ring_root=events['device_root_lookup'], ring_hits=events['device_group_hit'],
               ring_bi=events['device_bisnp'], ring_x=len(writers))
    print(out.name, 'PASS', row['roi_ps'], 'ps', flush=True)
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--rounds', type=int, default=8)
    parser.add_argument('--jobs', type=int, default=2)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    cases = [(layout, delay, args.rounds, args.output) for delay in (0, 50000)
             for layout in ('flat', 'pairs', 'striped', 'single')]
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        rows = list(pool.map(measure, cases))
    with (args.output / 'results.csv').open('w', newline='') as output:
        writer = csv.DictWriter(output, fieldnames=rows[0].keys(), lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)


if __name__ == '__main__':
    main()
