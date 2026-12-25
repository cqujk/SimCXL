"""Validate and compile a static pooled/shared CXL/PBR topology.

This module deliberately has no gem5 imports.  It is the boundary between a
declarative topology and the startup snapshot consumed by the model processes.
Addresses are bytes; human input may use explicit binary or decimal suffixes.
No runtime FM or interleaving is accepted. Sharing requires explicit coherent
windows and exact same-group backing aliases; routing uses four direct tables.
"""

import argparse
from collections import defaultdict
from copy import deepcopy
import json
from pathlib import Path
import re


HDM_GRANULARITY = 256 * 1024 * 1024
ADDRESS_LIMIT = 1 << 64
PID_LIMIT = 0xFFF                 # FFFh is reserved for local processing.
SCHEMA_VERSION = 1
FEATURES = {"runtime_fm": False, "sharing": False, "bi": False,
            "interleave_ways": 1}
TRANSPORT = {"link_latency_ps": 10000, "sync_interval_ps": 10000,
             "queue_depth": 2, "ring_entries": 128,
             "send_latency_ps": 2000, "route_latency_ps": 10000,
             "wall_timeout_ms": 120000, "slot_mode": "legacy",
             "pack_timeout_ps": 0, "pack_policy": "fifo",
             "rx_dispatch": "slot-order"}


def quantity(value, label="quantity"):
    """Read a nonnegative integer, hex address, or an explicit byte quantity."""
    if isinstance(value, bool):
        raise ValueError(f"{label}: booleans are not integers")
    if isinstance(value, int):
        result = value
    elif isinstance(value, str):
        value = value.strip()
        match = re.fullmatch(r"([0-9]+)\s*(B|KiB|MiB|GiB|TiB|KB|MB|GB|TB)", value)
        if match:
            number, unit = match.groups()
            scales = {"B": 1, "KiB": 1 << 10, "MiB": 1 << 20,
                      "GiB": 1 << 30, "TiB": 1 << 40,
                      "KB": 10**3, "MB": 10**6, "GB": 10**9, "TB": 10**12}
            result = int(number) * scales[unit]
        else:
            try:
                result = int(value, 0)
            except ValueError as error:
                raise ValueError(f"{label}: expected an integer or explicit byte quantity") from error
    else:
        raise ValueError(f"{label}: expected an integer or explicit byte quantity")
    if result < 0 or result >= ADDRESS_LIMIT:
        raise ValueError(f"{label}: outside the unsigned 64-bit range")
    return result


def _keys(record, allowed, label):
    if not isinstance(record, dict):
        raise ValueError(f"{label}: expected an object")
    unknown = set(record) - set(allowed)
    if unknown:
        raise ValueError(f"{label}: unsupported fields {sorted(unknown)}")


def _required(record, name, label):
    if name not in record:
        raise ValueError(f"{label}: missing {name}")
    return record[name]


def _array(value, label):
    if not isinstance(value, list):
        raise ValueError(f"{label}: expected an array")
    return value


def _pid(value, label):
    result = quantity(value, label)
    if result >= PID_LIMIT:
        raise ValueError(f"{label}: PID must be 12-bit and must not be FFFh")
    return result


def _name(value, label):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", value):
        raise ValueError(f"{label}: expected a safe identifier")
    return value


def _window(record, label, extra=()):
    _keys(record, ("base", "size", *extra), label)
    base = quantity(_required(record, "base", label), label + ".base")
    size = quantity(_required(record, "size", label), label + ".size")
    if not size or base + size >= ADDRESS_LIMIT:
        raise ValueError(f"{label}: empty or overflowing address window")
    if base % HDM_GRANULARITY or size % HDM_GRANULARITY:
        raise ValueError(f"{label}: HDM base and size must be multiples of 256MiB")
    return {"base": base, "size": size}


def _nonoverlap(windows, label):
    previous = None
    for window in sorted(windows, key=lambda item: item[0]):
        base, size = window[:2]
        if previous is not None and base < previous:
            raise ValueError(f"{label}: overlapping ranges / sharing is unsupported")
        previous = base + size


def _contains(window, base, size):
    return window["base"] <= base and base + size <= window["base"] + window["size"]


