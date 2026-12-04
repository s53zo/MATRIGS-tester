"""Build a repeatable VNA test plan from the station diagram and MQTT inventory."""

import json
import re
import subprocess
import urllib.request
from itertools import groupby
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict, deque
from functools import cache

import networkx as nx
from relay_switching import KNOWN_DRIVERS, VIRTUAL, RelayModel, driver_types
from measure_v11 import (
    BANDS,
    CHECKPOINT_BAND,
    CHECKPOINT_HZ,
    band_frequencies,
    is_ignored,
    utc_now,
)

HF = tuple(b for b in BANDS if b != "B6")
SOURCE = "VNA-RE:A"
BYPASS = "BPF-TX-B-BYPASS"
DEFAULT_DIAGRAM = "http://10.0.10.9/diagram.xml"


def excluded_selector(name):
    """Station selectors AB-A1, AB-B2, etc. only participate in routing."""
    return re.fullmatch(r"AB-[AB][0-9]+", name.partition(":")[0]) is not None


def terminated_input(devices, endpoint):
    uid, port = endpoint.split(":")
    return (
        uid not in VIRTUAL
        and not excluded_selector(uid)
        and devices.get(uid, {}).get("type") == "2x1"
        and port in {"1", "2"}
    )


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
    models = driver_types(host)
    devices = {}
    for line in result.stdout.splitlines():
        topic, payload = line.split(" ", 1)
        _, _, _, kind, _, uid = topic.split("/")
        status = json.loads(payload)
        devices[uid] = {"type": kind, "bands": status.get("bands", "").split()}
        if uid in models:
            devices[uid]["relay_driver"] = models[uid]
    return devices


def transitions(path):
    for left, right in zip(path, path[1:]):
        uid, pin = left.split(":")
        other, pout = right.split(":")
        if uid == other:
            yield uid, f"{pin}-{pout}"


def uses_bypass(path):
    prefix = BYPASS + ":"
    return any(
        a.startswith(prefix) and b.startswith(prefix) for a, b in zip(path, path[1:])
    )


def physical_path(path):
    devices = [uid for uid, _ in groupby(pin.split(":")[0] for pin in path)]
    return len(path) == len(set(path)) and len(devices) == len(set(devices))


def route_through(graph, endpoint, via=None, then=None):
    """Find a feasible RF path through the requested contacts in order."""
    if SOURCE not in graph or endpoint not in graph:
        return None
    # A terminated input must be the first pin visited on its physical device.
    target_uid = endpoint.split(":")[0]
    blocked = {n for n in graph if n != endpoint and n.split(":")[0] == target_uid}
    contacts = [edge for edge in (via, then) if edge]
    if any(set(edge) & blocked or not graph.has_edge(*edge) for edge in contacts):
        return None
    graph = nx.restricted_view(graph, blocked, [])
    # For ordinary device crossbars the first shortest path is already valid.
    # A compulsory contact can instead create a loop at a shared upstream relay.
    # A physically valid alternative must omit at least one entry edge of that loop.
    queue = deque([frozenset()])
    visited = set(queue)
    for _ in range(128):
        if not queue:
            return None
        excluded = queue.popleft()
        g = nx.restricted_view(graph, [], excluded) if excluded else graph
        try:
            if any(not g.has_edge(*edge) for edge in contacts):
                continue
            start = SOURCE
            path = []
            for inlet, outlet in contacts:
                path.extend(nx.shortest_path(g, start, inlet))
                start = outlet
            path.extend(nx.shortest_path(g, start, endpoint))
        except nx.NetworkXNoPath:
            continue
        if physical_path(path):
            return tuple(path)
        entries = {SOURCE.split(":")[0]: None}
        for left, right in zip(path, path[1:]):
            uid = right.split(":")[0]
            if left.split(":")[0] == uid:
                continue
            edge = (left, right)
            if uid in entries:
                for cut in (entries[uid], edge):
                    if cut and excluded | {cut} not in visited:
                        child = excluded | {cut}
                        visited.add(child)
                        queue.append(child)
                break
            entries[uid] = edge
    if queue:
        raise ValueError(
            f"Physical route search exceeded its loop budget for {endpoint}"
        )
    return None


def bypass_contacts(graph):
    return sorted(
        (a, b)
        for a, b in graph.edges
        if a.startswith(BYPASS + ":") and b.startswith(BYPASS + ":")
    )


