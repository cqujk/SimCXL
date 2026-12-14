#!/usr/bin/env python3
"""Isolated THLink Standard-256B RwD slot-packing experiments, NOT gem5 results.

Implements a deliberately small, independently decoded semantic slot subset:
one MemWr/MemWrPtl header per H14/G14, four 16B data slots, optional one
16B BE trailer, 15 slots/flit, and rolling-128B RwD header limits. This is
neither a wire-bit codec nor a complete THLink link model. See the accompanying
method document for scope, assumptions and comparison-model definitions.
"""

import argparse
import csv
import hashlib
import json
import math
import platform
import random
from collections import Counter, deque
from dataclasses import dataclass
from pathlib import Path
from statistics import mean


WIRE_BYTES = 256
SLOTS = 15
GROUPS_PER_FLIT = 4
MAX_RWD_PER_ROLLING_PAIR = 2
FORMATS = ("hbr", "pbr-zero-tail", "pbr-g-required")


@dataclass(frozen=True)
class Message:
    tag: int
    arrival_ns: float = 0.0
    useful_bytes: int = 64
    egress: int = 0

    @property
    def partial(self):
        return self.useful_bytes != 64


@dataclass(frozen=True)
class Header:
    slot_fmt: str
    tag: int
    partial: bool
    ckid: int


@dataclass(frozen=True)
class RawData:
    # Deliberately no tag, destination, chunk index or transaction pointer.
    payload: bytes


@dataclass(frozen=True)
class Empty:
    # A supported no-data format with Valid=0, distinct from RwD/H14/G14.
    slot_fmt: str


def pattern(tag):
    """Test data has content; it is not an explicit tag attached to data slots."""
    return hashlib.sha512(f"THLink-packing-test:{tag}".encode()).digest()


def chunks(message):
    data = pattern(message.tag)
    result = [data[i:i + 16] for i in range(0, 64, 16)]
    if message.partial:
        mask = (1 << message.useful_bytes) - 1
        result.append(mask.to_bytes(8, "little") + bytes(8))
    return result


class Packer:
    def __init__(self, link_format, allow_rollover=True, ckid=None):
        if link_format not in FORMATS:
            raise ValueError(link_format)
        self.link_format = link_format
        self.ckid = (0x100 if link_format == "pbr-g-required" else 0
                     ) if ckid is None else ckid
        assert 0 <= self.ckid <= 0x1fff
        if link_format == "pbr-g-required":
            assert self.ckid >= 0x100
        if link_format == "pbr-zero-tail":
            assert self.ckid < 0x100
        self.allow_rollover = allow_rollover
        self.pending = deque()
        self.group_headers = Counter()
        self.flit_index = 0

    def can_use_h(self):
        # PBR H14 requires the specified omitted bits to be zero. The third
        # format sets CKID[8]=1 (a valid preconfigured TSP encryption key
        # context is assumed; cryptography is abstracted), forcing G14.
        return self.link_format != "pbr-g-required"

    def pack(self, available, commit=True):
        pending = deque((tag, deque(parts)) for tag, parts in self.pending)
        counts = self.group_headers.copy()
        slots = []
        used = 0
        header_tags = []
        carried_at_start = sum(len(parts) for _, parts in pending)
        blocked = False
        for slot_index in range(SLOTS):
            is_h = slot_index == 0
            group = self.flit_index * GROUPS_PER_FLIT + slot_index // 4
            if not is_h and pending:
                _, parts = pending[0]
                slots.append(RawData(parts.popleft()))
                if not parts:
                    pending.popleft()
                continue

            msg = available[used] if used < len(available) else None
            eligible = msg is not None
            if is_h and (not self.can_use_h() or
                         sum(len(parts) for _, parts in pending) > 16):
                eligible = False
            if counts[group - 1] + counts[group] >= MAX_RWD_PER_ROLLING_PAIR:
                eligible = False
            if eligible and not self.allow_rollover:
                # All data/trailer slots must fit in this flit's G-slots.
                remaining_g = 14 if is_h else 14 - slot_index
                if len(chunks(msg)) > remaining_g:
                    eligible = False
                    blocked = True
            if eligible:
                slots.append(Header("H14" if is_h else "G14", msg.tag,
                                    msg.partial, self.ckid))
                pending.append((msg.tag, deque(chunks(msg))))
                counts[group] += 1
                header_tags.append(msg.tag)
                used += 1
            else:
                slots.append(Empty("H4" if is_h else "G4"))

        occupied = sum(not isinstance(s, Empty) for s in slots)
        # A forced-G H-slot is structurally unusable for this traffic. Under
        # no-rollover, a tail shorter than one complete message is full for
        # purposes of triggering a send, even though its slots remain empty.
        data_capacity = 14 if not self.can_use_h() else 15
        full = bool(pending) or used < len(available) or occupied >= data_capacity
        if not self.allow_rollover and used:
            last_nonempty = max(i for i, s in enumerate(slots)
                                if not isinstance(s, Empty))
            typical = len(chunks(available[used - 1])) + 1
            full = full or 14 - last_nonempty < typical
        if commit:
            self.pending = pending
            self.group_headers = counts
            self.flit_index += 1
        return {
            "slots": slots, "used": used, "full": full,
            "headers": header_tags, "occupied": occupied,
            "carried_in": carried_at_start,
            "carried_out": sum(len(parts) for _, parts in pending),
            "tail_blocked": blocked,
        }


