#!/usr/bin/env python3
"""Plot the isolated semantic slot reference; these are not gem5 results.

Run with a Python environment containing matplotlib. The independent runner
owns the measurements and assertions; this script checks accounting identities
and reports the exact scope alongside every exported figure.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import MaxNLocator


REPO = Path(__file__).resolve().parents[1]
DEFAULT_DATA = REPO / "output/experiments/THLink-flit-reference-20261210"
DEFAULT_FIGURES = REPO / "doc/figures/THLink-flit-reference-20261210"
FORMATS = ("hbr", "pbr-zero-tail", "pbr-g-required")
COLOR = {"hbr": "#287d8e", "pbr-zero-tail": "#6e9a47",
         "pbr-g-required": "#be6637"}
LABEL = {"hbr": "HBR, CKID 0x100",
         "pbr-zero-tail": "PBR H14-eligible, CKID 0",
         "pbr-g-required": "PBR G14-required, CKID 0x100"}
SCOPE = "Isolated slot microbenchmark (not gem5)"

plt.rcParams.update({
    "font.family": "DejaVu Sans", "font.size": 10,
    "axes.titlesize": 11, "axes.labelsize": 10,
    "axes.spines.top": False, "axes.spines.right": False,
    "axes.grid": True, "grid.alpha": 0.22, "axes.axisbelow": True,
    "legend.fontsize": 8, "legend.frameon": False,
    "savefig.dpi": 190, "pdf.fonttype": 42, "svg.fonttype": "none",
})


def load(path):
    return json.loads(path.read_text())


def relative(path):
    try:
        return str(path.resolve().relative_to(REPO))
    except ValueError:
        return str(path.resolve())


def one(rows, **fields):
    found = [r for r in rows if all(r.get(k) == v for k, v in fields.items())]
    if len(found) != 1:
        raise ValueError(f"Expected one row for {fields}, found {len(found)}")
    return found[0]


def latency_key(rows):
    # Keep historical exports readable while recording which terminology was
    # actually loaded. Old completion values never represented device Cmp.
    if all("mean_reassembly_ns" in r for r in rows):
        return "mean_reassembly_ns"
    if all("mean_completion_ns" in r for r in rows):
        return "mean_completion_ns"
    raise ValueError("Missing consistent arrival-to-reassembly metric")


def check_accounting(datasets):
    checks = {}
    for name in ("arrival_timeout", "burst_boundaries", "partial_write"):
        rows = datasets[name]
        for r in rows:
            assert r["wire_bytes"] == 256 * r["flits"]
            assert abs(r["wire_bytes_per_message"] * r["messages"] - r["wire_bytes"]) < 1e-6
            assert abs(r["useful_wire_efficiency"] * r["wire_bytes"] - r["useful_bytes"]) < 1e-6
            assert r["data_bytes"] == 64 * r["messages"]
            assert "checked" in r["validation"]
            if not r["rollover"]:
                assert r["flits_with_carry_out"] == 0
                assert r["flits_with_carry_in"] == 0
        checks[name] = {"rows": len(rows), "accounting": "PASS",
                        "runner_validation": sorted({r["validation"] for r in rows})}
    for r in datasets["egress_fanout"]:
        assert abs(r["wire_amplification"] - r["egress_flits"] / r["ingress_flits"]) < 1e-12
        assert r["meaning"] == "batch_wire_accounting_not_switch_latency"
    checks["egress_fanout"] = {"rows": len(datasets["egress_fanout"]),
                                "accounting": "PASS"}
    return checks


def figure_base(subtitle, footer):
    fig, axes = plt.subplots(2, 2, figsize=(12.8, 8.7))
    fig.subplots_adjust(left=.085, right=.985, bottom=.125, top=.86,
                        hspace=.47, wspace=.25)
    fig.suptitle(SCOPE, fontsize=16, fontweight="bold", y=.975)
    fig.text(.5, .925, subtitle, ha="center", fontsize=10, color="#444444")
    fig.text(.5, .025, footer, ha="center", va="bottom", fontsize=8.2,
             color="#444444", linespacing=1.6)
    return fig, axes


def arrival_burst_figure(datasets, metric):
    rows = datasets["arrival_timeout"]
    fig, ax = figure_base(
        "Standard 256 B; 15 semantic slots; 32 GB/s; single RwD headers; MDH disabled",
        "A/B: 768 full writes; deterministic arrivals; plotted gaps do not overload the slot model. "
        "Timeout is a coalescing deadline, not ACK CFT.\n"
        "C/D: equal CKID 0x100 for HBR and G14-required PBR; TSP/key context assumed; "
        "no crypto-cost difference. No backend, Cmp, credits, replay or hardware calibration.")
    for gap, color in [(8, "#287d8e"), (16, "#be6637"), (32, "#785a9c")]:
        selected = sorted([r for r in rows if r["interarrival_ns"] == gap],
                          key=lambda r: r["timeout_ns"])
        for panel, field in [(ax[0, 0], metric), (ax[0, 1], "wire_bytes_per_message")]:
            panel.plot([r["timeout_ns"] for r in selected], [r[field] for r in selected],
                       marker="o", markersize=4, color=color, label=f"{gap} ns arrival gap")
    ax[0, 0].set(title="A. Aggregation delays data reassembly", xlabel="Coalescing timeout (ns)",
                 ylabel="Mean arrival-to-reassembly (ns)", ylim=(0, 44))
    ax[0, 0].legend(loc="upper left")
    ax[0, 1].set(title="B. Aggregation reduces transmitted bytes", xlabel="Coalescing timeout (ns)",
                 ylabel="Wire bytes / message", ylim=(65, 280))
    ax[0, 1].set_yticks([85.3333333333, 128, 256], ["85.3", "128", "256"])
    ax[0, 1].legend(loc="upper right")
    bursts = datasets["burst_boundaries"]
    for col, modified, title in [(0, 64, "C. Full writes: burst boundary steps"),
                                  (1, 8, "D. 8 B partial writes: data + BE")]:
        panel = ax[1, col]
        for fmt in ("hbr", "pbr-g-required"):
            for roll in (False, True):
                selected = sorted([r for r in bursts if r["link_format"] == fmt
                    and r["rollover"] == roll and r["burst_messages"] <= 36
                    and r["useful_bytes"] == modified * r["messages"]],
                    key=lambda r: r["burst_messages"])
                panel.step([r["burst_messages"] for r in selected],
                           [r["flits"] for r in selected], where="mid",
                           color=COLOR[fmt], linestyle="-" if roll else "--",
                           linewidth=1.8 if roll else 1.4,
                           label=f"{'HBR' if fmt == 'hbr' else 'PBR G14'}; rollover {'on' if roll else 'off'}")
        panel.set(title=title, xlabel="Simultaneously available messages", ylabel="Transmitted 256 B FLITs",
                  xlim=(.5, 36.5), ylim=(0, 19.5))
        panel.yaxis.set_major_locator(MaxNLocator(integer=True, nbins=5))
        panel.legend(loc="upper left", ncols=1)
    return fig


def partial_fanout_figure(datasets):
    fig, ax = figure_base(
        "Partial-write byte accounting and offline egress-batch repacking",
        "A/B: 768 messages; rollover enabled; 1–63 modified bytes still carry 64 B data + one BE slot. "
        "64 B uses MemWr (no BE).\n"
        "C/D: denominator is HBR ingress bytes. G14 format overhead is included. "
        "Fanout counts physical egresses, not only destination IDs. No switch latency is modeled.")
    partial = datasets["partial_write"]
    byte_counts = sorted({r["modified_bytes"] for r in partial})
    # A categorical x-axis distinguishes the adjacent 63 B / 64 B opcode
    # boundary without implying a continuous sweep over unmeasured sizes.
    for fmt in FORMATS:
        selected = [one(partial, link_format=fmt, modified_bytes=n) for n in byte_counts]
        style = dict(color=COLOR[fmt], label=LABEL[fmt],
                     linestyle="--" if fmt == "pbr-zero-tail" else "-",
                     marker="s" if fmt == "pbr-zero-tail" else "o",
                     markerfacecolor="none" if fmt == "pbr-zero-tail" else COLOR[fmt],
                     markersize=5 if fmt == "pbr-zero-tail" else 3.8)
        ax[0, 0].plot(range(len(byte_counts)), [r["wire_bytes_per_message"] for r in selected], **style)
        ax[0, 1].plot(range(len(byte_counts)), [100 * r["useful_wire_efficiency"] for r in selected], **style)
    for panel in ax[0]:
        panel.set_xticks(range(len(byte_counts)), [str(n) for n in byte_counts])
        panel.set_xlabel("Modified bytes / 64 B line (measured cases)")
        panel.axvline(6.5, color="#777777", linewidth=.8, linestyle=":")
    ax[0, 0].set(title="A. Small writes retain the full data payload", ylabel="Wire bytes / message",
                 ylim=(76, 116))
    ax[0, 0].legend(loc="lower left")
    ax[0, 1].set(title="B. Useful-byte efficiency, including framing", ylabel="Modified bytes / wire bytes (%)",
                 ylim=(0, 82))
    ax[0, 1].legend(loc="upper left")
    fanout = datasets["egress_fanout"]
    for col, burst in enumerate((12, 96)):
        panel = ax[1, col]
        for fmt in ("pbr-zero-tail", "pbr-g-required"):
            for distinct in (False, True):
                selected = sorted([r for r in fanout if r["burst_messages"] == burst
                    and r["link_format"] == fmt
                    and r["physical_egresses"] == (r["destinations"] if distinct else 1)],
                    key=lambda r: r["destinations"])
                panel.plot([r["destinations"] for r in selected],
                           [r["wire_amplification"] for r in selected],
                           color=COLOR[fmt], marker="o" if distinct else ".", markersize=4,
                           linestyle="-" if distinct else "--",
                           label=f"{'H14 eligible' if fmt == 'pbr-zero-tail' else 'G14 required'}; "
                                 + ("one egress / destination" if distinct else "all share one FPort"))
        panel.set(title=f"{'C' if col == 0 else 'D'}. {burst}-message batch: offline wire accounting",
                  xlabel="Destination count", ylabel="Egress / ingress wire bytes",
                  xticks=[1, 2, 3, 4, 6, 8, 12])
        panel.legend(loc="upper left")
        panel.set_ylim((.92, 3.25) if burst == 12 else (.98, 1.34))
    return fig


def findings(datasets, metric):
    arrival = datasets["arrival_timeout"]
    partial = datasets["partial_write"]
    burst = datasets["burst_boundaries"]
    fanout = datasets["egress_fanout"]
    arrival_pair = [one(arrival, interarrival_ns=16.0, timeout_ns=t) for t in (0.0, 32.0)]
    boundary = []
    for modified in (64, 8):
        for fmt in ("hbr", "pbr-g-required"):
            off, on = [one([r for r in burst if r["useful_bytes"] == modified * r["messages"]],
                burst_messages=96, link_format=fmt, rollover=v) for v in (False, True)]
            boundary.append({"modified_bytes": modified, "link_format": fmt,
                             "ckid": on["ckid"], "messages": 96,
                             "flits_rollover_off": off["flits"], "flits_rollover_on": on["flits"],
                             "wire_reduction_fraction": 1 - on["flits"] / off["flits"],
                             "flits_with_carry_out": on["flits_with_carry_out"]})
    return {
        "arrival_timeout_example": {
            "interarrival_ns": 16, "messages": 768,
            "timeout_ns": [r["timeout_ns"] for r in arrival_pair],
            "wire_bytes_per_message": [r["wire_bytes_per_message"] for r in arrival_pair],
            "mean_arrival_to_reassembly_ns": [r[metric] for r in arrival_pair],
            "wire_reduction_fraction": 1 - arrival_pair[1]["wire_bytes"] / arrival_pair[0]["wire_bytes"]},
        "rollover_96_message_examples": boundary,
        "partial_write_8B_examples": [{k: r[k] for k in (
            "link_format", "ckid", "messages", "flits", "wire_bytes_per_message",
            "useful_wire_efficiency")} for r in partial if r["modified_bytes"] == 8],
        "partial_payload_rule": "All measured 1..63 B MemWrPtl cases carry 64 B data plus one BE slot; 64 B uses MemWr without BE.",
        "fanout_examples": [r for r in fanout if r["burst_messages"] in (12, 96)
                            and r["destinations"] in (1, 3, 8, 12)],
        "overloaded_arrival_rows": [{k: r.get(k) for k in (
            "interarrival_ns", "timeout_ns", "finite_messages", "offered_data_GBps",
            "baseline_offered_over_capacity", "slot_offered_over_capacity")} for r in arrival
            if r.get("baseline_offered_over_capacity") or r.get("slot_offered_over_capacity")],
        "fanout_interpretation": "Integer packing and batch partition boundaries cause nonmonotonic overhead; a shared next physical FPort need not split by destination. Format overhead is included; no switch latency inference.",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--figures", type=Path, default=DEFAULT_FIGURES)
    args = parser.parse_args()
    names = ("arrival_timeout", "burst_boundaries", "partial_write", "egress_fanout")
    datasets = {name: load(args.data / f"{name}.json") for name in names}
    provenance = load(args.data / "provenance.json")
    checks = check_accounting(datasets)
    metric = latency_key(datasets["arrival_timeout"])
    args.figures.mkdir(parents=True, exist_ok=True)
    output_figures = []
    for name, figure in (
        ("arrival-burst", arrival_burst_figure(datasets, metric)),
        ("partial-fanout", partial_fanout_figure(datasets)),
    ):
        for suffix in ("png", "pdf", "svg"):
            path = args.figures / f"{name}.{suffix}"
            figure.savefig(path, bbox_inches="tight")
            output_figures.append(relative(path))
        plt.close(figure)
    source_paths = [args.data / f"{n}.json" for n in (*names, "provenance")]
    analysis = {
        "kind": "isolated_slot_reference_analysis_NOT_gem5",
        "scope_label": SCOPE,
        "metric_key_loaded": metric,
        "latency_meaning": "Arrival to receipt and complete DATA/BE reassembly; not MemWr completion (no backend or Cmp)",
        "scope": provenance,
        "checks": checks,
        "source_sha256": {relative(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in source_paths},
        "analyzer_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "figures": output_figures,
        "findings": findings(datasets, metric),
        "limitations": [
            "Independent deterministic semantic-slot microbenchmark, not integrated gem5 evaluation.",
            "No wire-bit codec, 68B/LOpt/HS/DRS/MDH, credits, errors/replay, CPU workload, DCOH/BI or hardware calibration.",
            "No steady-state claim for finite bursts whose offered load exceeds modeled capacity.",
            "Coalescing timeout is an implementation policy, not the ACK CFT timer.",
            "Fanout is offline egress-batch wire accounting, not an implementation of switch arbitration or pipeline timing.",
            "PBR G14-required examples assume a configured TSP/CKID context; PBR H14-eligible remains a separate conditional case.",
        ],
    }
    path = args.data / "analysis.json"
    path.write_text(json.dumps(analysis, indent=2) + "\n")
    print(json.dumps({"analysis": relative(path), "figures": output_figures,
                      "checks": checks, "metric": metric}, indent=2))


if __name__ == "__main__":
    main()
