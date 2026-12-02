"""Build a repeatable VNA test plan from the station diagram and MQTT inventory."""

import json
import subprocess
import urllib.request
from itertools import combinations, islice
import xml.etree.ElementTree as ET
from collections import defaultdict

import networkx as nx
from measure_v11 import BANDS, band_frequencies, is_ignored, utc_now

HF = tuple(b for b in BANDS if b != "B6")
SPOTS = ("B160", "B20", "B10")
VIRTUAL = {"AB-B3-VNA"}
SOURCE = "VNA-RE:A"


def inventory(host, port):
    result = subprocess.run(
        [
            "mosquitto_sub",
            "-h",
            host,
            "-p",
            str(port),
            "-t",
            "matrigs/0/dt/+/d/+",
            "-W",
            "3",
            "-F",
            "%t %p",
        ],
        capture_output=True,
        text=True,
        timeout=8,
    )
    if result.returncode not in (0, 27) or not result.stdout.strip():
        raise RuntimeError(f"Device discovery failed: {result.stderr.strip()}")
    devices = {}
    for line in result.stdout.splitlines():
        topic, payload = line.split(" ", 1)
        _, _, _, kind, _, uid = topic.split("/")
        status = json.loads(payload)
        devices[uid] = {"type": kind, "bands": status.get("bands", "").split()}
    return devices


def transitions(path):
    for left, right in zip(path, path[1:]):
        uid, pin = left.split(":")
        other, pout = right.split(":")
        if uid == other:
            yield uid, f"{pin}-{pout}"


def settings(job, devices):
    values = {}
    for uid, pair in transitions(job["path"]):
        if is_ignored(uid) or devices[uid]["type"] in ("3PLEXER", "4PLEXER"):
            continue
        values[uid] = (pair, job["band"])
    uid = job["path"][-1].split(":")[0]
    if job["kind"] in ("checkpoint", "screen"):
        values[uid] = (None, job["band"])
    elif job["kind"] == "antenna" and not uid.startswith("A-"):
        values[uid] = ("1-SINK", job["band"])
    return values


def cost(old, new):
    return sum(old.get(k) != new.get(k) for k in old.keys() | new.keys())