def normalize_topology(source):
    """Return a checked copy with numeric byte values, retaining source structure."""
    _keys(source, ("schema_version", "description", "features", "transport", "nodes", "links"), "topology")
    if type(source.get("schema_version")) is not int or source["schema_version"] != SCHEMA_VERSION:
        raise ValueError("topology: unsupported schema_version")
    result = {"schema_version": SCHEMA_VERSION,
              "description": str(source.get("description", ""))}
    _keys(source.get("features", {}), FEATURES, "features")
    features = {**FEATURES, **source.get("features", {})}
    _keys(features, FEATURES, "features")
    if (any(type(features[key]) is not type(value) for key, value in FEATURES.items())
            or features["runtime_fm"] or features["interleave_ways"] != 1
            or features["sharing"] != features["bi"]):
        raise ValueError("sharing and BI must be enabled together; only 1-way decode and preconfigured control state are supported")
    result["features"] = features
    _keys(source.get("transport", {}), TRANSPORT, "transport")
    transport = {**TRANSPORT, **source.get("transport", {})}
    _keys(transport, TRANSPORT, "transport")
    transport = {key: value if key in ("slot_mode", "pack_policy", "rx_dispatch") else
                 quantity(value, "transport." + key)
                 for key, value in transport.items()}
    if transport["slot_mode"] not in ("legacy", "packed") or transport["pack_policy"] not in ("fifo", "slot-aware", "critical"):
        raise ValueError("transport: invalid slot_mode or pack_policy")
    if transport["rx_dispatch"] not in ("slot-order", "ndr-first", "responses-first"):
        raise ValueError("transport: invalid rx_dispatch")
    if not all(transport[key] > 0 for key in TRANSPORT
               if key not in ("slot_mode", "pack_timeout_ps", "pack_policy", "rx_dispatch")):
        raise ValueError("transport: all parameters must be positive")
    if transport["sync_interval_ps"] > transport["link_latency_ps"]:
        raise ValueError("transport: sync interval must not exceed link latency")
    if transport["queue_depth"] > 256:
        raise ValueError("transport: queue_depth must be <=256")
    minimum = 24 * transport["queue_depth"] + 8 + (
        transport["link_latency_ps"] - 1) // transport["sync_interval_ps"]
    if transport["ring_entries"] < minimum:
        raise ValueError(f"transport: ring_entries must be >= {minimum}")
    result["transport"] = transport
    raw_nodes = _required(source, "nodes", "topology")
    if not isinstance(raw_nodes, list) or not raw_nodes:
        raise ValueError("nodes: expected a nonempty array")
    nodes, names, host_pids, endpoint_pids, host_ids = [], set(), set(), set(), set()
    for raw in raw_nodes:
        if not isinstance(raw, dict):
            raise ValueError("node: expected an object")
        name = _name(_required(raw, "id", "node"), "node.id")
        if name in names:
            raise ValueError(f"duplicate node {name}")
        names.add(name)
        kind = raw.get("kind")
        node = {"id": name, "kind": kind}
        if kind == "host":
            _keys(raw, ("id", "kind", "pid", "host_id", "windows", "permission_policy"), name)
            if "permission_policy" in raw:
                if raw["permission_policy"] not in ("eager-x", "shared-first"):
                    raise ValueError(f"{name}: invalid permission_policy")
                node["permission_policy"] = raw["permission_policy"]
            node["pid"] = _pid(_required(raw, "pid", name), name + ".pid")
            node["host_id"] = quantity(raw.get("host_id", len(host_ids)), name + ".host_id")
            if node["host_id"] >= 1 << 32:
                raise ValueError(f"{name}: host_id must fit the test source's unsigned parameter")
            if node["pid"] in host_pids or node["host_id"] in host_ids:
                raise ValueError(f"{name}: duplicate host PID or test pattern ID")
            host_pids.add(node["pid"])
            host_ids.add(node["host_id"])
            node["windows"] = []
            for item in _array(_required(raw, "windows", name), name + ".windows"):
                window = _window(item, name + ".window", ("coherent",))
                coherent = item.get("coherent", False)
                if type(coherent) is not bool or (coherent and not features["sharing"]):
                    raise ValueError(f"{name}: coherent windows require sharing and BI")
                if coherent:
                    window["coherent"] = True
                node["windows"].append(window)
            if not node["windows"]:
                raise ValueError(f"{name}: no host windows")
            _nonoverlap([(w["base"], w["size"]) for w in node["windows"]], name)
            node["windows"].sort(key=lambda w: w["base"])
        elif kind == "switch":
            _keys(raw, ("id", "kind", "ports", "decoders", "bindings", "ld_mappings", "routes", "crossbar"), name)
            if "crossbar" in raw:
                spec = raw["crossbar"]
                _keys(spec, ("mode", "cycle_ps", "beat_bytes", "depth", "execution"), name + ".crossbar")
                mode = _required(spec, "mode", name + ".crossbar")
                if mode not in ("fifo", "voq", "cell-voq"):
                    raise ValueError(f"{name}: crossbar mode must be fifo, voq or cell-voq")
                execution = spec.get("execution", "cycle")
                if execution not in ("cycle", "event", "sparse"):
                    raise ValueError(f"{name}: invalid crossbar execution")
                xbar = {"mode": mode, "execution": execution}
                for key, default, maximum in (("cycle_ps", 1000, 2**32-1),
                                               ("beat_bytes", 16, 256),
                                               ("depth", 4, 2**32-1)):
                    value = quantity(spec.get(key, default), name + ".crossbar." + key)
                    if not 1 <= value <= maximum:
                        raise ValueError(f"{name}: invalid crossbar {key}")
                    xbar[key] = value
                if mode == "cell-voq" and (transport["slot_mode"] != "packed" or
                        xbar["beat_bytes"] != 16 or execution != "cycle"):
                    raise ValueError(f"{name}: cell-voq requires packed, 16B cells and cycle execution")
                node["crossbar"] = xbar
            node["ports"], port_names = [], set()
            for port in _array(_required(raw, "ports", name), name + ".ports"):
                _keys(port, ("name", "kind", "pid"), name + ".port")
                pname = _name(_required(port, "name", name), name + ".port.name")
                if pname in port_names:
                    raise ValueError(f"{name}: duplicate port {pname}")
                port_names.add(pname)
                pkind = port.get("kind")
                if pkind not in ("host", "fabric", "mld"):
                    raise ValueError(f"{name}.{pname}: invalid port kind")
                pid = _pid(_required(port, "pid", name), name + ".port.pid")
                if pid in endpoint_pids:
                    raise ValueError(f"{name}: duplicate physical target PID {pid:#x}")
                endpoint_pids.add(pid)
                node["ports"].append({"name": pname, "kind": pkind, "pid": pid})
            if not node["ports"]:
                raise ValueError(f"{name}: no ports")
            node["decoders"] = []
            for decoder in _array(raw.get("decoders", []), name + ".decoders"):
                item = _window(decoder, name + ".decoder", ("host_pid", "target_pid"))
                item.update(host_pid=_pid(_required(decoder, "host_pid", name), name + ".decoder.host_pid"),
                            target_pid=_pid(_required(decoder, "target_pid", name), name + ".decoder.target_pid"))
                node["decoders"].append(item)
            grouped = defaultdict(list)
            for decoder in node["decoders"]:
                grouped[decoder["host_pid"]].append((decoder["base"], decoder["size"]))
            for pid, windows in grouped.items():
                if len(windows) > 32:
                    raise ValueError(f"{name}: more than 32 decoders in one host context")
                _nonoverlap(windows, f"{name}: host {pid:#x} decoders")
            node["bindings"] = []
            seen = set()
            for binding in _array(raw.get("bindings", []), name + ".bindings"):
                _keys(binding, ("host_pid", "local_fabric_pid"), name + ".binding")
                item = {key: _pid(_required(binding, key, name), name + ".binding." + key)
                        for key in ("host_pid", "local_fabric_pid")}
                key = (item["host_pid"], item["local_fabric_pid"])
                if key in seen:
                    raise ValueError(f"{name}: duplicate binding")
                seen.add(key)
                node["bindings"].append(item)
            node["ld_mappings"] = []
            seen, reverse = set(), set()
            for mapping in _array(raw.get("ld_mappings", []), name + ".ld_mappings"):
                _keys(mapping, ("port", "host_pid", "ld_id"), name + ".ld_mapping")
                port = _required(mapping, "port", name)
                pid = _pid(_required(mapping, "host_pid", name), name + ".ld_mapping.host_pid")
                ld = quantity(_required(mapping, "ld_id", name), name + ".ld_mapping.ld_id")
                if port not in port_names or ld >= 16:
                    raise ValueError(f"{name}: unknown MLD port or invalid LD-ID")
                if (port, pid) in seen or (port, ld) in reverse:
                    raise ValueError(f"{name}: an LD must have one private host binding")
                seen.add((port, pid)); reverse.add((port, ld))
                node["ld_mappings"].append({"port": port, "host_pid": pid, "ld_id": ld})
            node["routes"] = []
            seen = set()
            for route in _array(raw.get("routes", []), name + ".routes"):
                _keys(route, ("ingress", "dpid", "egress"), name + ".route")
                ingress, egress = route.get("ingress"), route.get("egress")
                if ingress not in port_names or egress not in port_names or ingress == egress:
                    raise ValueError(f"{name}: unknown port or hairpin route")
                dpid = _pid(_required(route, "dpid", name), name + ".route.dpid")
                if (ingress, dpid) in seen:
                    raise ValueError(f"{name}: duplicate DRT entry")
                seen.add((ingress, dpid))
                node["routes"].append({"ingress": ingress, "dpid": dpid, "egress": egress})
        elif kind == "device":
            _keys(raw, ("id", "kind", "capacity", "backend_base", "ld_decoders",
                        "coherence_groups", "root_lookup_ps"), name)
            capacity = quantity(_required(raw, "capacity", name), name + ".capacity")
            backend = quantity(raw.get("backend_base", 0), name + ".backend_base")
            if not capacity or capacity & (capacity - 1) or backend + capacity >= ADDRESS_LIMIT:
                raise ValueError(f"{name}: native backend capacity must be a nonoverflowing power of two")
            if backend % 64:
                raise ValueError(f"{name}: native backend_base must be 64B cacheline aligned")
            node.update(capacity=capacity, backend_base=backend, ld_decoders=[])
            by_ld = defaultdict(list)
            for decoder in _array(_required(raw, "ld_decoders", name), name + ".ld_decoders"):
                item = _window(decoder, name + ".ld_decoder", ("ld_id", "dpa_skip", "backing_base", "coherent", "share_group"))
                coherent = decoder.get("coherent", False)
                if type(coherent) is not bool or (coherent and not features["sharing"]):
                    raise ValueError(f"{name}: coherent LD decoder requires sharing and BI")
                if coherent:
                    item["coherent"] = True
                if "share_group" in decoder:
                    if not coherent:
                        raise ValueError(f"{name}: share_group requires a coherent LD decoder")
                    item["share_group"] = _name(decoder["share_group"], name + ".share_group")
                item["ld_id"] = quantity(_required(decoder, "ld_id", name), name + ".ld_id")
                item["dpa_skip"] = quantity(decoder.get("dpa_skip", 0), name + ".dpa_skip")
                item["backing_base"] = quantity(_required(decoder, "backing_base", name), name + ".backing_base")
                if item["ld_id"] >= 16 or item["dpa_skip"] % HDM_GRANULARITY:
                    raise ValueError(f"{name}: invalid LD-ID or DPA Skip alignment")
                if item["backing_base"] % HDM_GRANULARITY:
                    raise ValueError(f"{name}: backing_base must be 256MiB aligned")
                by_ld[item["ld_id"]].append(item)
            if not by_ld:
                raise ValueError(f"{name}: no LD decoders")
            if "coherence_groups" in raw:
                groups = _array(raw["coherence_groups"], name + ".coherence_groups")
                coherent_ids = {ld for ld, rows in by_ld.items()
                                if any(row.get("coherent") for row in rows)}
                seen = set()
                if not groups:
                    raise ValueError(f"{name}: empty coherence_groups; omit for flat mode")
                for group in groups:
                    if not _array(group, name + ".group"):
                        raise ValueError(f"{name}: empty coherence group")
                    for ld in group:
                        if type(ld) is not int or ld not in coherent_ids or ld in seen:
                            raise ValueError(f"{name}: invalid or repeated coherent LD {ld}")
                        seen.add(ld)
                if seen != coherent_ids:
                    raise ValueError(f"{name}: groups must cover every coherent LD")
                node["coherence_groups"] = groups
            if "root_lookup_ps" in raw:
                node["root_lookup_ps"] = quantity(raw["root_lookup_ps"], name + ".root_lookup_ps")
            backing_ranges = []
            for ld, decoders in sorted(by_ld.items()):
                if len(decoders) > 10:
                    raise ValueError(f"{name}.LD{ld}: more than 10 device decoders")
                decoders.sort(key=lambda d: d["base"])
                _nonoverlap([(d["base"], d["size"]) for d in decoders], f"{name}.LD{ld}")
                base = decoders[0]["backing_base"]
                extent = 0
                for decoder in decoders:
                    if decoder["backing_base"] != base:
                        raise ValueError(f"{name}.LD{ld}: inconsistent backing_base")
                    extent += decoder["dpa_skip"] + decoder["size"]
                    node["ld_decoders"].append(decoder)
                if base + extent > capacity:
                    raise ValueError(f"{name}.LD{ld}: DPA exceeds device capacity")
                backing_ranges.append((base, extent, ld, decoders))
            for i, (base, extent, ld, decoders) in enumerate(backing_ranges):
                for other_base, other_extent, other_ld, other_decoders in backing_ranges[:i]:
                    if max(base, other_base) >= min(base + extent, other_base + other_extent):
                        continue
                    groups = {d.get("share_group") for d in decoders + other_decoders}
                    if (not features["sharing"] or base != other_base or extent != other_extent
                            or not all(d.get("coherent", False) for d in decoders + other_decoders)
                            or len(groups) != 1 or None in groups):
                        raise ValueError(f"{name}: overlapping LD backing / sharing needs exact coherent aliases with the same share_group")
        else:
            raise ValueError(f"{name}: kind must be host, switch, or device")
        nodes.append(node)
    if not host_pids:
        raise ValueError("topology needs at least one host")
    result["nodes"] = nodes
    by_name = {n["id"]: n for n in nodes}
    host_by_pid = {n["pid"]: n for n in nodes if n["kind"] == "host"}
    physical_targets = {port["pid"] for n in nodes if n["kind"] == "switch" for port in n["ports"]}
    device_targets = {port["pid"] for n in nodes if n["kind"] == "switch" for port in n["ports"] if port["kind"] == "mld"}
    if not host_pids <= physical_targets:
        raise ValueError("each host PID needs a corresponding switch Host Edge port")
    links, peers, dependencies = [], {}, {name: set() for name in names}

    def endpoint(value):
        if not isinstance(value, str) or value.count(".") != 1:
            raise ValueError("link endpoints must have node.port form")
        node_name, port_name = value.split(".")
        if node_name not in by_name:
            raise ValueError(f"unknown endpoint {value}")
        node = by_name[node_name]
        if node["kind"] == "switch":
            matches = [p for p in node["ports"] if p["name"] == port_name]
            if not matches:
                raise ValueError(f"unknown endpoint {value}")
            return node, matches[0]
        if port_name != "link":
            raise ValueError(f"unknown endpoint {value}")
        return node, {"name": "link", "kind": node["kind"], "pid": node.get("pid")}

    for raw in _array(_required(source, "links", "topology"), "links"):
        _keys(raw, ("a", "b", "listen"), "link")
        a, b, listener = raw.get("a"), raw.get("b"), raw.get("listen")
        an, ap = endpoint(a); bn, bp = endpoint(b)
        if an["id"] == bn["id"] or a in peers or b in peers:
            raise ValueError("link has self-connection or a multiply connected port")
        if listener not in (a, b):
            raise ValueError("link must declare exactly one listening endpoint")
        kinds = {ap["kind"], bp["kind"]}
        valid = ((kinds == {"host"} and {an["kind"], bn["kind"]} == {"host", "switch"})
                 or (kinds == {"mld", "device"})
                 or (ap["kind"] == bp["kind"] == "fabric"))
        if not valid:
            raise ValueError(f"incompatible CXL link {a} <-> {b}")
        if kinds == {"host"} and ap["pid"] != bp["pid"]:
            raise ValueError("host PID and connected Host Edge port PID differ")
        peers[a], peers[b] = b, a
        connector = b if listener == a else a
        dependencies[connector.split(".")[0]].add(listener.split(".")[0])
        links.append({"a": a, "b": b, "listen": listener})
    expected_endpoints = {f'{n["id"]}.{p["name"]}' for n in nodes if n["kind"] == "switch" for p in n["ports"]}
    expected_endpoints |= {n["id"] + ".link" for n in nodes if n["kind"] != "switch"}
    if set(peers) != expected_endpoints:
        raise ValueError(f"unconnected ports: {sorted(expected_endpoints - set(peers))}")
    for node in nodes:
        if node["kind"] != "switch":
            continue
        ports = {p["name"]: p for p in node["ports"]}
        fabric_pids = {p["pid"] for p in node["ports"] if p["kind"] == "fabric"}
        for decoder in node["decoders"]:
            if features["sharing"] and decoder["target_pid"] not in device_targets:
                raise ValueError("shared four-table routing requires a final device DSP PID; FPorts do not rewrite DPID")
            if decoder["host_pid"] not in host_by_pid or decoder["target_pid"] not in physical_targets:
                raise ValueError(f'{node["id"]}: decoder uses unknown host or target PID')
        if features["sharing"] and node["bindings"]:
            raise ValueError("shared four-table routing does not use virtual port bindings")
        for binding in node["bindings"]:
            if binding["host_pid"] not in host_by_pid or binding["local_fabric_pid"] not in fabric_pids:
                raise ValueError(f'{node["id"]}: binding must target a local Fabric Port PID')
        for mapping in node["ld_mappings"]:
            if mapping["host_pid"] not in host_by_pid or ports[mapping["port"]]["kind"] != "mld":
                raise ValueError(f'{node["id"]}: LD mapping needs a known host and MLD port')
            peer_node = by_name[peers[node["id"] + "." + mapping["port"]].split(".")[0]]
            if mapping["ld_id"] not in {d["ld_id"] for d in peer_node["ld_decoders"]}:
                raise ValueError(f'{node["id"]}: mapping refers to an absent LD')
        for route in node["routes"]:
            if route["dpid"] not in physical_targets:
                raise ValueError(f'{node["id"]}: route refers to unknown PID')
            output = ports[route["egress"]]
            if output["kind"] != "fabric" and output["pid"] != route["dpid"]:
                raise ValueError(f'{node["id"]}: route DPID must match its non-Fabric output port PID')
    pending = deepcopy(dependencies)
    order = []
    while pending:
        ready = sorted(name for name, deps in pending.items() if not deps)
        if not ready:
            raise ValueError("listener startup dependency cycle; orient listeners in an acyclic order")
        for name in ready:
            order.append(name); del pending[name]
        for deps in pending.values():
            deps.difference_update(ready)
    result["links"] = links
    _trace_paths(result, peers)   # Prove request + response reachability before launch.
    return result