def bypass_paths(graph, endpoints):
    """Keep the preferred route plus diverse detours around individual devices."""
    if SOURCE not in graph:
        return
    internal = defaultdict(list)
    for a, b in graph.edges:
        uid = a.split(":")[0]
        if uid == b.split(":")[0] and uid not in VIRTUAL | {BYPASS}:
            internal[uid].append((a, b))
    for contact in bypass_contacts(graph):
        ahead = nx.ancestors(graph, contact[0])
        beyond = nx.descendants(graph, contact[1])
        for endpoint in sorted(endpoints):
            best = route_through(graph, endpoint, contact)
            if best is None:
                continue
            yield best
            seen = {best}
            for uid in dict.fromkeys(pin.split(":")[0] for pin in best[1:-1]):
                if uid in {BYPASS, endpoint.split(":")[0]}:
                    continue
                g = nx.restricted_view(
                    graph, [n for n in graph if n.split(":")[0] == uid], []
                )
                alternate = route_through(g, endpoint, contact)
                if alternate and alternate not in seen:
                    seen.add(alternate)
                    yield alternate
            # Deleting one device on the best path only exposes one sibling of a
            # many-way split. Target other reachable devices explicitly, once each.
            covered = {p.split(":")[0] for route in seen for p in route}
            approaches = nx.ancestors(graph, endpoint)
            for uid, edges in sorted(internal.items()):
                if uid in covered:
                    continue
                for edge in edges:
                    if edge[1] not in approaches:
                        continue
                    if edge[0] in beyond:
                        alternate = route_through(graph, endpoint, contact, edge)
                    elif edge[1] in ahead:
                        alternate = route_through(graph, endpoint, edge, contact)
                    else:
                        continue
                    if alternate:
                        covered.update(pin.split(":")[0] for pin in alternate)
                        yield alternate
                        break


def recovery_path(
    graph, endpoint, blocked_devices, blocked_edges, *, bypass_only=False
):
    g = nx.restricted_view(
        graph, [n for n in graph if n.split(":")[0] in blocked_devices], blocked_edges
    )
    preferred = [p for c in bypass_contacts(g) if (p := route_through(g, endpoint, c))]
    return (
        min(preferred, key=lambda p: (len(p), p))
        if preferred
        else (None if bypass_only else route_through(g, endpoint))
    )


def settings(job, devices):
    if not physical_path(job["path"]):
        raise ValueError("A VNA path cannot re-enter a physical device")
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


def relay_cost(old, new, devices=None):
    """Estimated relay output transitions, then required device commands."""
    model = RelayModel(devices or {})
    return model.transition(model.state(old), model.state(new))