class Decoder:
    """Independent implicit-data decoder. RawData carries only its 16B value."""

    def __init__(self, messages, link_format, allow_rollover=True, ckid=0):
        self.messages = {m.tag: m for m in messages}
        assert len(self.messages) == len(messages)
        self.link_format = link_format
        self.ckid = ckid
        self.allow_rollover = allow_rollover
        self.expected = deque()
        self.headers_seen = set()
        self.reassembled_ns = {}
        self.counts = Counter()
        self.rollover_flits = 0
        self.max_pending_slots = 0

    def consume(self, flit_index, slots, complete_ns):
        assert len(slots) == SLOTS
        if self.expected:
            self.rollover_flits += 1
        for i, slot in enumerate(slots):
            if i and self.expected:
                # The receiver knows this is DATA/BE *before* looking at
                # the raw bits, based on previously decoded headers.
                assert isinstance(slot, RawData), "expected implicit DATA/BE"
                tag, parts, received = self.expected[0]
                received.append(slot.payload)
                if len(received) == parts:
                    msg = self.messages[tag]
                    assert b"".join(received[:4]) == pattern(tag)
                    if msg.partial:
                        trailer = received[4]
                        assert len(trailer) == 16 and trailer[8:] == bytes(8)
                        assert int.from_bytes(trailer[:8], "little") == (
                            1 << msg.useful_bytes) - 1
                    self.reassembled_ns[tag] = complete_ns
                    self.expected.popleft()
            elif isinstance(slot, Header):
                assert slot.slot_fmt == ("H14" if i == 0 else "G14")
                assert slot.tag not in self.headers_seen
                assert slot.partial == self.messages[slot.tag].partial
                if i == 0:
                    assert self.link_format != "pbr-g-required"
                    assert sum(parts - len(data) for _, parts, data
                               in self.expected) <= 16
                assert slot.ckid == self.ckid
                self.headers_seen.add(slot.tag)
                group = flit_index * GROUPS_PER_FLIT + i // 4
                self.counts[group] += 1
                assert self.counts[group - 1] + self.counts[group] <= 2
                self.expected.append((slot.tag, 5 if slot.partial else 4, []))
            else:
                assert isinstance(slot, Empty), "unexpected data without header"
                assert slot.slot_fmt == ("H4" if i == 0 else "G4")
            self.max_pending_slots = max(self.max_pending_slots, sum(
                parts - len(data) for _, parts, data in self.expected))
        if not self.allow_rollover:
            assert not self.expected

    def finish(self):
        assert not self.expected, "truncated message stream"
        assert set(self.reassembled_ns) == set(self.messages)