def plan(host, port, diagram_url, qualified):
    devices = inventory(host, port)
    if "VNA-RE" not in devices or "LOAD-2KA" not in devices:
        raise ValueError("Missing VNA or load in station inventory")
    with urllib.request.urlopen(diagram_url, timeout=10) as response:
        root = ET.parse(response)
    pins = defaultdict(dict)
    for obj in root.iter("object"):
        uid = obj.get("PORTOFUID")
        if uid in devices and obj.get("PORTTYPE") in ("RFIN", "RFOUT"):
            pins[uid][obj.get("PORT")] = obj.get("PORTTYPE")
    graph = nx.DiGraph()
    for uid, ports in sorted(pins.items()):
        for pin, direction in sorted(ports.items()):
            graph.add_node(f"{uid}:{pin}")
            if direction == "RFIN":
                for out in sorted(p for p in ports if ports[p] == "RFOUT"):
                    graph.add_edge(f"{uid}:{pin}", f"{uid}:{out}")
    for cell in root.iter("mxCell"):
        if not cell.get("EID") or cell.get("edge") != "1":
            continue
        a, b = cell.get("EID").split("^")
        if a in graph and b in graph:
            for src, dst in ((a, b), (b, a)):
                u, p = src.split(":")
                v, q = dst.split(":")
                if pins[u][p] == "RFOUT" and pins[v][q] == "RFIN":
                    graph.add_edge(src, dst)
    if SOURCE not in graph:
        raise ValueError("VNA source absent from topology")
    graphs = {}
    for band in HF:
        nodes = []
        for node in graph:
            uid, pin = node.split(":")
            bands = devices[uid]["bands"]
            if ("*" in bands or band in bands) and (pin not in BANDS or pin == band):
                nodes.append(node)
        graphs[band] = graph.subgraph(nodes)

    targets = [("reference", "LOAD-2KA:1", HF)]
    gaps = []
    eligible = set()
    for uid, device in sorted(devices.items()):
        bands = [b for b in HF if "*" in device["bands"] or b in device["bands"]]
        inputs = sorted(p for p, direction in pins[uid].items() if direction == "RFIN")
        if device["type"] == "ANTENNA" and bands:
            if len(inputs) == 1:
                targets.append(("antenna", f"{uid}:{inputs[0]}", bands))
            else:
                gaps.append(f"{uid} has {len(inputs)} mapped inputs")
        if uid not in VIRTUAL and device["type"] in ("2x1", "RXTX2x1"):
            eligible.update(f"{uid}:{p}" for p in inputs)
    if qualified - eligible:
        raise ValueError(
            f"Invalid physical checkpoint inputs: {sorted(qualified - eligible)}"
        )
    for uid in sorted({p.split(":")[0] for p in eligible}):
        options = {}
        for pin in sorted(p for p in eligible if p.split(":")[0] == uid):
            options[pin] = {
                b
                for b in HF
                if SOURCE in graphs[b]
                and pin in graphs[b]
                and nx.has_path(graphs[b], SOURCE, pin)
            }

        # Keep a band-limited input measurable even if the other input is broadband.
        def score(bands):
            return (
                sum(bool(opts.intersection(bands)) for opts in options.values()),
                len(set(bands).intersection(SPOTS)),
                sum(len(opts.intersection(bands)) for opts in options.values()),
            )

        bands = max(combinations(HF, 3), key=score)
        for pin, possible in options.items():
            selected = [b for b in bands if b in possible]
            if not selected:
                gaps.append(
                    f"{pin} has no band-compatible VNA route in the three spot bands"
                )
                continue
            kind = "checkpoint" if pin in qualified else "screen"
            targets.append((kind, pin, selected))
    jobs = []
    exercised = set()
    for kind, endpoint, bands in targets:
        for band in bands:
            g = graphs[band]
            if (
                SOURCE not in g
                or endpoint not in g
                or not nx.has_path(g, SOURCE, endpoint)
            ):
                gaps.append(f"{endpoint} {band} has no band-compatible VNA route")
                continue
            paths = nx.all_shortest_paths(g, SOURCE, endpoint)
            supplemental = kind in ("checkpoint", "screen")
            if supplemental:
                shortest = nx.shortest_path_length(g, SOURCE, endpoint)
                paths = [
                    p
                    for p in islice(nx.shortest_simple_paths(g, SOURCE, endpoint), 40)
                    if len(p) - 1 <= shortest + 4
                ]

            # Favor untested connections only for supplemental checkpoint routes.
            def rank(path):
                gain = len(set(transitions(path)) - exercised) if supplemental else 0
                return -gain, len(path), tuple(path)

            path = min(paths, key=rank)
            exercised.update(transitions(path))
            jobs.append(
                dict(
                    kind=kind,
                    endpoint=endpoint,
                    band=band,
                    path=path,
                    frequencies=band_frequencies(band, kind == "antenna"),
                )
            )
    # Some connections can only be reached by a longer route to the load or
    # a different approach to an AB. Keep all antenna routes fixed.
    connections = set()
    bands_needed = set()

    def band_specific(uid):
        return devices[uid]["type"] in ("BPF", "3PLEXER", "4PLEXER", "AMP")

    for band, g in graphs.items():
        if SOURCE in g:
            reachable = nx.descendants(g, SOURCE)
            for a, b in g.edges():
                if a in reachable and a.split(":")[0] not in VIRTUAL:
                    for uid, pair in transitions([a, b]):
                        connections.add((uid, pair))
                        if band_specific(uid):
                            bands_needed.add((band, uid, pair))
    bands_seen = {(j["band"], u, p) for j in jobs for u, p in transitions(j["path"])}
    endpoints = [j for j in jobs if j["kind"] != "antenna"]
    for band, g in graphs.items():
        goals = {j["endpoint"]: j["kind"] for j in endpoints if j["band"] == band}
        candidates = set()
        missing = (connections - exercised) | {
            (u, p) for b, u, p in bands_needed - bands_seen if b == band
        }
        for uid, pair in sorted(missing):
            pin, pout = pair.split("-", 1)
            left, right = f"{uid}:{pin}", f"{uid}:{pout}"
            if not g.has_edge(left, right) or not nx.has_path(g, SOURCE, left):
                continue
            prefix = nx.shortest_path(g, SOURCE, left)
            for dest, tail in nx.single_source_shortest_path(g, right).items():
                if dest in goals and not set(prefix).intersection(tail):
                    path = tuple(prefix + tail)
                    devices_on_path = [u for u, _ in transitions(path)]
                    if len(devices_on_path) == len(set(devices_on_path)):
                        candidates.add(path)
        while candidates:

            def coverage(path):
                pairs = set(transitions(path))
                specific = {(band, u, p) for u, p in pairs if band_specific(u)}
                return len(pairs - exercised) + len(
                    (specific & bands_needed) - bands_seen
                )

            path = min(candidates, key=lambda p: (-coverage(p), len(p), p))
            if not coverage(path):
                break
            candidates.remove(path)
            endpoint = path[-1]
            kind = goals[endpoint]
            jobs.append(
                dict(
                    kind="load-route" if kind == "reference" else kind,
                    endpoint=endpoint,
                    band=band,
                    path=list(path),
                    frequencies=band_frequencies(band, False),
                )
            )
            exercised.update(transitions(path))
            bands_seen.update((band, u, p) for u, p in transitions(path))
    planned = sorted(f"{u}:{p}" for u, p in exercised if u not in VIRTUAL)
    return dict(
        created=utc_now(),
        diagram=diagram_url,
        uncovered_bands=sorted(f"{b} {u}:{p}" for b, u, p in bands_needed - bands_seen),
        devices=devices,
        jobs=jobs,
        gaps=gaps,
        unqualified=sorted(eligible - qualified),
        planned_connections=planned,
        uncovered=sorted(f"{u}:{p}" for u, p in connections - exercised),
    )