def discover_catalog(host, port, diagram_url, qualified=frozenset()):
    try:
        devices = inventory(host, port)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as err:
        raise RuntimeError(f"Could not read the station MQTT inventory: {err}") from err
    if "VNA-RE" not in devices or "LOAD-2KA" not in devices:
        raise ValueError("Missing VNA or load in station inventory")
    try:
        with urllib.request.urlopen(diagram_url, timeout=10) as response:
            root = ET.parse(response)
    except (OSError, ET.ParseError, ValueError) as err:
        raise RuntimeError(
            f"Could not read the station diagram at {diagram_url}: {err}"
        ) from err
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
            if (
                devices[uid]["type"] != "RTX"
                and ("*" in bands or band in bands)
                and (pin not in BANDS or pin == band)
            ):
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
        eligible.update(
            f"{uid}:{p}" for p in inputs if terminated_input(devices, f"{uid}:{p}")
        )
    if qualified - eligible:
        raise ValueError(
            f"Invalid physical checkpoint inputs: {sorted(qualified - eligible)}"
        )
    for pin in sorted(eligible):
        targets.append(("checkpoint", pin, [CHECKPOINT_BAND]))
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
                if kind == "checkpoint":
                    gaps.append(
                        f"{endpoint} has no VNA route at {CHECKPOINT_HZ // 1000} kHz"
                    )
                else:
                    gaps.append(f"{endpoint} {band} has no band-compatible VNA route")
                continue
            route = route_through(g, endpoint)
            if route is None:
                gaps.append(f"{endpoint} {band} has no physically valid VNA route")
                continue
            path = list(route)
            exercised.update(transitions(path))
            jobs.append(
                dict(
                    kind=kind,
                    endpoint=endpoint,
                    band=band,
                    path=path,
                    frequencies=band_frequencies(
                        band, kind == "antenna", endpoint=endpoint, kind=kind
                    ),
                )
            )
    # Some connections can only be reached by a longer route to the load or
    # a different approach to an AB, or a band-specific chain to an antenna.
    connections = set()
    bands_needed = set()

    def band_specific(uid):
        return devices[uid]["type"] in ("BPF", "3PLEXER", "4PLEXER", "AMP")

    for band, g in graphs.items():
        if SOURCE in g:
            reachable = nx.descendants(g, SOURCE)
            for a, b in g.edges():
                if (
                    a in reachable
                    and not excluded_selector(a)
                    and a.split(":")[0] not in VIRTUAL
                ):
                    for uid, pair in transitions([a, b]):
                        connections.add((uid, pair))
                        if band_specific(uid):
                            bands_needed.add((band, uid, pair))
    bands_seen = {(j["band"], u, p) for j in jobs for u, p in transitions(j["path"])}
    endpoints = [j for j in jobs if j["kind"] != "antenna"]
    covered_devices = set().union(*(physical_devices(j) for j in jobs))
    for band, g in graphs.items():
        if SOURCE not in g:
            continue
        goals = {j["endpoint"]: j["kind"] for j in endpoints if j["band"] == band}
        antenna_goals = {
            j["endpoint"] for j in jobs if j["kind"] == "antenna" and j["band"] == band
        }
        candidates = set()
        missing = (connections - exercised) | {
            (u, p) for b, u, p in bands_needed - bands_seen if b == band
        }
        for uid, pair in sorted(missing):
            pin, pout = pair.split("-", 1)
            left, right = f"{uid}:{pin}", f"{uid}:{pout}"
            if not g.has_edge(left, right) or not nx.has_path(g, SOURCE, left):
                continue
            for dest in sorted(
                goals.keys() | (antenna_goals if uid not in covered_devices else set())
            ):
                path = route_through(g, dest, (left, right))
                if path:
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
            kind = goals.get(endpoint, "antenna")
            jobs.append(
                dict(
                    kind="load-route" if kind == "reference" else kind,
                    endpoint=endpoint,
                    band=band,
                    path=list(path),
                    frequencies=band_frequencies(
                        band, kind == "antenna", endpoint=endpoint, kind=kind
                    ),
                )
            )
            covered_devices.update(physical_devices(jobs[-1]))
            exercised.update(transitions(path))
            bands_seen.update((band, u, p) for u, p in transitions(path))
    # Save deterministic detours separately. Each avoids at least one device
    # on the primary route and is available for coverage, recovery or RF controls.
    for job in jobs:
        path = job["path"]
        g = graphs[job["band"]]
        alternatives = set()
        for uid in sorted({p.split(":")[0] for p in path[1:-1]} - VIRTUAL):
            detour = nx.restricted_view(
                g, list(f"{uid}:{pin}" for pin in pins[uid]), []
            )
            alternate = route_through(detour, job["endpoint"])
            if alternate:
                alternatives.add(alternate)
        if alternatives:
            job["alternatives"] = [
                list(p) for p in sorted(alternatives, key=lambda p: (len(p), p))
            ]
    # Keep diverse bypass alternatives; recovery can also query the live graph.
    # Preserve the old paths for fault isolation and exact-route history.
    for band, g in graphs.items():
        primary = {}
        for job in jobs:
            if job["band"] == band:
                primary.setdefault(job["endpoint"], job)
        preferred = defaultdict(set)
        for path in bypass_paths(g, set(primary)):
            preferred[path[-1]].add(path)
        for endpoint, paths in preferred.items():
            job = primary[endpoint]
            best = min(paths, key=lambda p: (len(p), p))
            paths.update(map(tuple, job.get("alternatives", [])))
            paths.add(tuple(job["path"]))
            paths.remove(best)
            job["path"] = list(best)
            job["alternatives"] = [
                list(p) for p in sorted(paths, key=lambda p: (len(p), p))
            ]
            exercised.update(transitions(best))
            bands_seen.update((band, u, p) for u, p in transitions(best))
    planned = sorted(
        f"{u}:{p}"
        for u, p in exercised
        if not excluded_selector(u) and u not in VIRTUAL
    )
    catalog = dict(
        created=utc_now(),
        diagram=diagram_url,
        uncovered_bands=sorted(f"{b} {u}:{p}" for b, u, p in bands_needed - bands_seen),
        devices=devices,
        jobs=jobs,
        gaps=gaps,
        unqualified=[],
        reachable_connections=sorted(f"{u}:{p}" for u, p in connections),
        reachable_band_connections=sorted(f"{b} {u}:{p}" for b, u, p in bands_needed),
        planned_connections=planned,
        uncovered=sorted(f"{u}:{p}" for u, p in connections - exercised),
    )
    return catalog, graphs


