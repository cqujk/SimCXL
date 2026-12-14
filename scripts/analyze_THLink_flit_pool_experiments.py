#!/usr/bin/env python3
"""Plot actual gem5 timing-packet FLIT pool experiments, not CPU applications."""
import argparse
import hashlib
import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

REPO = Path(__file__).resolve().parents[1]
POLICIES = ["legacy", "immediate", "wait8", "wait32", "slot-aware32"]
LABELS = ["Legacy", "Packed\n0 ns", "Packed\n8 ns", "Packed\n32 ns", "Slot-aware\n32 ns"]


def get_case(measurements, n, depth, size, policy):
    found = [m for m in measurements if m["per_host_phase"][0]["transactions"] == n
             and m["per_host_phase"][0]["depth"] == depth
             and m["per_host_phase"][0]["access_size"] == size
             and m["per_host_phase"][0]["policy"] == policy]
    assert len(found) == 1
    return found[0]


def phase(case, label):
    return next(row for row in case["aggregate_phase"] if row["phase"] == label)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=REPO / "output/experiments/THLink-flit-system-20261210/pool")
    parser.add_argument("--figures", type=Path, default=REPO / "doc/figures/THLink-flit-system-20261210")
    args = parser.parse_args()
    measurements = json.loads((args.data / "measurements.json").read_text())
    assert len(measurements) == 40
    plt.rcParams.update({"font.size": 10, "axes.spines.top": False,
                         "axes.spines.right": False, "axes.grid": True,
                         "grid.alpha": .2, "pdf.fonttype": 42, "svg.fonttype": "none"})
    fig, axes = plt.subplots(2, 2, figsize=(12, 8.2))
    fig.subplots_adjust(left=.085, right=.985, bottom=.14, top=.85,
                        hspace=.45, wspace=.28)
    fig.suptitle("Actual gem5 / SimBricks: slot packing and outstanding traffic", y=.98,
                 fontsize=15, fontweight="bold")
    fig.text(.5, .925, "2 hosts / 2 switches / 2 Type-3 devices; 96 writes then 96 reads per host; 64 B accesses",
             ha="center", fontsize=10)
    evidence = []
    for depth, color in [(8, "#287d8e"), (32, "#bd6636")]:
        cases = [get_case(measurements, 96, depth, 64, policy) for policy in POLICIES]
        wire = [c["actual_flits_all_hops"] for c in cases]
        write = [phase(c, "write")["makespan_ns"] for c in cases]
        read = [phase(c, "read")["makespan_ns"] for c in cases]
        for ax, values in ((axes[0, 0], wire), (axes[0, 1], write), (axes[1, 0], read)):
            ax.plot(range(5), values, color=color, marker="o", label=f"Per-class depth {depth}")
            ax.set_xticks(range(5), LABELS)
        axes[1, 1].plot(wire, read, color=color, marker="o", label=f"Depth {depth}")
        for i in range(4):
            axes[1, 1].annotate(["Legacy", "0 ns", "8 ns", "32 ns"][i],
                                (wire[i], read[i]), xytext=(3, 5), textcoords="offset points",
                                fontsize=8, color=color)
        evidence.append({"depth": depth, "policies": POLICIES,
                         "actual_all_hop_flits": wire,
                         "write_batch_makespan_ns": write,
                         "read_batch_makespan_ns": read})
    axes[0, 0].set(title="A. Actual FLIT traffic falls with coalescing", ylabel="256 B FLITs across all hops")
    axes[0, 1].set(title="B. Complete write-response batch", ylabel="Batch makespan (ns)")
    axes[1, 0].set(title="C. Complete read-response batch", ylabel="Batch makespan (ns)")
    axes[1, 1].set(title="D. Fewer FLITs can take longer", xlabel="Actual all-hop FLITs",
                   ylabel="Read batch makespan (ns)")
    for ax in axes.flat:
        ax.legend(frameon=False, fontsize=8)
    fig.text(.5, .035,
             "Synthetic timing source; request acceptance to full gem5 response, not CPU application latency.\n"
             "8 ns / FLIT in every mode; native Type-3 SimpleMemory 30 ns; explicit response retry 7 ns.\n"
             "Traffic includes initial, write and read phases; per-class depths produce peaks of 16 / 64 outstanding requests per host.",
             ha="center", fontsize=8.5, color="#444444")
    args.figures.mkdir(parents=True, exist_ok=True)
    figures = []
    for ext in ("png", "pdf", "svg"):
        path = args.figures / ("pool-overview." + ext)
        fig.savefig(path, bbox_inches="tight", dpi=180)
        figures.append(str(path))
    plt.close(fig)
    immediate = get_case(measurements, 96, 32, 64, "immediate")
    wait = get_case(measurements, 96, 32, 64, "wait32")
    summary = {"kind": "actual_gem5_SimBricks_pool_FLIT_analysis",
        "not_CPU_application": True, "cases": len(measurements), "figure_evidence": evidence,
        "immediate_to_wait32_depth32_n96_64B": {
            "hop_flit_reduction_fraction": 1 - wait["actual_flits_all_hops"] / immediate["actual_flits_all_hops"],
            "read_batch_increase_fraction": phase(wait, "read")["makespan_ns"] / phase(immediate, "read")["makespan_ns"] - 1,
            "write_batch_increase_fraction": phase(wait, "write")["makespan_ns"] / phase(immediate, "write")["makespan_ns"] - 1},
        "slot_aware_result": "Identical to FIFO32 in this phase-separated private workload; no demonstrated slot-aware benefit",
        "8B_caveat": "Access size also changes backend packet granularity and arrival timing; cross-size performance differences are not isolated BE cost",
        "counter_caveat": "Old model.flits_sent is a semantic-message count; transport.actual_flits_sent is the actual packed FLIT count",
        "measurements_sha256": hashlib.sha256((args.data / "measurements.json").read_bytes()).hexdigest(),
        "figures": figures}
    (args.data / "analysis.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
