#!/usr/bin/env python3
"""Index completed experiments and plot two actual gem5 trade-offs."""
import hashlib
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
EXP = REPO / "output/experiments"


def read(path):
    return json.loads(path.read_text())


def main():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    sources = {
        "pool": EXP / "THLink-flit-system-20261210/pool/analysis.json",
        "shared": EXP / "THLink-flit-system-20261210/summary.json",
        "shared_long": EXP / "THLink-flit-system-long-20261210/summary.json",
        "dispatch": EXP / "THLink-flit-system-rxdispatch-20261210/summary.json",
        "dispatch_long": EXP / "THLink-flit-system-rxdispatch-long-20261210/summary.json",
        "calibration": EXP / "THLink-flit-calibration-20261210/summary.json",
        "policy": EXP / "THLink-flit-policy-20261210/findings.json",
        "linux": REPO / "output/validation/THLink-flit-fs-20261210/packed-link-validation.json",
    }
    data = {k: read(v) for k, v in sources.items()}
    for k in ("shared", "shared_long", "dispatch", "dispatch_long"):
        assert data[k]["verified"]
    assert data["linux"]["passed"]
    assert data["pool"]["cases"] == 40
    p = next(x for x in data["pool"]["figure_evidence"] if x["depth"] == 32)
    rows = {x["case"]: x for x in data["dispatch"]["cases"]}
    names = ["shared64-immediate-responses-first", "shared64-wait-32ns-responses-first",
             "shared64-critical-32ns-responses-first"]
    shared = [rows[n] for n in names]
    colors = ["#267b8a", "#b24547", "#70529a"]
    plt.rcParams.update({"font.size": 10, "axes.spines.top": False,
                        "axes.spines.right": False, "pdf.fonttype": 42,
                        "svg.fonttype": "none"})
    fig, axes = plt.subplots(1, 2, figsize=(12.5, 5.1))
    fig.subplots_adjust(left=.085, right=.985, bottom=.22, top=.78, wspace=.28)
    fig.suptitle("Actual gem5 / SimBricks: fewer FLITs can take longer",
                 fontsize=16, fontweight="bold", y=.98)
    fig.text(.5, .90, "Standard256B semantic slot engine; 8 ns/FLIT, 10 ns/link, 10 ns/switch; fixed native backend",
             ha="center", fontsize=9.5)
    for key, label, color in [("immediate", "Immediate", colors[0]),
                              ("wait8", "Wait 8 ns", "#ca9344"),
                              ("wait32", "Wait 32 ns", colors[1])]:
        i = p["policies"].index(key)
        x, y = p["actual_all_hop_flits"][i], p["read_batch_makespan_ns"][i]
        axes[0].scatter(x, y, s=90, color=color, zorder=3)
        axes[0].annotate(label, (x, y), xytext=(7, 9), textcoords="offset points")
    axes[0].set(title="Pool: two hosts, 96 full writes + 96 checked reads each",
                xlabel="Actual hop-FLITs (initial + write + read)",
                ylabel="Read batch makespan (ns)", xlim=(450, 1220), ylim=(680, 1140))
    for row, label, color in zip(shared, ["Immediate", "Wait 32 ns", "Critical, 32 ns"], colors):
        x, y = row["actual_flits_per_round"]["mean"], row["round_trip_ns"]["mean"]
        axes[1].scatter(x, y, s=90, color=color, zorder=3)
        axes[1].annotate(label, (x, y), xytext=(7, 9), textcoords="offset points")
    axes[1].set(title="Shared 64 B message: responses-first at host RX",
                xlabel="Actual hop-FLITs / application round", ylabel="Application round trip (ns)",
                xlim=(76, 96), ylim=(3050, 6250))
    for ax in axes:
        ax.grid(alpha=.22); ax.set_axisbelow(True)
    fig.text(.5, .035,
             "Left: timing packet source, depth32/class, no CPU/cache. Right: two TimingSimpleCPU / Classic WB hosts, 32 measured rounds.\n"
             "Shared receiver dispatch controlled; no BIConflict in these three cases. Closed-loop traffic, not identical offered traces.\n"
             "No hardware calibration, complete wire-bit codec, CRC/FEC or replay. FLIT totals count real model transmissions across all hops.",
             ha="center", va="bottom", fontsize=8.2)
    out = REPO / "doc/figures/THLink-flit-system-20261210"
    out.mkdir(parents=True, exist_ok=True)
    for extension in ("png", "pdf", "svg"):
        fig.savefig(out / f"research-overview.{extension}", dpi=180, bbox_inches="tight")
    plt.close(fig)
    index = {
        "date": "2026-12-10", "scope": "mixed evidence tiers, explicitly separated",
        "gem5_performance_runs": 40 + sum(data[k]["trials"] for k in
            ("shared", "shared_long", "dispatch", "dispatch_long")),
        "pool_cases": 40, "shared_primary": data["shared"]["trials"],
        "shared_long": data["shared_long"]["trials"],
        "dispatch_primary": data["dispatch"]["trials"],
        "dispatch_long": data["dispatch_long"]["trials"],
        "calibration_train": 18, "calibration_heldout": 702,
        "calibration_predictions": 3510, "standalone_production_policy_cases": 216,
        "linux_integration": data["linux"],
        "pool_evidence": p,
        "shared_controlled_evidence": shared,
        "source_sha256": {str(v.relative_to(REPO)): hashlib.sha256(v.read_bytes()).hexdigest()
                          for v in sources.values()},
        "notes": ["No sums across evidence tiers presented as system experiments",
                  "Semantic standard256B subset, not complete protocol conformance",
                  "Old and new binary revisions retained in per-run provenance",
                  "Single deterministic config execution is not hardware statistical confidence"],
    }
    (EXP / "THLink-flit-research-index-20261210.json").write_text(json.dumps(index, indent=2) + "\n")
    print(json.dumps({"gem5_performance_runs": index["gem5_performance_runs"],
                      "figure": str(out / "research-overview.png")}, indent=2))


if __name__ == "__main__":
    main()