def plan(host, port, diagram_url, qualified):
    catalog, _ = discover_catalog(host, port, diagram_url, qualified)
    candidates = candidate_routes(catalog)
    if not candidates:
        raise ValueError("The live station topology contains no measurable VNA routes.")
    return coverage_plan(catalog, candidates)


def physical_devices(job):
    """Devices for which this particular RF path supplies measurement evidence."""
    return (
        {pin.split(":")[0] for pin in job["path"] if not excluded_selector(pin)}
        - VIRTUAL
        - {SOURCE.split(":")[0]}
    )


def candidate_routes(manifest):
    routes = {}
    catalog = manifest.get("route_catalog", manifest["jobs"])
    # Preserve the role of primary routes when a detour leads to the same path.
    for detours in (False, True):
        for job in catalog:
            if job.get("fallback_for") or job["endpoint"].split(":")[0] in VIRTUAL:
                continue
            if job["kind"] in {"screen", "checkpoint"}:
                # Older plans also listed RX/TX inputs as provisional endpoints.
                if job["band"] != CHECKPOINT_BAND or not terminated_input(
                    manifest["devices"], job["endpoint"]
                ):
                    continue
                job = dict(job, kind="checkpoint", frequencies=[CHECKPOINT_HZ])
            paths = job.get("alternatives", []) if detours else [job["path"]]
            for path in paths:
                if not physical_path(path):
                    continue
                if path[0] != SOURCE or path[-1] != job["endpoint"]:
                    raise ValueError(f"Invalid VNA route to {job['endpoint']}")
                if any(
                    manifest["devices"].get(pin.split(":")[0], {}).get("type") == "RTX"
                    for pin in path
                ):
                    raise ValueError("A VNA route cannot cross a QSO transceiver")
                route = {k: v for k, v in job.items() if k != "alternatives"}
                route["path"] = path
                if detours and route["kind"] == "reference":
                    route["kind"] = "load-route"
                routes.setdefault((job["band"], tuple(path)), route)
    return list(routes.values())


def switching_distances(routes, devices, visits, current, current_a1=None):
    model = RelayModel(devices)
    states = [model.state(settings(j, devices), j["frequencies"]) for j in routes]
    states.extend((model.state(current, current_a1=current_a1), model.state({})))
    # Lexicographic objective across the entire tour, including the final release.
    max_writes = 2 * len(devices) + max(s.sweep_writes for s in states) + 2
    scale = max_writes * (visits + 1) + 1

    @cache
    def distance(left, right):
        changes, writes = model.transition(states[left], states[right])
        return changes * scale + writes

    return distance


def switching_estimate(jobs, devices):
    model = RelayModel(devices)
    previous = model.state({})
    changes = writes = 0
    estimated = set()
    for j in jobs:
        wanted = settings(j, devices)
        state = model.state(wanted, j["frequencies"])
        transitions, commands = model.transition(previous, state)
        changes += transitions
        writes += commands
        previous = state
        estimated.update(
            uid
            for uid in wanted
            if uid not in VIRTUAL
            and devices[uid].get("relay_driver") not in KNOWN_DRIVERS
        )
    transitions, commands = model.transition(previous, model.state({}))
    return dict(
        output_changes=changes + transitions,
        device_writes=writes + commands,
        contact_estimate_devices=sorted(estimated),
    )


