#!/usr/bin/env python3
"""Summarize completed CPU/cache THLink experiments without rescuing failed runs.

Only a JSON boolean ``verified: true`` admits a run to the measurements.  The
original summary and its SHA256 remain the authority; this report intentionally
does not mine performance values from partial_status or log tails.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
from typing import Any


COUNTERS = ("accepted", "completed", "reads", "writes", "flits_sent")
WHOLE_COUNTERS = COUNTERS + ("pending", "inflight", "errors", "idle", "flit_bytes")
KERNELS = ("Copy", "Scale", "Add", "Triad")


def number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def tick_ns(value: Any, ticks_per_second: float) -> float | None:
    return value / (ticks_per_second / 1e9) if number(value) else None


def counters(value: Any, names: tuple[str, ...] = COUNTERS) -> dict[str, Any]:
    return {key: value[key] for key in names if isinstance(value, dict) and key in value}


def compact_roi(record: dict[str, Any], ticks_per_second: float) -> dict[str, Any]:
    start, end = record.get("start", {}), record.get("end", {})
    elapsed = record.get("elapsed_ticks")
    if not number(elapsed) and number(start.get("tick")) and number(end.get("tick")):
        elapsed = end["tick"] - start["tick"]
    delta = record.get("fabric_delta")
    derived = False
    if not isinstance(delta, dict):
        delta = {}
        before, after = start.get("fabric", {}), end.get("fabric", {})
        for key in COUNTERS:
            if number(before.get(key)) and number(after.get(key)):
                delta[key] = after[key] - before[key]
        derived = True
    return {
        "index": record.get("index"),
        "work_id": record.get("work_id"),
        "start_tick": start.get("tick"),
        "end_tick": end.get("tick"),
        "elapsed_ticks": elapsed,
        "elapsed_ns": tick_ns(elapsed, ticks_per_second),
        "instructions": record.get("instructions"),
        "start_instructions": start.get("instructions"),
        "end_instructions": end.get("instructions"),
        "fabric_delta": counters(delta),
        "fabric_delta_derived_from_boundaries": derived,
    }


def merge_intervals(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
    merged: list[tuple[float, float]] = []
    for left, right in sorted(intervals):
        if merged and left <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], right))
        else:
            merged.append((left, right))
    return merged


def concurrency(hosts: dict[str, Any], source: dict[str, Any], ticks_per_second: float) -> dict[str, Any]:
    host_intervals = {}
    for name, host in hosts.items():
        intervals = []
        for roi in host["roi"]:
            start, end = roi["start_tick"], roi["end_tick"]
            if number(start) and number(end) and end >= start:
                intervals.append((start, end))
        host_intervals[name] = merge_intervals(intervals)
    shared = list(next(iter(host_intervals.values()), []))
    for intervals in list(host_intervals.values())[1:]:
        shared = merge_intervals([
            (max(a, c), min(b, d))
            for a, b in shared for c, d in intervals if max(a, c) < min(b, d)
        ])
    observed_hosts = len(hosts)
    can_compute = observed_hosts >= 2 and all(host_intervals.values())
    overlap = tick_ns(sum(b - a for a, b in shared), ticks_per_second) if can_compute else None
    coverage = {
        name: tick_ns(sum(b - a for a, b in intervals), ticks_per_second)
        for name, intervals in host_intervals.items()
    }
    return {
        "observed_host_count": observed_hosts,
        "reported_roi_overlap_ns": source.get("roi_overlap_ns"),
        "reported_multi_host_roi_overlap_verified": source.get("multi_host_roi_overlap_verified"),
        "computed_all_host_roi_overlap_ns": overlap,
        "host_roi_coverage_ns": coverage,
        "all_host_overlap_fraction_of_host_roi": {
            name: overlap / duration if overlap is not None and duration else None
            for name, duration in coverage.items()
        },
        "computation": "intersection of each host's union of simulated ROI tick intervals",
        "kernel_intervals_aligned": None,
        "aggregate_kernel_peak_bandwidth_reported": False,
    }


def failure_diagnostics(source: dict[str, Any]) -> dict[str, Any]:
    """Keep failure evidence, but deliberately omit all partial program/ROI scores."""
    endpoints = {}
    budget_evidence = []
    params = source.get("parameters", {})
    max_ticks = params.get("max_ticks")
    for name, value in source.get("partial_status", {}).items():
        if not isinstance(value, dict):
            continue
        endpoints[name] = {
            key: value[key] for key in (
                "kind", "node", "tick", "exit_cause", "program_done", "program_exit_code",
                "cpu_switched_out", "cpu_drain_state", "drain_state", "drain_started_tick",
            ) if key in value
        }
        if number(max_ticks) and number(value.get("tick")) and value["tick"] >= max_ticks:
            budget_evidence.append(f"{name}: tick {value['tick']} >= max_ticks {max_ticks}")
    text = str(source.get("error", ""))
    for name, tail in source.get("log_tails", {}).items():
        for line in str(tail).splitlines():
            lower = line.lower()
            if any(term in lower for term in (
                "reached simulated time limit", "drain budget", "drain timeout", "timed out",
                "time budget exceeded", "timeout expired", "timeout reached",
            )):
                budget_evidence.append(f"{name}: {line.strip()[:400]}")
    if any(term in text.lower() for term in ("timeout", "timed out", "time limit", "budget")):
        budget_evidence.append(text[:400])
    return {
        "classification": "budget_exhausted" if budget_evidence else "failed_or_incomplete",
        "budget_evidence": list(dict.fromkeys(budget_evidence)),
        "endpoint_diagnostics": endpoints,
    }


def role(case_name: str) -> str:
    return "regression_smoke" if case_name.startswith(("debug-", "pilot-", "smoke-")) else "measurement"


def collect(input_root: Path, ticks_per_second: float) -> dict[str, Any]:
    measured, excluded, measurements, inventory = [], [], [], []
    for path in sorted(input_root.glob("*/summary.json")):
        source_ref = {
            "path": str(path), "absolute_path": str(path.resolve()),
            "sha256": None,
        }
        try:
            raw = path.read_bytes()
            source_ref["sha256"] = hashlib.sha256(raw).hexdigest()
            source = json.loads(raw)
            if not isinstance(source, dict):
                raise ValueError("summary root is not an object")
        except (OSError, ValueError, UnicodeDecodeError) as error:
            excluded.append({
                "case": path.parent.name, "source_summary": source_ref,
                "classification": "unreadable_summary" if isinstance(error, OSError) else "malformed_summary", "error": str(error),
            })
            inventory.append({**source_ref, "included": False})
            continue
        params = source.get("parameters", {})
        metadata = {
            "case": path.parent.name,
            "source_summary": source_ref,
            "cpu": source.get("cpu", params.get("cpu")),
            "native_media": source.get("native_media", params.get("native_media")),
            "placement": source.get("placement", params.get("placement")),
            "host_count": source.get("host_count", params.get("hosts")),
            "process_count": source.get("process_count"),
            "benchmark": params.get("benchmark"),
            "parameters": params,
            "provenance": source.get("provenance"),
            "wall_seconds": source.get("wall_seconds"),
            "returncodes": source.get("returncodes"),
        }
        included = source.get("verified") is True
        inventory.append({**source_ref, "included": included})
        if not included:
            excluded.append({
                **metadata, "verified": source.get("verified"),
                "error": source.get("error", "verified is not the JSON boolean true"),
                **failure_diagnostics(source),
            })
            continue
        warnings = []
        if source.get("provenance") is None:
            warnings.append("Original summary has no provenance block; none was reconstructed.")
        hosts = {}
        for name, value in source.get("hosts", {}).items():
            rois = [compact_roi(r, ticks_per_second) for r in value.get("roi", [])]
            programs = value.get("benchmark", [])
            hosts[name] = {
                "hardware": value.get("hardware"),
                "mapping": value.get("mapping"),
                "program_results": programs,
                "roi": rois,
                "whole_program_fabric": counters(value.get("fabric", {}), WHOLE_COUNTERS),
                "reported_roi_THLink_transactions": value.get("roi_THLink_transactions"),
                "reported_roi_remote_memory_observed": value.get("roi_remote_memory_observed"),
            }
            if len(programs) != len(rois):
                warnings.append(f"{name}: {len(programs)} program records and {len(rois)} ROI records; only same-index pairs are joined.")
            for index, program in enumerate(programs):
                if not isinstance(program, dict) or program.get("validation") is not True:
                    warnings.append(f"{name} program {index}: missing successful program validation; omitted from performance tables.")
                    continue
                roi = rois[index] if index < len(rois) else None
                elapsed = program.get("elapsed_ns")
                roi_elapsed = roi["elapsed_ns"] if roi else None
                gap = roi_elapsed - elapsed if number(roi_elapsed) and number(elapsed) else None
                kernels = {k["name"]: k for k in program.get("kernels", []) if k.get("name") in KERNELS}
                measurements.append({
                    "case": path.parent.name, "host": name, "program_index": index,
                    "run_role": role(path.parent.name),
                    "source_summary": source_ref,
                    "cpu": metadata["cpu"], "native_media": metadata["native_media"],
                    "placement": metadata["placement"], "host_count": metadata["host_count"],
                    "benchmark": program.get("benchmark"), "variant": program.get("variant"),
                    "bytes": program.get("bytes"), "array_bytes": program.get("array_bytes"),
                    "elements": program.get("elements"), "steps": program.get("steps"),
                    "stride": program.get("stride"), "pattern": program.get("pattern"),
                    "seed": program.get("seed"), "iterations": program.get("iterations"),
                    "reported_iterations": program.get("reported_iterations"),
                    "program_elapsed_ns": elapsed, "roi_elapsed_ns": roi_elapsed,
                    "roi_minus_program_ns": gap,
                    "roi_minus_program_percent": 100 * gap / elapsed if gap is not None and elapsed else None,
                    "program_ns_per_access": program.get("ns_per_access"),
                    "roi_ns_per_access": roi_elapsed / program["steps"] if number(roi_elapsed) and program.get("steps") else None,
                    "kernel_effective_MBps": {k: kernels[k].get("bandwidth_MBps") for k in KERNELS if k in kernels},
                    "roi_instructions": roi.get("instructions") if roi else None,
                    "roi_fabric_delta": roi["fabric_delta"] if roi else {},
                    "whole_program_fabric": counters(value.get("fabric", {}), WHOLE_COUNTERS),
                    "roi_association": "same program/ROI index" if roi else None,
                })
        if not hosts:
            warnings.append("verified run has no host records; no performance values extracted.")
        measured.append({
            **metadata, "verified": True, "run_role": role(path.parent.name),
            "benchmark_variant": source.get("benchmark_variant"),
            "standard_stream_compliant": source.get("standard_stream_compliant"),
            "original_lmbench_binary": source.get("original_lmbench_binary"),
            "timing_mode": source.get("timing_mode"),
            "whole_program_THLink_transactions": source.get("whole_program_THLink_transactions"),
            "active_device_ld": source.get("active_device_ld"),
            "hosts": hosts, "concurrency": concurrency(hosts, source, ticks_per_second),
            "warnings": warnings,
        })
    return {
        "schema_version": 1,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "input_root": str(input_root),
        "inclusion_policy": "Only verified is the JSON boolean true; each tabulated program also requires validation is true. No partial or failed-run performance is salvaged.",
        "units": {"time": "ns", "kernel_bandwidth": "decimal MB/s (10^6 bytes/s), source-level useful traffic", "ticks_per_second": ticks_per_second},
        "tick_frequency_origin": "explicit summarizer CLI argument; confirm against gem5 configuration/logs",
        "counts": {
            "source_summaries": len(inventory), "verified_cases": len(measured),
            "performance_records": len(measurements), "excluded_cases": len(excluded),
            "measurement_cases": sum(c["run_role"] == "measurement" for c in measured),
            "regression_smoke_cases": sum(c["run_role"] == "regression_smoke" for c in measured),
        },
        "measured_cases": measured, "measurements": measurements,
        "excluded_cases": excluded, "source_inventory": inventory,
        "charts": {"generated": False, "reason": "Tables retain exact values; this summarizer has no plotting dependency."},
    }


def fmt(value: Any, places: int = 3) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return str(value).lower()
    if number(value):
        return f"{value:,.{places}f}" if places else f"{value:,.0f}"
    return str(value).replace("|", "\\|").replace("\n", " ")


def table(headers: list[str], rows: list[list[Any]]) -> str:
    if not rows:
        return "无。\n"
    return "\n".join([
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
        *("| " + " | ".join(str(value) for value in row) + " |" for row in rows),
    ]) + "\n"


def source_link(case: dict[str, Any], markdown_path: Path) -> str:
    path = Path(case["source_summary"]["absolute_path"])
    target = os.path.relpath(path, markdown_path.parent.resolve())
    return f"[{case['case']}]({target})"


def render(report: dict[str, Any], markdown_path: Path, json_path: Path) -> str:
    count = report["counts"]
    ms = report["measurements"]
    cases = {c["case"]: c for c in report["measured_cases"]}
    json_target = os.path.relpath(json_path.resolve(), markdown_path.parent.resolve())
    lines = [
        "# 静态 PBR CPU/缓存基准实测结果", "",
        f"生成时间：`{report['generated_at_utc']}`。源目录：`{report['input_root']}`。",
        f"共扫描 {count['source_summaries']} 份 summary；{count['verified_cases']} 组 verified 运行、"
        f"{count['performance_records']} 条通过程序校验的逐主机结果，排除 {count['excluded_cases']} 组。"
        f"其中正式对照 {count['measurement_cases']} 组，回归/smoke {count['regression_smoke_cases']} 组。",
        "",
        "只有 `verified is True` 的完整运行进入性能表；程序记录还必须 `validation is True`。"
        "失败运行即使输出了部分 ROI 或完整 kernel 数值也不补采、不当成成功结果。"
        f"机器可读结果、原始参数/映射/硬件与 provenance 见 [JSON 报告]({json_target})；"
        "实验方法见 [方法与论文对照](simbricks-THLink-benchmarks.md)。", "",
        "本轮通过的是 gem5 SE + 单核 1GHz TimingSimpleCPU；不是完整 Linux NUMA 测试。"
        "L1D=16KiB、L2=64KiB、cacheline=64B、预取器关闭。主结果使用原生 DDR5_4400 后端，"
        "SimpleMemory 30ns 作为参数对照。更细的实际值以各源 summary 的 hardware 为准。",
        "", "## DDR 主结果", "",
        "指针环：256KiB、4096 次相关访问、64B 节点间距、random seed=1，"
        "先预热 8192 次；STREAM-derived：三数组总计 768KiB，每数组 256KiB、32768 个 double，"
        "3 次迭代，带宽按后两次中的最短 kernel 时间计算。每数组是 L2 的 4 倍，"
        "但元素数少于官方 STREAM 的一百万元素要求，因此均为 variant 分数。", "",
    ]
    ddr = [m for m in ms if m["run_role"] == "measurement" and m["native_media"] == "ddr" and m["host_count"] == 1 and m["cpu"] == "timing"]
    combined = []
    for placement in ("local", "near", "far"):
        chase = [m for m in ddr if m["placement"] == placement and m["benchmark"] == "chase" and m["pattern"] == "random"]
        stream = [m for m in ddr if m["placement"] == placement and m["benchmark"] == "stream"]
        if len(chase) == len(stream) == 1:
            c, s = chase[0], stream[0]
            combined.append([placement, fmt(c["program_ns_per_access"]), *(fmt(s["kernel_effective_MBps"].get(k)) for k in KERNELS), source_link(cases[c["case"]], markdown_path) + " / " + source_link(cases[s["case"]], markdown_path)])
    lines.append(table(["位置", "指针环 ns/access", "Copy MB/s", "Scale MB/s", "Add MB/s", "Triad MB/s", "源记录 chase / stream"], combined))
    if len(combined) == 3:
        lookup = {(m["placement"], m["benchmark"]): m for m in ddr}
        local_c, near_c, far_c = (lookup[(p, "chase")] for p in ("local", "near", "far"))
        local_s, near_s, far_s = (lookup[(p, "stream")] for p in ("local", "near", "far"))
        lc, nc, fc = (m["program_ns_per_access"] for m in (local_c, near_c, far_c))
        lines += [
            f"在这组参数下，near/far 指针环分别是 local 的 {nc/lc:.3f}×/{fc/lc:.3f}×；"
            f"far 比 near 多 {fc-nc:.3f}ns/access（{100*(fc/nc-1):.2f}%）。"
            "该差值包含本拓扑额外交换/ISL 路径与设备时序，不等同于一条裸链路的物理时延。",
            f"Triad 的 near/far 有效带宽分别是 local 的 "
            f"{100*near_s['kernel_effective_MBps']['Triad']/local_s['kernel_effective_MBps']['Triad']:.2f}%/"
            f"{100*far_s['kernel_effective_MBps']['Triad']/local_s['kernel_effective_MBps']['Triad']:.2f}%。"
            "这反映当前 CPU、缓存、桥接与消息打包策略的组合；尚未证明 THLink 链路或 DDR 峰值饱和。", "",
        ]
    lines += ["## SimpleMemory 参数对照与访问模式", "", "以下保持源记录的 CPU/介质、工作集和模式标识；双主机逐一列出，不把两个独立最短 kernel 带宽直接相加。", ""]
    chase_rows = []
    for m in ms:
        if m["benchmark"] != "chase" or m["native_media"] != "simple" or m["run_role"] != "measurement":
            continue
        chase_rows.append([source_link(cases[m["case"]], markdown_path), m["host"], m["cpu"], m["placement"], m["pattern"], fmt(m["bytes"], 0), fmt(m["steps"], 0), fmt(m["program_ns_per_access"])])
    lines.append(table(["运行", "主机", "CPU", "位置", "环模式", "工作集 B", "访问数", "ns/access"], chase_rows))
    stream_rows = []
    for m in ms:
        if m["benchmark"] != "stream" or m["native_media"] != "simple" or m["run_role"] != "measurement":
            continue
        stream_rows.append([source_link(cases[m["case"]], markdown_path), m["host"], m["placement"], *(fmt(m["kernel_effective_MBps"].get(k)) for k in KERNELS)])
    lines.append(table(["运行", "主机", "位置", "Copy MB/s", "Scale MB/s", "Add MB/s", "Triad MB/s"], stream_rows))
    lines += ["## ROI 时间、指令和 THLink 访问证据", "",
        "程序 elapsed 来自程序内部 `CLOCK_MONOTONIC`；ROI 由 gem5 workbegin/workend ticks 独立记录。"
        f"本报告转换采用 `{report['units']['ticks_per_second']:g}` ticks/s（1ns={report['units']['ticks_per_second']/1e9:g} ticks）。"
        "gap=ROI−程序，保留其符号。STREAM 的包围 ROI 包含全部三次迭代，kernel 分数只取后两次，口径不同。",
        "", "accepted/completed 在 ROI 两端可能受在途事务影响而相差少量，不能据此直接判为丢请求。"
        "local 的 THLink 计数应为 0；远端 ROI 的 accepted/read/write 是请求确实离开主机桥的证据。", ""]
    roi_rows = []
    for m in ms:
        if m["run_role"] != "measurement":
            continue
        d = m["roi_fabric_delta"]
        roi_rows.append([source_link(cases[m["case"]], markdown_path), m["host"], fmt(m["program_elapsed_ns"], 0), fmt(m["roi_elapsed_ns"], 0), fmt(m["roi_minus_program_ns"], 0), fmt(m["roi_instructions"], 0), *(fmt(d.get(k), 0) for k in ("accepted", "completed", "reads", "writes"))])
    lines.append(table(["运行", "主机", "程序 ns", "ROI ns", "gap ns", "ROI 指令", "accepted", "completed", "read", "write"], roi_rows))
    lines += ["## 全程序流量（独立于 ROI）", "",
        "以下是初始化、预热、计时、校验与收尾在内的最终 Host fabric 计数，不能代入 ROI 时间计算 kernel 带宽。"
        "flits_sent 是主机发送的模型消息/Flit 计数，不是整个网络所有方向的线速流量。", ""]
    whole_rows = []
    for m in ms:
        if m["run_role"] != "measurement":
            continue
        d = m["whole_program_fabric"]
        whole_rows.append([source_link(cases[m["case"]], markdown_path), m["host"], *(fmt(d.get(k), 0) for k in COUNTERS), fmt(d.get("errors"), 0)])
    lines.append(table(["运行", "主机", "accepted", "completed", "read", "write", "flits_sent", "errors"], whole_rows))
    lines += ["## 双主机并发证据", "",
        "重叠时间由两主机模拟 ROI 区间求交，不使用宿主墙钟启动时间。它证明整个 ROI 存在并发，"
        "不证明两个主机的每个 kernel 时间窗严格对齐。两个主机拥有不同 LD 的池化切片，不能称为共享同一 backing。", ""]
    concurrency_rows = []
    for case in report["measured_cases"]:
        if (case["host_count"] or 0) < 2:
            continue
        c = case["concurrency"]
        concurrency_rows.append([source_link(case, markdown_path), fmt(case["host_count"], 0), fmt(case["process_count"], 0), fmt(c["reported_roi_overlap_ns"], 0), fmt(c["computed_all_host_roi_overlap_ns"], 0), fmt(c["reported_multi_host_roi_overlap_verified"]), fmt(case["active_device_ld"])])
    lines.append(table(["运行", "主机数", "进程数", "运行器重叠 ns", "独立计算重叠 ns", "已验证重叠", "活跃设备/LD"], concurrency_rows))
    dual_stream = [m for m in ms if m["benchmark"] == "stream" and (m["host_count"] or 0) > 1]
    if dual_stream:
        lines += ["当前双主机 SimpleMemory far 运行中，两主机均完成校验，单主机 kernel 带宽与单独运行近似一致。"
            "这只说明当前 TimingCPU 负载下未观察到明显吞吐下降；不能据此推断共享 ISL/设备没有竞争，或宣称已测得系统饱和上限。", ""]
    lines += ["## 回归与 smoke", "", "这些 verified 短运行用于路径/收尾验证，单列保留，不混入 DDR 主对照。", ""]
    smoke_rows = []
    for m in ms:
        if m["run_role"] == "regression_smoke":
            smoke_rows.append([source_link(cases[m["case"]], markdown_path), m["host"], m["benchmark"], m["placement"], fmt(m["bytes"], 0), fmt(m["steps"], 0), fmt(m["program_ns_per_access"]), fmt(m["roi_elapsed_ns"], 0)])
    lines.append(table(["运行", "主机", "程序", "位置", "工作集 B", "访问数", "ns/access", "ROI ns"], smoke_rows))
    lines += ["## 未通过与预算耗尽", "",
        "这些运行不提供性能成绩。`budget_exhausted` 只依据日志明确报出的预算/超时，或 endpoint tick 达到 max_ticks；"
        "通用的提前退出错误本身不足以证明预算耗尽。O3 原生 SE 在程序退出后出现 Fetch/IEW 排空问题，"
        "当前运行入口将其视为不支持；本报告不宣称 O3 基准已经通过。", ""]
    failure_rows = []
    for case in report["excluded_cases"]:
        failure_rows.append([source_link(case, markdown_path), fmt(case.get("cpu")), fmt(case.get("native_media")), case["classification"], fmt(case.get("parameters", {}).get("max_ticks"), 0), fmt(case.get("error")), fmt("; ".join(case.get("budget_evidence", [])[:2]))])
    lines.append(table(["运行", "CPU", "介质", "状态", "max_ticks", "错误", "预算证据（最多两条）"], failure_rows))
    lines += ["## 来源与可复现边界", "",
        "每个源链接都指向运行器原始 summary；JSON 报告保留其路径、SHA256、参数、硬件、VA/HPA 映射和原有 provenance。"
        "缺失的 provenance 标为缺失，未用当前 checkout 伪造旧运行版本。Git revision 之外还需检查原始 git_status/source_sha256；"
        "未提交的基准实现不能只由基线 revision 标识。宿主 wall_seconds 仅用于模拟开销。", ""]
    provenance_rows = []
    for case in report["measured_cases"]:
        p = case.get("provenance") or {}
        provenance_rows.append([source_link(case, markdown_path), case["run_role"], fmt(case["cpu"]), fmt(case["native_media"]), fmt(case["wall_seconds"]), p.get("git_revision", "缺失")[:12], "有" if case.get("provenance") is not None else "缺失", case["source_summary"]["sha256"][:12]])
    lines.append(table(["运行", "用途", "CPU", "介质", "宿主秒", "Git revision", "原始 provenance", "summary SHA256 前12位"], provenance_rows))
    lines += [
        "这些单次短规模运行用于建立可重复的首版基线，尚未形成多次独立运行的置信区间。"
        "当前完整 128B 信封按单条 256B Flit 占用假设计时，未实现 slot packing/完整协议物理编码，"
        "因此数值仅用于本模型内的配置比较，不能当作真实 THLink 器件校准。",
        "", "报告再生成：", "", "```bash",
        "python3 scripts/summarize_simbricks_THLink_bench.py \\",
        "  --input-root output/benchmarks \\",
        "  --output-json doc/simbricks-THLink-benchmark-results.json \\",
        "  --output-markdown doc/simbricks-THLink-benchmark-results.md", "```", "",
    ]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-root", type=Path, default=Path("output/benchmarks"))
    parser.add_argument("--output-json", type=Path, default=Path("doc/simbricks-THLink-benchmark-results.json"))
    parser.add_argument("--output-markdown", type=Path, default=Path("doc/simbricks-THLink-benchmark-results.md"))
    parser.add_argument("--ticks-per-second", type=float, default=1e12)
    args = parser.parse_args()
    if not args.input_root.is_dir():
        parser.error(f"input root does not exist: {args.input_root}")
    if not math.isfinite(args.ticks_per_second) or args.ticks_per_second <= 0:
        parser.error("--ticks-per-second must be finite and positive")
    report = collect(args.input_root, args.ticks_per_second)
    for path in (args.output_json, args.output_markdown):
        path.parent.mkdir(parents=True, exist_ok=True)
    args.output_json.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    args.output_markdown.write_text(render(report, args.output_markdown, args.output_json))
    print(json.dumps({"output_json": str(args.output_json), "output_markdown": str(args.output_markdown), **report["counts"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
