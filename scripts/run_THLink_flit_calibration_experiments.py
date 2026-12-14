#!/usr/bin/env python3
"""Frozen-calibration/OOD experiments on the isolated RwD slot reference.

NOT gem5, NOT hardware calibration, NOT a complete THLink model. A fixed class
wire cost is trained only on simultaneous large homogeneous bursts, then
tested on different burst lengths, arrival processes and physical egress
partitions. Mean/P99 refer only to DATA/BE reassembly, never MemWr completion.
"""

import argparse
import csv
import hashlib
import importlib.util
import json
import math
import platform
import random
import sys
from collections import defaultdict
from dataclasses import asdict
from pathlib import Path
from statistics import mean


REPO = Path(__file__).resolve().parents[1]
REFERENCE = REPO / "scripts/run_THLink_flit_microexperiments.py"
BW = 32.0
FORMATS = ("hbr", "pbr-zero-tail", "pbr-g-required")
MODELS = ("one-message-256B", "continuous-semantic-bytes",
          "calibrated-full-only", "calibrated-by-class",
          "calibrated-class-batch-rounding")


def load_reference():
    spec = importlib.util.spec_from_file_location("THLink_slot_reference", REFERENCE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


ref = load_reference()


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def cls(msg):
    return "partial" if msg.partial else "full"


def percentile(values, p):
    v = sorted(values)
    return v[max(0, math.ceil(len(v)*p)-1)]


def exact(messages, fmt):
    """Independent physical egresses, each preserving its offered trace.

    These arrivals are defined directly at egress TX queues; no ingress
    parsing/crossbar/causal packet forwarding is implied by this function.
    """
    groups = defaultdict(list)
    for msg in messages:
        groups[msg.egress].append(msg)
    results = [ref.simulate(group, fmt, bandwidth_gbps=BW,
                           ckid=0x100 if fmt == "hbr" else None)
               for group in groups.values()]
    return {
        "messages": len(messages), "physical_egresses": len(groups),
        "wire_bytes": sum(r["wire_bytes"] for r in results),
        "flits": sum(r["flits"] for r in results),
        "wire_bytes_per_message": sum(r["wire_bytes"] for r in results)/len(messages),
        "mean_reassembly_ns": sum(r["mean_reassembly_ns"]*r["messages"]
                                  for r in results)/len(messages),
        # A weighted average of per-egress P99s is not a pooled P99. Omit
        # aggregate P99 when multiple ports are present instead of inventing it.
        "p99_reassembly_ns": results[0]["p99_reassembly_ns"] if len(groups) == 1 else None,
        "flits_with_carry_out": sum(r["flits_with_carry_out"] for r in results),
        "elapsed_ns": max(r["elapsed_ns"] + min(m.arrival_ns for m in g)
                          for r, g in zip(results, groups.values()))
                      - min(m.arrival_ns for m in messages),
        "validation": "isolated_reference_oracle_passed_for_every_egress",
    }


def calibrated_proxy(messages, fmt, models, model):
    params = models[fmt]
    queues = defaultdict(list)
    for msg in messages:
        queues[msg.egress].append(msg)
    latency = []
    wire = 0.0
    if model == "one-message-256B":
        costs = dict(full=256.0, partial=256.0)
    elif model == "continuous-semantic-bytes":
        header_bytes = 13.0 if fmt == "hbr" else 15.5
        # Full semantic header bits +64B data+64bit BE; this model knowingly
        # omits SlotFmt, physical overhead and trailer/padding granularity.
        costs = dict(full=64 + header_bytes, partial=64 + header_bytes + 8)
    elif model == "calibrated-full-only":
        costs = dict.fromkeys(("full", "partial"), params["full"]["wire_B_per_message"])
    else:
        costs = {c: params[c]["wire_B_per_message"] for c in ("full", "partial")}

    for group in queues.values():
        end = 0.0
        for msg in sorted(group, key=lambda x: (x.arrival_ns, x.tag)):
            cost = costs[cls(msg)]
            wire += cost
            end = max(end, msg.arrival_ns) + cost/BW
            offset = 0.0
            if model.startswith("calibrated"):
                c = "full" if model == "calibrated-full-only" else cls(msg)
                offset = params[c]["mean_receive_offset_ns"]
            latency.append(end - msg.arrival_ns + offset)

    wire_only_model = False
    if model == "calibrated-class-batch-rounding":
        # Stronger, explicit abstraction: use the externally specified set of
        # messages available at the same instant, PER PHYSICAL EGRESS, and
        # round their summed calibrated cost to whole FLITs. It has no slot
        # state, rollover or interactions between successive arrival batches.
        # We report only its byte prediction, because the above serial proxy
        # does not implement its batching/release semantics.
        batches = defaultdict(list)
        for msg in messages:
            batches[msg.egress, msg.arrival_ns].append(msg)
        wire = sum(256*math.ceil(sum(costs[cls(m)] for m in g)/256 - 1e-12)
                   for g in batches.values())
        wire_only_model = True

    return {
        "wire_bytes": wire,
        "equivalent_flits": wire/256,
        "mean_reassembly_ns": None if wire_only_model else mean(latency),
        "p99_reassembly_ns": None if wire_only_model or len(queues) > 1 else percentile(latency, .99),
        "prediction_scope": "wire-only, explicit equal-arrival batches" if wire_only_model else
                            "FIFO byte-service + fitted receive offset (if calibrated)",
    }


def train():
    models, rows, ids = {}, [], set()
    for fmt in FORMATS:
        models[fmt] = {}
        for useful in (64, 8):
            category = "full" if useful == 64 else "partial"
            reference = []
            for n in (420, 840, 1680):
                case_id = f"train/{fmt}/{category}/n{n}"
                ids.add(case_id)
                messages = [ref.Message(i, useful_bytes=useful) for i in range(n)]
                observed = exact(messages, fmt)
                reference.append(observed)
                rows.append(dict(case_id=case_id, split="train", format=fmt,
                                 opcode_class=category, **observed))
            byte_cost = sum(r["wire_bytes"] for r in reference)/sum(r["messages"] for r in reference)
            # Service cost comes from wire count, NOT a fit to held-out
            # latency. Offset fits the training mean reassembly residual.
            offsets = [r["mean_reassembly_ns"] - byte_cost/BW*(r["messages"]+1)/2
                       for r in reference]
            offset = mean(offsets)
            models[fmt][category] = {
                "wire_B_per_message": byte_cost,
                "service_ns_per_message": byte_cost/BW,
                "mean_receive_offset_ns": offset,
                "offset_train_range_ns": [min(offsets), max(offsets)],
                "training_cases": 3,
                "training_messages": sum(r["messages"] for r in reference),
                "training_condition": "all available at t=0, one egress, homogeneous, timeout=0",
            }
    return models, rows, ids


def build_trace(case):
    n = case["n"]
    kind = case["family"]
    if kind == "mixed":
        count = round(n*case["partial_fraction"])
        useful = [8]*count + [64]*(n-count)
        if case["order"] == "shuffled":
            random.Random(case["seed"]).shuffle(useful)
        elif case["order"] == "alternating":
            # Build the exactly specified proportion by cumulative count.
            useful = [8 if math.floor((i+1)*count/n) > math.floor(i*count/n)
                      else 64 for i in range(n)]
    else:
        useful = [case.get("useful", 64)]*n
    result = []
    dest_order = list(range(n))
    if case.get("placement") == "shuffled":
        random.Random(case["seed"]).shuffle(dest_order)
    for i in range(n):
        if kind == "periodic_burst":
            arrival = (i//case["burst_size"])*case["period_ns"]
        else:
            arrival = i*case.get("gap_ns", 0.0)
        ports = case.get("ports", 1)
        if case.get("placement") == "grouped":
            egress = min(ports-1, i//math.ceil(n/ports))
        else:
            egress = dest_order[i] % ports
        result.append(ref.Message(i, float(arrival), useful[i], egress))
    return result


def cases():
    result = []
    for fmt in FORMATS:
        for useful in (8, 64):
            for n in range(1, 25):
                result.append(dict(family="small_burst", format=fmt, n=n, useful=useful))
            for gap in (4., 8., 16., 32., 64.):
                result.append(dict(family="sparse", format=fmt, n=120, useful=useful, gap_ns=gap))
            for burst in (1, 2, 3, 4, 7, 12, 24):
                result.append(dict(family="periodic_burst", format=fmt, n=240,
                                   useful=useful, burst_size=burst, period_ns=128.))
        for ratio in (.25, .5, .75):
            for gap in (0., 4., 16.):
                for order, seed in (("grouped", 0), ("alternating", 0),
                                    ("shuffled", 11), ("shuffled", 29)):
                    result.append(dict(family="mixed", format=fmt, n=240,
                                       partial_fraction=ratio, gap_ns=gap,
                                       order=order, seed=seed))
        for n in (12, 96, 240):
            for ports in (1, 2, 3, 4, 6, 8, 12):
                for gap in (0., 4., 16.):
                    for placement in ("round_robin", "grouped"):
                        result.append(dict(family="egress_locality", format=fmt, n=n,
                                           useful=64, gap_ns=gap, ports=ports,
                                           placement=placement))
    return result


def percentage_error(predicted, actual):
    return (predicted/actual-1)*100 if predicted is not None and actual else None


def evaluate(models, training_ids):
    observed_rows, predictions = [], []
    trace_hashes = {}
    for index, config in enumerate(cases()):
        case_id = f"test/{index:04}/{config['family']}"
        assert case_id not in training_ids
        messages = build_trace(config)
        trace_blob = json.dumps([asdict(m) for m in messages], sort_keys=True).encode()
        trace_sha = hashlib.sha256(trace_blob).hexdigest()
        trace_hashes[case_id] = trace_sha
        observed = exact(messages, config["format"])
        row = dict(case_id=case_id, split="heldout", trace_sha256=trace_sha,
                   **config, **observed)
        observed_rows.append(row)
        for model in MODELS:
            prediction = calibrated_proxy(messages, config["format"], models, model)
            predictions.append(dict(
                case_id=case_id, family=config["family"], format=config["format"],
                trace_sha256=trace_sha, model=model, n=config["n"],
                predicted_wire_bytes=prediction["wire_bytes"],
                predicted_equivalent_flits=prediction["equivalent_flits"],
                observed_wire_bytes=observed["wire_bytes"],
                observed_flits=observed["flits"],
                wire_error_pct=percentage_error(prediction["wire_bytes"], observed["wire_bytes"]),
                predicted_mean_reassembly_ns=prediction["mean_reassembly_ns"],
                observed_mean_reassembly_ns=observed["mean_reassembly_ns"],
                mean_reassembly_error_pct=percentage_error(prediction["mean_reassembly_ns"],
                                                          observed["mean_reassembly_ns"]),
                prediction_scope=prediction["prediction_scope"],
                baseline_overload_warning="finite traces; no steady-state latency inferred",
            ))
    return observed_rows, predictions, trace_hashes


def summary(observations, predictions, models):
    result = []
    for family in sorted({p["family"] for p in predictions}):
        for fmt in FORMATS:
            for model in MODELS:
                selected = [r for r in predictions if r["family"] == family and
                            r["format"] == fmt and r["model"] == model]
                lat = [r["mean_reassembly_error_pct"] for r in selected
                       if r["mean_reassembly_error_pct"] is not None]
                result.append(dict(
                    family=family, format=fmt, model=model, cases=len(selected),
                    mean_absolute_wire_error_pct=mean(abs(r["wire_error_pct"]) for r in selected),
                    max_absolute_wire_error_pct=max(abs(r["wire_error_pct"]) for r in selected),
                    mean_signed_wire_error_pct=mean(r["wire_error_pct"] for r in selected),
                    mean_absolute_reassembly_error_pct=mean(abs(x) for x in lat) if lat else None,
                ))
    return result


def examples(observations, predictions):
    def select(**fields):
        rows = [r for r in observations if all(r.get(k) == v for k,v in fields.items())]
        assert len(rows) == 1, (fields, len(rows))
        row = rows[0]
        return {"observation": row,
                "predictions": [p for p in predictions if p["case_id"] == row["case_id"]]}
    return {
        "counting_abstraction_succeeds": [select(family="small_burst",format="hbr",n=n,useful=64)
                                          for n in (1,2,3,4,12)],
        "arrival_shape_changes_wire": [select(family="sparse",format="hbr",n=120,useful=64,gap_ns=g)
                                       for g in (4.,16.,64.)],
        "same_counts_different_egress_temporal_locality": [select(
            family="egress_locality",format="hbr",n=96,ports=4,gap_ns=4.,placement=p)
            for p in ("round_robin","grouped")],
        "mix_cost_calibration_succeeds_on_large_bursts": [select(
            family="mixed",format="hbr",n=240,gap_ns=0.,partial_fraction=p,order="alternating",seed=0)
            for p in (.25,.5,.75)],
    }


def csv_write(path, rows):
    fields = list(dict.fromkeys(key for row in rows for key in row))
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def plots(output, observations, predictions):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return []
    fig, axes = plt.subplots(2, 2, figsize=(12, 8.6))
    fig.subplots_adjust(top=.85, bottom=.14, hspace=.45, wspace=.28)
    fig.suptitle("Frozen cost calibration: held-out slot-reference tests", fontweight="bold", fontsize=15)
    fig.text(.5, .905, "Isolated RwD semantic slot reference — NOT gem5 / NOT hardware calibration",
             ha="center", fontsize=10)
    colors = {"one-message-256B":"#909090", "continuous-semantic-bytes":"#785fa1",
              "calibrated-full-only":"#d99b37", "calibrated-by-class":"#277f8e",
              "calibrated-class-batch-rounding":"#ba6241"}
    labels = {"one-message-256B":"One message / 256 B", "continuous-semantic-bytes":"Semantic bytes",
              "calibrated-full-only":"Full-only calibrated", "calibrated-by-class":"Class calibrated",
              "calibrated-class-batch-rounding":"Class + batch rounding"}
    obs = {x["case_id"]: x for x in observations}
    for model in MODELS:
        sel = [r for r in predictions if r["model"] == model and r["format"] == "hbr"
               and r["family"] == "small_burst" and obs[r["case_id"]]["useful"] == 64]
        sel.sort(key=lambda r:r["n"])
        axes[0,0].plot([r["n"] for r in sel], [r["wire_error_pct"] for r in sel],
                       label=labels[model], color=colors[model], linewidth=1.5)
    axes[0,0].set(title="A. Small full-write bursts (HBR)", xlabel="Messages simultaneously ready",
                  ylabel="Wire byte prediction error (%)")
    axes[0,0].set_ylim(-75,225)
    axes[0,0].legend(fontsize=7.5, loc="upper right")

    for model in ("calibrated-by-class", "calibrated-class-batch-rounding"):
        sel=[r for r in predictions if r["model"]==model and r["format"]=="hbr" and
             r["family"]=="sparse" and obs[r["case_id"]]["useful"]==64]
        sel.sort(key=lambda r:obs[r["case_id"]]["gap_ns"])
        axes[0,1].plot([obs[r["case_id"]]["gap_ns"] for r in sel],
                       [r["predicted_wire_bytes"]/r["n"] for r in sel], marker="o",
                       label=labels[model], color=colors[model])
    exact_sel=[x for x in observations if x["family"]=="sparse" and x["format"]=="hbr"
               and x["useful"]==64]
    exact_sel.sort(key=lambda x:x["gap_ns"])
    axes[0,1].plot([r["gap_ns"] for r in exact_sel], [r["wire_bytes_per_message"] for r in exact_sel],
                   marker="s", color="#222222", label="Slot reference")
    axes[0,1].set(title="B. Same 120 writes, changed arrivals", xlabel="Interarrival (ns)", ylabel="Wire bytes / message")
    axes[0,1].legend(fontsize=8)

    for model in ("calibrated-full-only", "calibrated-by-class", "calibrated-class-batch-rounding"):
        sel=[r for r in predictions if r["model"]==model and r["format"]=="hbr" and
             r["family"]=="mixed" and obs[r["case_id"]]["gap_ns"]==0 and
             obs[r["case_id"]]["order"]=="alternating"]
        sel.sort(key=lambda r:obs[r["case_id"]]["partial_fraction"])
        axes[1,0].plot([obs[r["case_id"]]["partial_fraction"] for r in sel],
                       [r["wire_error_pct"] for r in sel], marker="o", color=colors[model], label=labels[model])
    axes[1,0].set(title="C. Mixed full / partial bursts (HBR)", xlabel="Partial-write fraction",
                  ylabel="Wire byte prediction error (%)")
    axes[1,0].legend(fontsize=8)

    for placement, style in (("round_robin","-"),("grouped","--")):
        sel=[x for x in observations if x["family"]=="egress_locality" and x["format"]=="hbr"
             and x["n"]==96 and x["gap_ns"]==4 and x["placement"]==placement]
        sel.sort(key=lambda x:x["ports"])
        axes[1,1].plot([r["ports"] for r in sel], [r["wire_bytes_per_message"] for r in sel],
                       marker="o", linestyle=style, label=placement.replace("_"," "))
    axes[1,1].set(title="D. Same counts/arrival rate, different egress order",
                  xlabel="Independent physical egresses", ylabel="Observed wire bytes / message",
                  xticks=[1,2,3,4,6,8,12])
    axes[1,1].legend(fontsize=8)
    for panel in axes.flat:
        panel.grid(alpha=.22)
        panel.spines[["top","right"]].set_visible(False)
    fig.text(.5,.035,"Training: 420/840/1680 full-only and partial-only writes, all at t=0, per format; parameters frozen.\n"
             "Class+batch model rounds equal-arrival batches per egress; predicts bytes only. All timing is DATA/BE reassembly.\n"
             "No CPU, DCOH, credits, backends, Cmp, physical switch pipeline, replay or hardware calibration.",
             ha="center",fontsize=8)
    figs=[]
    for suffix in ("png","pdf","svg"):
        path=output/f"calibration-heldout.{suffix}"
        fig.savefig(path,dpi=180,bbox_inches="tight")
        figs.append(str(path))
    plt.close(fig)
    return figs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=REPO/"output/experiments/THLink-flit-calibration-20261210")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    before = digest(REFERENCE)
    models, training, training_ids = train()
    # Save/freeze training BEFORE accessing any held-out reference outcomes.
    frozen = json.dumps(models, sort_keys=True)
    (args.output/"frozen-model.json").write_text(json.dumps(models,indent=2)+"\n")
    observations, predictions, trace_hashes = evaluate(models, training_ids)
    assert frozen == json.dumps(models,sort_keys=True), "held-out data altered fit"
    assert before == digest(REFERENCE), "reference source changed during experiment"
    summaries = summary(observations, predictions, models)
    sources = [REFERENCE, Path(__file__).resolve()]
    for name in ("xerxes", "flexTHLink-author-version", "THLink-dmsim-v7"):
        path=REPO.parent/"papers/THLink-experiments-20261210"/f"{name}.pdf"
        if path.exists(): sources.append(path)
    provenance = {
        "kind":"isolated_frozen_calibration_NOT_gem5_NOT_hardware",
        "python":platform.python_version(), "bandwidth_GBps":BW,
        "reference_path":str(REFERENCE),
        "source_sha256":{str(p):digest(p) for p in sources},
        "train_ids":sorted(training_ids), "heldout_trace_sha256":trace_hashes,
        "frozen_model_sha256":hashlib.sha256(frozen.encode()).hexdigest(),
        "training_cases":len(training), "heldout_cases":len(observations),
        "predictions":len(predictions),
        "training_no_leakage":"models serialized before held-out evaluation and unchanged after",
        "timing":"one-way DATA/BE reassembly; no backend/Cmp; finite open-loop traces",
        "egress":"directly specified arrival at each independent egress TX queue; NOT a causal switch simulation",
        "stronger_baseline":"class+equal-arrival-batch rounding predicts bytes only; no latency reported",
        "ckid":"HBR 0x100 / PBR G-required0x100 / PBR zero-tail0; assumed valid configured TSP snapshot, crypto omitted",
        "hypotheses":"no assertion that every transaction-level model must fail; identify omitted state",
    }
    outputs = {"training":training, "heldout":observations, "predictions":predictions,
               "summary":summaries, "counterexamples":examples(observations,predictions),
               "provenance":provenance}
    for name, value in outputs.items():
        (args.output/f"{name}.json").write_text(json.dumps(value,indent=2)+"\n")
        if isinstance(value,list): csv_write(args.output/f"{name}.csv",value)
    figures=plots(args.output,observations,predictions)
    print(json.dumps({"output":str(args.output),"training_cases":len(training),
                      "heldout_cases":len(observations), "predictions":len(predictions),
                      "figures":figures,"reference_unchanged":True},indent=2))


if __name__ == "__main__":
    main()