def order_visits(original, distance, fixed=0, extra_seed=None):
    """Compare the supplied order with nearest-neighbour and improve the entire tour."""

    def total(tour):
        return sum(distance(a, b) for a, b in zip([-2, *tour], [*tour, -1]))

    tour = original[:fixed]
    pending = original[fixed:]
    while pending:
        previous = tour[-1] if tour else -2
        best = min(pending, key=lambda i: distance(previous, i))
        tour.append(best)
        pending.remove(best)
    seeds = [original, tour, original[:fixed] + original[fixed:][::-1]]
    if extra_seed is not None:
        seeds.append(extra_seed)
    return min(
        (improve_order(seed.copy(), distance, fixed) for seed in seeds), key=total
    )


def improve_order(tour, distance, fixed):
    """Apply the best strictly cheaper relocation or segment reversal until neither helps."""
    while True:
        # Reversing a run of visits also reverses its internal legs. Entering
        # and releasing a device can have different command counts.
        backward = [0]
        for a, b in zip(tour, tour[1:]):
            backward.append(backward[-1] + distance(b, a) - distance(a, b))
        best_delta = 0
        move = None
        for pos in range(fixed, len(tour)):
            current = tour[pos]
            left = tour[pos - 1] if pos else -2
            right = tour[pos + 1] if pos + 1 < len(tour) else -1
            removed = (
                distance(left, right)
                - distance(left, current)
                - distance(current, right)
            )
            for gap in range(fixed, len(tour) + 1):
                if gap in (pos, pos + 1):
                    continue
                a = tour[gap - 1] if gap else -2
                b = tour[gap] if gap < len(tour) else -1
                delta = (
                    removed
                    + distance(a, current)
                    + distance(current, b)
                    - distance(a, b)
                )
                if delta < best_delta:
                    best_delta = delta
                    if gap < pos:
                        move = gap, pos + 1, [current, *tour[gap:pos]]
                    else:
                        move = pos, gap, [*tour[pos + 1 : gap], current]
            # Move two or three adjacent visits together to preserve a shared setup.
            for size in (2, 3):
                stop = pos + size
                if stop > len(tour):
                    break
                last = tour[stop - 1]
                after = tour[stop] if stop < len(tour) else -1
                removed_block = (
                    distance(left, after)
                    - distance(left, current)
                    - distance(last, after)
                )
                for gap in range(fixed, len(tour) + 1):
                    if pos <= gap <= stop:
                        continue
                    a = tour[gap - 1] if gap else -2
                    b = tour[gap] if gap < len(tour) else -1
                    delta = (
                        removed_block
                        + distance(a, current)
                        + distance(last, b)
                        - distance(a, b)
                    )
                    if delta < best_delta:
                        best_delta = delta
                        if gap < pos:
                            move = gap, stop, tour[pos:stop] + tour[gap:pos]
                        else:
                            move = pos, gap, tour[stop:gap] + tour[pos:stop]
            for end in range(pos + 1, len(tour)):
                last = tour[end]
                after = tour[end + 1] if end + 1 < len(tour) else -1
                delta = (
                    distance(left, last)
                    + distance(current, after)
                    - distance(left, current)
                    - distance(last, after)
                    + backward[end]
                    - backward[pos]
                )
                if delta < best_delta:
                    best_delta = delta
                    move = pos, end + 1, tour[pos : end + 1][::-1]
        if move is None:
            return tour
        start, stop, replacement = move
        tour[start:stop] = replacement