def percentile(values, p):
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * p) - 1)]


def simulate(messages, link_format="hbr", timeout_ns=0.0, allow_rollover=True,
             bandwidth_gbps=32.0, retain_flits=False, ckid=None):
    messages = sorted(messages, key=lambda m: (m.arrival_ns, m.tag))
    assert messages and timeout_ns >= 0 and bandwidth_gbps > 0
    assert all(0 <= m.tag <= 0xffff and 1 <= m.useful_bytes <= 64
               for m in messages)
    packer = Packer(link_format, allow_rollover, ckid)
    decoder = Decoder(messages, link_format, allow_rollover, packer.ckid)
    next_arrival = 0
    ready = deque()
    now = 0.0
    serialization_ns = WIRE_BYTES / bandwidth_gbps
    flits = []
    flit_count = occupied = carried = empty = 0
    first_start = None

    def admit():
        nonlocal next_arrival
        while (next_arrival < len(messages) and
               messages[next_arrival].arrival_ns <= now + 1e-10):
            ready.append(messages[next_arrival])
            next_arrival += 1

    while next_arrival < len(messages) or ready or packer.pending:
        admit()
        if not ready and not packer.pending:
            now = max(now, messages[next_arrival].arrival_ns)
            admit()
        if not packer.pending:
            deadline = ready[0].arrival_ns + timeout_ns
            while True:
                preview = packer.pack(list(ready), commit=False)
                if preview["full"] or now >= deadline - 1e-10:
                    break
                if (next_arrival < len(messages) and
                        messages[next_arrival].arrival_ns <= deadline):
                    now = max(now, messages[next_arrival].arrival_ns)
                    admit()
                else:
                    now = max(now, deadline)
                    break
        flit = packer.pack(list(ready))
        # Every emitted flit must advance a header or outstanding data.
        assert flit["occupied"]
        for _ in range(flit["used"]):
            ready.popleft()
        first_start = now if first_start is None else first_start
        complete = now + serialization_ns
        decoder.consume(flit_count, flit["slots"], complete)
        if retain_flits:
            flits.append({
                "index": flit_count, "start_ns": now, "end_ns": complete,
                "carried_in": flit["carried_in"],
                "carried_out": flit["carried_out"],
                "slots": [
                    {"kind": "header", "format": s.slot_fmt,
                     "tag": s.tag, "opcode": "MemWrPtl" if s.partial else
                     "MemWr", "trp": int(s.partial), "ckid": s.ckid}
                    if isinstance(s, Header) else
                    {"kind": "raw16", "hex": s.payload.hex()}
                    if isinstance(s, RawData) else
                    {"kind": "empty", "format": s.slot_fmt, "valid": 0}
                    for s in flit["slots"]],
            })
        flit_count += 1
        occupied += flit["occupied"]
        empty += SLOTS - flit["occupied"]
        carried += int(flit["carried_out"] > 0)
        now = complete
        assert flit_count <= 3 * len(messages), "no progress"
    decoder.finish()
    latency = [decoder.reassembled_ns[m.tag] - m.arrival_ns for m in messages]
    elapsed = now - messages[0].arrival_ns
    result = {
        "model": "isolated-semantic-slot-reference",
        "link_format": link_format, "rollover": allow_rollover,
        "ckid": packer.ckid,
        "timeout_ns": timeout_ns, "bandwidth_GBps": bandwidth_gbps,
        "messages": len(messages), "flits": flit_count,
        "wire_bytes": flit_count * WIRE_BYTES,
        "data_bytes": len(messages) * 64,
        "useful_bytes": sum(m.useful_bytes for m in messages),
        "wire_bytes_per_message": flit_count * WIRE_BYTES / len(messages),
        "elapsed_ns": elapsed,
        "mean_reassembly_ns": mean(latency),
        "p99_reassembly_ns": percentile(latency, .99),
        "useful_GBps": sum(m.useful_bytes for m in messages) / elapsed,
        "data_wire_efficiency": len(messages) * 64 / (flit_count * WIRE_BYTES),
        "useful_wire_efficiency": sum(m.useful_bytes for m in messages) /
                                  (flit_count * WIRE_BYTES),
        "slot_occupancy": occupied / (SLOTS * flit_count),
        "empty_slots": empty, "flits_with_carry_out": carried,
        "flits_with_carry_in": decoder.rollover_flits,
        "max_decoder_pending_slots": decoder.max_pending_slots,
        "validation": "all_headers_data_BE_and_reassemblies_oracle_checked",
    }
    if retain_flits:
        result["trace"] = flits
    return result