def _trace_paths(topology, peers=None):
    nodes = {n["id"]: n for n in topology["nodes"]}
    if peers is None:
        peers = {}
        for link in topology["links"]:
            peers[link["a"]] = link["b"]; peers[link["b"]] = link["a"]
    paths = []

    def decoder(node, host_pid, base, size):
        found = [d for d in node["decoders"] if d["host_pid"] == host_pid and _contains(d, base, size)]
        if len(found) != 1:
            raise ValueError(f'{node["id"]}: missing HDM coverage for host {host_pid:#x} [{base:#x},+{size:#x})')
        return found[0]["target_pid"]

    def route(node, ingress, dpid):
        found = [r for r in node["routes"] if r["ingress"] == ingress and r["dpid"] == dpid]
        if len(found) != 1:
            raise ValueError(f'{node["id"]}: missing route from {ingress} to PID {dpid:#x}')
        return next(p for p in node["ports"] if p["name"] == found[0]["egress"])

    ownership = {}
    for host in topology["nodes"]:
        if host["kind"] != "host":
            continue
        for window in host["windows"]:
            endpoint = peers[host["id"] + ".link"]
            switch_name, ingress = endpoint.split(".")
            node = nodes[switch_name]
            target = decoder(node, host["pid"], window["base"], window["size"])
            visited, request_path, request_channels = set(), [], []
            while True:
                key = (node["id"], ingress, target)
                if key in visited:
                    raise ValueError(f'PBR request routing loop for {host["id"]}')
                visited.add(key)
                request_path.append(node["id"])
                local_fabric = {p["pid"] for p in node["ports"] if p["kind"] == "fabric"}
                if target in local_fabric:
                    if topology["features"]["sharing"]:
                        raise ValueError("shared four-table routing requires a final device DSP PID; FPorts do not rewrite DPID")
                    if {"host_pid": host["pid"], "local_fabric_pid": target} not in node["bindings"]:
                        raise ValueError(f'{node["id"]}: missing vDSP/vUSP binding for host {host["id"]}')
                    target = decoder(node, host["pid"], window["base"], window["size"])
                    if target in local_fabric:
                        raise ValueError(f'{node["id"]}: local binding does not advance its HDM decode')
                output = route(node, ingress, target)
                peer_node, peer_port = peers[node["id"] + "." + output["name"]].split(".")
                if output["kind"] == "mld":
                    mappings = [m for m in node["ld_mappings"] if m["port"] == output["name"] and m["host_pid"] == host["pid"]]
                    if len(mappings) != 1:
                        raise ValueError(f'{node["id"]}: missing private host to LD mapping')
                    ld = mappings[0]["ld_id"]
                    device = nodes[peer_node]
                    matched = [d for d in device["ld_decoders"] if d["ld_id"] == ld and _contains(d, window["base"], window["size"])]
                    if len(matched) != 1:
                        raise ValueError(f'{peer_node}.LD{ld}: missing device HDM coverage')
                    owner = ownership.setdefault((peer_node, ld), host["id"])
                    if owner != host["id"]:
                        raise ValueError(f'{peer_node}.LD{ld}: the same LD cannot identify two host interfaces')
                    if bool(window.get("coherent", False)) != bool(matched[0].get("coherent", False)):
                        raise ValueError(f'{peer_node}.LD{ld}: host and device coherent region attributes differ')
                    return_node, return_ingress = node, output["name"]
                    break
                if output["kind"] != "fabric":
                    raise ValueError("a memory request was routed to a host port")
                request_channels.append(f'{node["id"]}.{output["name"]}->{peer_node}.{peer_port}')
                node, ingress = nodes[peer_node], peer_port
            visited, response_path, response_channels = set(), [], []
            while True:
                key = (return_node["id"], return_ingress)
                if key in visited:
                    raise ValueError(f'PBR response routing loop for {host["id"]}')
                visited.add(key); response_path.append(return_node["id"])
                output = route(return_node, return_ingress, host["pid"])
                peer_node, peer_port = peers[return_node["id"] + "." + output["name"]].split(".")
                if output["kind"] == "host":
                    if peer_node != host["id"] or output["pid"] != host["pid"]:
                        raise ValueError("response route reaches the wrong host")
                    break
                if output["kind"] != "fabric":
                    raise ValueError("response route reaches a memory device")
                response_channels.append(f'{return_node["id"]}.{output["name"]}->{peer_node}.{peer_port}')
                return_node, return_ingress = nodes[peer_node], peer_port
            paths.append({"host": host["id"], "host_pid": host["pid"], **window,
                          "device": device["id"], "ld_id": ld,
                          "device_pid": target,
                          "request_switches": request_path, "response_switches": response_path,
                          "request_channels": request_channels, "response_channels": response_channels})
    # A loop-free individual path is not sufficient: paths for different hosts
    # can together create a circular fabric-channel dependency.  Requests and
    # responses have separate channel credit pools, so check their graphs
    # independently.  The endpoint/source reserves response capacity.
    for field in ("request_channels", "response_channels"):
        dependencies = defaultdict(set)
        for path in paths:
            channels = path[field]
            for first, second in zip(channels, channels[1:]):
                dependencies[first].add(second)
        seen, active = set(), set()

        def visit(channel):
            if channel in active:
                raise ValueError("static routes create a fabric channel-dependency cycle")
            if channel in seen:
                return
            active.add(channel)
            for successor in dependencies.get(channel, ()):
                visit(successor)
            active.remove(channel); seen.add(channel)

        for channel in list(dependencies):
            visit(channel)
    return paths