def optimize_schedule(jobs, candidates, devices, required, established):
    """Substitute comparable routes and remove redundant trips without losing coverage."""
    if not jobs:
        return []
    indices = {id(job): i for i, job in enumerate(candidates)}
    tour = [indices[id(job)] for job in jobs]
    distance = switching_distances(candidates, devices, len(jobs), {})
    members = [physical_devices(job) for job in candidates]
    bypass = [uses_bypass(j["path"]) for j in candidates]
    measured = [(j["band"], tuple(j["path"])) in established for j in candidates]
    alternatives = defaultdict(list)
    groups = []
    pairs = []
    for i, j in enumerate(candidates):
        pair = (j["endpoint"], j["band"])
        group = (
            "reference" if j["kind"] == "load-route" else j["kind"],
            pair,
            tuple(j["frequencies"]),
        )
        pairs.append(pair)
        groups.append(group)
        alternatives[group].append(i)

    preferred_pairs = {pair for pair, via in zip(pairs, bypass) if via}
    eligible = [via or pair not in preferred_pairs for pair, via in zip(pairs, bypass)]
    fixed = int(jobs[0]["kind"] in {"reference", "load-route"})
    # Offer a path-ordered starting point alongside the greedy seeds. Only the
    # cost of the resulting complete tour determines which one survives.
    path_seed = tour[:fixed] + sorted(
        tour[fixed:], key=lambda i: (candidates[i]["path"], candidates[i]["band"])
    )
    while True:
        tour = order_visits(tour, distance, fixed, path_seed)
        path_seed = None
        counts = Counter(uid for i in tour for uid in members[i])
        visits = Counter(pairs[i] for i in tour if eligible[i])
        used = set(tour)
        best_score = (0, 0, 0, 0)
        edit = None
        for pos, current in enumerate(tour):
            essential = {uid for uid in members[current] if counts[uid] == 1}
            redundant = pairs[current] not in required or (
                (not eligible[current] or visits[pairs[current]] > 1)
                and not measured[current]
            )
            if pos >= fixed and not essential and redundant:
                edit = pos, None, pos
                break
            left = tour[pos - 1] if pos else -2
            right = tour[pos + 1] if pos + 1 < len(tour) else -1
            edges = distance(left, current) + distance(current, right)
            for other in alternatives[groups[current]]:
                if (
                    (eligible[current] and not eligible[other])
                    or other in used
                    or not essential.issubset(members[other])
                ):
                    continue
                delta = distance(left, other) + distance(other, right) - edges
                insertion = pos
                # A cheaper alternative can be far from this visit. Score replacing
                # the route AND moving it alongside any compatible part of the tour.
                if pos >= fixed:
                    removed = distance(left, right) - edges
                    for gap in range(fixed, len(tour) + 1):
                        if gap in (pos, pos + 1):
                            continue
                        before = tour[gap - 1] if gap else -2
                        after = tour[gap] if gap < len(tour) else -1
                        change = (
                            removed
                            + distance(before, other)
                            + distance(other, after)
                            - distance(before, after)
                        )
                        if change < delta:
                            delta = change
                            insertion = gap if gap < pos else gap - 1
                score = (
                    -len(members[other] - counts.keys()),
                    int(bypass[current]) - int(bypass[other]),
                    int(measured[current]) - int(measured[other]),
                    delta,
                )
                if score < best_score:
                    best_score, edit = score, (pos, other, insertion)
        if edit is None:
            # Two neighbouring measurements may need to exchange responsibility
            # for a branch. Neither route substitution is feasible on its own.
            best_delta = 0
            exchange = None
            for pos, (first, second) in enumerate(zip(tour, tour[1:])):
                if groups[first] == groups[second]:
                    continue
                needed = {
                    uid
                    for uid in members[first] | members[second]
                    if counts[uid] == (uid in members[first]) + (uid in members[second])
                }
                left = tour[pos - 1] if pos else -2
                right = tour[pos + 2] if pos + 2 < len(tour) else -1
                old_cost = (
                    distance(left, first)
                    + distance(first, second)
                    + distance(second, right)
                )
                for a in alternatives[groups[first]]:
                    if (
                        a in used
                        or eligible[a] < eligible[first]
                        or measured[a] < measured[first]
                    ):
                        continue
                    missing = needed - members[a]
                    for b in alternatives[groups[second]]:
                        if (
                            b in used
                            or eligible[b] < eligible[second]
                            or measured[b] < measured[second]
                            or not missing.issubset(members[b])
                        ):
                            continue
                        delta = (
                            distance(left, a)
                            + distance(a, b)
                            + distance(b, right)
                            - old_cost
                        )
                        if delta < best_delta:
                            best_delta, exchange = delta, (pos, a, b)
            if exchange is None:
                return [candidates[i] for i in tour]
            pos, a, b = exchange
            tour[pos : pos + 2] = [a, b]
            continue
        pos, replacement, insertion = edit
        tour.pop(pos)
        if replacement is not None:
            tour.insert(insertion, replacement)