def one_message_baseline(messages, bandwidth_gbps=32.0):
    now = 0.0
    latency = []
    for msg in sorted(messages, key=lambda m: (m.arrival_ns, m.tag)):
        now = max(now, msg.arrival_ns) + WIRE_BYTES / bandwidth_gbps
        latency.append(now - msg.arrival_ns)
    return {
        "flits": len(messages), "wire_bytes": len(messages) * WIRE_BYTES,
        "wire_bytes_per_message": WIRE_BYTES,
        "mean_reassembly_ns": mean(latency),
        "p99_reassembly_ns": percentile(latency, .99),
    }


def self_check():
    checks = []
    # Exact normative layout: H14 + DDDD + G14 + DDDD + G14 + DDDD.
    three = simulate([Message(i) for i in range(3)], retain_flits=True)
    assert three["flits"] == 1
    assert [i for i, s in enumerate(three["trace"][0]["slots"])
            if s["kind"] == "header"] == [0, 5, 10]
    checks.append("three_HBR_full_writes_in_one_15_slot_flit")
    # Header bits cannot be silently discarded to fit H14.
    forced = simulate([Message(i) for i in range(3)], "pbr-g-required",
                      retain_flits=True)
    assert forced["flits"] == 2
    assert forced["trace"][0]["slots"][0]["kind"] == "empty"
    assert forced["flits_with_carry_in"] == 1
    checks.append("nonzero_PBR_H14_omitted_CKID_bits_force_G14_and_rollover")
    wide_hbr = simulate([Message(i) for i in range(3)], ckid=0x100)
    assert wide_hbr["flits"] == 1 and wide_hbr["ckid"] == forced["ckid"]
    checks.append("same_wide_CKID_still_fits_HBR_H14")
    partial = simulate([Message(i, useful_bytes=8) for i in range(3)],
                       retain_flits=True)
    assert partial["flits"] == 2 and partial["data_bytes"] == 192
    assert partial["useful_bytes"] == 24
    assert partial["flits_with_carry_in"] == 1
    checks.append("partial_writes_keep_64B_data_and_one_implicit_BE_slot")
    # Independent counting oracles from explicit legal periodic layouts:
    # HBR full: 3 writes/1flit; forced-G PBR full:14/5flits;
    # HBR partial:5/2flits; forced-G PBR partial:7/3flits.
    for n in range(1, 97):
        full = [Message(i) for i in range(n)]
        part = [Message(i, useful_bytes=8) for i in range(n)]
        assert simulate(full)["flits"] == math.ceil(n / 3)
        assert simulate(full, "pbr-g-required")["flits"] == math.ceil(5*n/14)
        assert simulate(part)["flits"] == math.ceil(6*n/15)
        assert simulate(part, "pbr-g-required")["flits"] == math.ceil(6*n/14)
    checks.append("384_finite_bursts_match_separate_periodic_layout_count_oracles")
    no_roll = simulate([Message(i) for i in range(3)], "pbr-g-required",
                       allow_rollover=False)
    assert no_roll["flits"] == 2 and not no_roll["flits_with_carry_in"]
    checks.append("no_rollover_policy_never_leaves_incomplete_messages")
    # Inject one cross-message DATA swap. A known-data test oracle rejects
    # the swap; this does not emulate CRC or prove general fault coverage.
    packer = Packer("hbr")
    slots = packer.pack([Message(0), Message(1), Message(2)])["slots"]
    corrupt = list(slots)
    corrupt[1], corrupt[6] = corrupt[6], corrupt[1]
    decoder = Decoder([Message(i) for i in range(3)], "hbr")
    try:
        decoder.consume(0, corrupt, 8)
    except AssertionError:
        pass
    else:
        raise AssertionError("decoder accepted cross-message DATA swap")
    checks.append("implicit_decoder_rejects_cross_transaction_data_swap")
    # Burst, sparse and mixed full/partial streams exercise queue state,
    # timeouts, continuation priority and rolling groups across flit edges.
    for seed in range(12):
        rng = random.Random(seed)
        t = 0.0
        msgs = []
        for tag in range(111):
            t += rng.choice((0., 0., 1., 3., 10., 50.))
            msgs.append(Message(tag, t, rng.choice((1, 8, 32, 64))))
        for fmt in FORMATS:
            for rollover in (False, True):
                for timeout in (0., 4., 32.):
                    simulate(msgs, fmt, timeout, rollover)
    checks.append("216_mixed_stream_format_timeout_rollover_cases_decode_cleanly")
    return checks