def load_topology(path):
    with Path(path).open() as stream:
        return normalize_topology(json.load(stream))


def compile_topology(source, channel_dir, *, queue_depth=None, ring_entries=None,
                     sync_interval_ps=None):
    """Compile checked topology into SimObject parameters and executable paths."""
    source = deepcopy(source)
    transport = source.setdefault("transport", {})
    if queue_depth is not None:
        transport["queue_depth"] = queue_depth
    if ring_entries is not None:
        transport["ring_entries"] = ring_entries
    if sync_interval_ps is not None:
        transport["sync_interval_ps"] = sync_interval_ps
    topology = normalize_topology(source)
    channel = Path(channel_dir).resolve()
    peers, endpoint_links, dependencies, compiled_links = {}, {}, {}, []
    for index, link in enumerate(topology["links"]):
        socket = str(channel / f"l{index}.sock")
        if len(socket.encode()) >= 104:
            raise ValueError("channel directory is too long for Unix-domain sockets")
        compiled = {**link, "socket": socket, "shm": socket + ".shm"}
        compiled_links.append(compiled)
        a, b = link["a"], link["b"]
        peers[a], peers[b] = b, a
        endpoint_links[a] = endpoint_links[b] = compiled
        listener = link["listen"].split(".")[0]
        connector = (b if link["listen"] == a else a).split(".")[0]
        dependencies.setdefault(connector, set()).add(listener)
    nodes = {}
    for node in topology["nodes"]:
        name, kind = node["id"], node["kind"]
        params = {}
        if kind == "host":
            lo, hi = node["windows"][0]["base"], max(w["base"] + w["size"] for w in node["windows"])
            params.update(host_pid=node["pid"], base_address=lo, size=f"{hi-lo}B",
                          ranges=[f'{w["base"]},{w["size"]}' for w in node["windows"]])
            if any(w.get("coherent", False) for w in node["windows"]):
                params["permission_policy"] = node.get("permission_policy", "eager-x")
                params["coherent_ranges"] = [f'{w["base"]},{w["size"]}' for w in node["windows"] if w.get("coherent", False)]
            endpoint = name + ".link"
            link = endpoint_links[endpoint]
            params.update(socket=link["socket"], shm_path=link["shm"], listen=link["listen"] == endpoint)
            extra = {"test": {"host_id": node["host_id"], "base_address": lo, "window_size": hi-lo},
                     "windows": node["windows"]}
        elif kind == "switch":
            index = {p["name"]: i for i, p in enumerate(node["ports"])}
            endpoints = [name + "." + p["name"] for p in node["ports"]]
            params.update(sockets=[endpoint_links[e]["socket"] for e in endpoints],
                          listen=[endpoint_links[e]["listen"] == e for e in endpoints],
                          port_kinds=[p["kind"] for p in node["ports"]],
                          port_pids=[p["pid"] for p in node["ports"]],
                          decoders=[f'{d["host_pid"]},{d["base"]},{d["size"]},{d["target_pid"]}' for d in node["decoders"]],
                          bindings=[f'{b["host_pid"]},{b["local_fabric_pid"]}' for b in node["bindings"]],
                          ld_mappings=[f'{index[m["port"]]},{m["host_pid"]},{m["ld_id"]}' for m in node["ld_mappings"]],
                          routes=[f'{index[r["ingress"]]},{r["dpid"]},{index[r["egress"]]}' for r in node["routes"]])
            if "crossbar" in node:
                xbar = node["crossbar"]
                params.update(xbar_execution=xbar["execution"],
                              xbar_mode=xbar["mode"], xbar_cycle=f'{xbar["cycle_ps"]}ps',
                              xbar_bytes=xbar["beat_bytes"], xbar_depth=xbar["depth"])
            extra = {"ports": node["ports"]}
        else:
            endpoint = name + ".link"
            link = endpoint_links[endpoint]
            params.update(socket=link["socket"], shm_path=link["shm"], listen=link["listen"] == endpoint,
                          backend_base=node["backend_base"], capacity=f'{node["capacity"]}B',
                          ld_decoders=[f'{d["ld_id"]},{d["base"]},{d["size"]},{d["dpa_skip"]},{d["backing_base"]}' for d in node["ld_decoders"]])
            if any(d.get("coherent", False) for d in node["ld_decoders"]):
                params["coherent_ranges"] = [f'{d["ld_id"]},{d["base"]},{d["size"]}' for d in node["ld_decoders"] if d.get("coherent", False)]
                params["shared_backing"] = topology["features"]["sharing"]
                if "coherence_groups" in node:
                    params["coherence_groups"] = [sum(1 << ld for ld in group)
                                                  for group in node["coherence_groups"]]
                if "root_lookup_ps" in node:
                    params["root_lookup_latency"] = f'{node["root_lookup_ps"]}ps'
            extra = {"backend": {"backend_base": node["backend_base"], "capacity_bytes": node["capacity"]},
                     "ld_decoders": node["ld_decoders"]}
        nodes[name] = {"id": name, "kind": kind, "params": params, **extra}
    order, pending = [], {name: set(dependencies.get(name, ())) for name in nodes}
    while pending:
        ready = sorted(name for name, deps in pending.items() if not deps)
        if not ready:
            raise ValueError("listener dependency cycle")
        for name in ready:
            order.append(name); del pending[name]
        for deps in pending.values():
            deps.difference_update(ready)
    return {"schema_version": SCHEMA_VERSION, "features": topology["features"],
            "transport": topology["transport"], "nodes": nodes,
            "links": compiled_links, "launch_order": order,
            "paths": _trace_paths(topology, peers), "source": topology}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("topology", type=Path)
    parser.add_argument("--channel-dir", type=Path, default=Path("/tmp/simcxl-pbr"))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        compiled = compile_topology(load_topology(args.topology), args.channel_dir)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.error(str(error))
    text = json.dumps(compiled, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(text)
    else:
        print(text, end="")


if __name__ == "__main__":
    main()