def connection_coverage(manifest, jobs):
    pairs = {
        (j["band"], f"{u}:{p}")
        for j in jobs
        for u, p in transitions(j["path"])
        if not excluded_selector(u) and u not in VIRTUAL
    }
    scheduled = {pair for _, pair in pairs}
    reachable = (
        set(
            manifest.get(
                "reachable_connections", manifest.get("planned_connections", [])
            )
        )
        | set(manifest.get("uncovered", []))
        | scheduled
    )
    reachable_bands = set(manifest.get("reachable_band_connections", [])) | set(
        manifest.get("uncovered_bands", [])
    )
    scheduled_bands = {f"{band} {pair}" for band, pair in pairs} & reachable_bands
    return dict(
        planned_connections=sorted(scheduled),
        scheduled_band_connections=sorted(scheduled_bands),
        reachable_connections=sorted(reachable),
        reachable_band_connections=sorted(reachable_bands),
        uncovered=sorted(reachable - scheduled),
        uncovered_bands=sorted(reachable_bands - scheduled_bands),
    )


def coverage_plan(manifest, candidates, established=frozenset()):
    devices = manifest["devices"]
    members = {id(j): physical_devices(j) for j in candidates}
    bypass = {id(j): uses_bypass(j["path"]) for j in candidates}
    preferred_pairs = {(j["endpoint"], j["band"]) for j in candidates if bypass[id(j)]}
    model = RelayModel(devices)
    states = {
        id(j): model.state(settings(j, devices), j["frequencies"]) for j in candidates
    }
    goals = set().union(*members.values())
    spots = [j for j in candidates if j["kind"] != "antenna"]
    spot_devices = set().union(*(members[id(j)] for j in spots))
    required = [
        j
        for j in candidates
        if j["kind"] in {"antenna", "checkpoint"}
        and (bypass[id(j)] or (j["endpoint"], j["band"]) not in preferred_pairs)
    ]
    remaining = set(goals)
    jobs = []
    previous = model.state({})

    def add(job):
        nonlocal previous
        jobs.append(job)
        remaining.difference_update(members[id(job)])
        previous = states[id(job)]

    references = [j for j in spots if j["kind"] == "reference"]
    if references:
        reference_pairs = {(j["endpoint"], j["band"]) for j in references}
        references.extend(
            j
            for j in spots
            if j["kind"] == "load-route"
            and bypass[id(j)]
            and (j["endpoint"], j["band"]) in reference_pairs
        )
        add(
            min(
                references,
                key=lambda j: (
                    j["band"] != "B20",
                    not bypass[id(j)],
                    j["kind"] != "reference",
                    len(j["path"]),
                    j["path"],
                ),
            )
        )

    def endpoint_rank(j):
        gain = remaining & members[id(j)]
        return (
            -len(gain - spot_devices),
            (j["band"], tuple(j["path"])) not in established,
            -len(gain),
            model.transition(previous, states[id(j)]),
            len(j["path"]),
            j["endpoint"],
            j["band"],
            j["path"],
        )

    while required:
        job = min(required, key=endpoint_rank)
        add(job)
        required = [
            j
            for j in required
            if (j["endpoint"], j["band"]) != (job["endpoint"], job["band"])
        ]

    required_measurements = {(j["endpoint"], j["band"]) for j in jobs}
    if not references:
        required_measurements.add(("LOAD-2KA:1", "B20"))
    required_measurements = sorted(required_measurements)
    while remaining:
        useful = [j for j in candidates if remaining & members[id(j)]]
        add(
            min(
                useful,
                key=lambda j: (
                    not bypass[id(j)],
                    j["kind"] == "antenna",
                    -len(remaining & members[id(j)]),
                    j["kind"] == "screen",
                    model.transition(previous, states[id(j)]),
                    len(j["path"]),
                    j["band"],
                    j["path"],
                ),
            )
        )
    unroutable = sorted(
        uid
        for uid, device in devices.items()
        if not excluded_selector(uid)
        and uid not in goals | VIRTUAL
        and device["type"] not in {"RTX", "VNA"}
        and set(device.get("bands", ())).intersection(("*", *HF))
    )
    jobs = optimize_schedule(
        jobs, candidates, devices, set(required_measurements), established
    )
    if references and jobs[0]["kind"] == "load-route":
        jobs[0] = dict(jobs[0], kind="reference")
    return dict(
        manifest,
        jobs=jobs,
        required_measurements=[list(pair) for pair in required_measurements],
        route_catalog=manifest.get("route_catalog", manifest["jobs"]),
        coverage_targets=sorted(goals),
        no_vna_route=unroutable,
        switching_estimate=switching_estimate(jobs, devices),
        **connection_coverage(manifest, jobs),
    )