def write_csv(path, rows):
    fields = list(dict.fromkeys(k for row in rows for k in row if k != "trace"))
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows({k: v for k, v in row.items() if k != "trace"}
                         for row in rows)


def run_matrix():
    results = {}
    # Same 768 arrivals in each comparison. Interarrival is independent of
    # completion, so this is open-loop offered load, not a CPU MLP claim.
    arrival = []
    for gap in (1., 2., 3., 4., 8., 16., 32., 64.):
        msgs = [Message(i, i * gap) for i in range(768)]
        baseline = one_message_baseline(msgs)
        for timeout in (0., 2., 4., 8., 16., 32., 64.):
            row = simulate(msgs, timeout_ns=timeout)
            row.update(experiment="arrival_timeout", interarrival_ns=gap,
                       offered_data_GBps=64 / gap,
                       baseline_mean_ns=baseline["mean_reassembly_ns"],
                       baseline_offered_over_capacity=gap < 8,
                       slot_offered_over_capacity=gap < 8 / 3,
                       finite_messages=768,
                       baseline_flits=baseline["flits"])
            arrival.append(row)
    results["arrival_timeout"] = arrival

    boundary = []
    for n in range(1, 97):
        for useful in (8, 64):
            for fmt in FORMATS:
                for rollover in (False, True):
                    row = simulate([Message(i, useful_bytes=useful)
                                    for i in range(n)], fmt,
                                   allow_rollover=rollover,
                                   ckid=0x100 if fmt == "hbr" else None)
                    row.update(experiment="burst_boundaries",
                               burst_messages=n,
                               baseline_flits=n)
                    boundary.append(row)
    results["burst_boundaries"] = boundary

    partial = []
    for useful in (1, 2, 4, 8, 16, 32, 63, 64):
        for fmt in FORMATS:
            row = simulate([Message(i, useful_bytes=useful)
                            for i in range(768)], fmt,
                           ckid=0x100 if fmt == "hbr" else None)
            row.update(experiment="partial_write", modified_bytes=useful,
                       opcode="MemWr" if useful == 64 else "MemWrPtl",
                       baseline_wire_bytes=768 * 256)
            partial.append(row)
    results["partial_write"] = partial

    fanout = []
    for n in (3, 6, 12, 24, 48, 96):
        ingress = simulate([Message(i) for i in range(n)])
        for destinations in (1, 2, 3, 4, 6, 8, 12):
            if destinations > n:
                continue
            for physical_egress in (1, destinations):
                # Different final destinations sharing one physical FPort
                # may still co-pack. Splitting is by NEXT PHYSICAL EGRESS.
                groups = [[] for _ in range(physical_egress)]
                for i in range(n):
                    destination = i % destinations
                    groups[destination % physical_egress].append(Message(i))
                for fmt in ("pbr-zero-tail", "pbr-g-required"):
                    egress_results = [simulate(g, fmt) for g in groups if g]
                    count = sum(x["flits"] for x in egress_results)
                    fanout.append({
                        "experiment": "egress_fanout", "burst_messages": n,
                        "destinations": destinations,
                        "physical_egresses": physical_egress,
                        "link_format": fmt,
                        "ingress_flits": ingress["flits"],
                        "egress_flits": count,
                        "wire_amplification": count / ingress["flits"],
                        "meaning": "batch_wire_accounting_not_switch_latency",
                    })
    # Remove duplicated one-destination/one-egress cases.
    results["egress_fanout"] = list({json.dumps(x, sort_keys=True): x
                                     for x in fanout}.values())
    example = simulate([Message(i, useful_bytes=8) for i in range(6)],
                       "pbr-g-required", retain_flits=True)
    results["example"] = example
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path,
                        default=Path("output/experiments/THLink-flit-reference-20261210"))
    parser.add_argument("--self-check-only", action="store_true")
    args = parser.parse_args()
    checks = self_check()
    if args.self_check_only:
        print(json.dumps({"validation": "pass", "checks": checks}, indent=2))
        return
    results = run_matrix()
    args.output.mkdir(parents=True, exist_ok=True)
    script = Path(__file__).resolve()
    provenance = {
        "kind": "isolated_slot_reference_NOT_gem5",
        "python": platform.python_version(),
        "script": str(script),
        "script_sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
        "checks": checks,
        "format": "Standard256B; Slot0=H, Slot1..14=G; MDH disabled",
        "scope": "M2S RwD single headers, full/partial data, BE, rollover",
        "excluded": ["full wire-bit encoding", "68B", "LOpt/HS", "DRS",
                     "multi-data-header", "credits", "ACK/NAK/replay",
                     "real switch pipeline", "DCOH/BI", "CPU/application",
                     "hardware calibration"],
        "bandwidth_GBps": 32, "serialization_ns_per_flit": 8,
        "timeout": "implementation coalescing deadline, NOT ACK CFT",
        "pbr_g_required": "TSP configured and locked for CKID-based device "
                          "encryption; key CKID0x100 preconfigured; crypto "
                          "latency abstracted equally in every comparison",
        "partial_write": "no host/initiator memory encryption, no EMD; "
                         "BE selects first modified_bytes bytes; full64B data",
        "security_semantics": "conditional slot-layout experiment from an "
                              "assumed valid security snapshot; no TSP "
                              "commands, keys or cryptographic validation",
        "receiver": "DATA/BE reassembly at complete flit arrival; NOT MemWr "
                    "transaction completion; no backend/Cmp/cut-through",
        "timing": "deterministic open-loop trace, no random network errors",
        "specification": "THLink4.0 v1.0, 2025-08-13, sections4.3.2-4.3.4",
    }
    (args.output / "provenance.json").write_text(
        json.dumps(provenance, indent=2) + "\n")
    for name, rows in results.items():
        (args.output / f"{name}.json").write_text(
            json.dumps(rows, indent=2) + "\n")
        if isinstance(rows, list):
            write_csv(args.output / f"{name}.csv", rows)
    count = sum(len(v) for v in results.values() if isinstance(v, list))
    print(json.dumps({"output": str(args.output.resolve()),
                      "matrix_cases": count, "checks": checks}, indent=2))


if __name__ == "__main__":
    main()
