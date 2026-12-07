"""Station LAN browser interface for VNA measurements."""

import argparse
from collections import defaultdict
from contextlib import ExitStack
from datetime import date
import fcntl
import hashlib
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import threading
from types import SimpleNamespace
from typing import NamedTuple
from urllib.parse import parse_qs, unquote, urlsplit

from daily import DEFAULT_SETTLE_MS, STATION_LOCK, execute, save, stop_on_termination
from daily_diagnosis import reconcile_cases
from daily_plan import (
    HF,
    SOURCE,
    VIRTUAL,
    candidate_routes,
    physical_devices,
    terminated_input,
    excluded_selector,
    transitions,
    uses_bypass,
)
from daily_report import (
    assessment_jobs,
    complete,
    finding_description,
    key,
    point_findings,
    points,
    records,
    station_history,
)
from route_comparison import Sessions, alternatives
from station_overview import offline_device, route_id, summarize
from measure_v11 import (
    A1_80_COVERAGE,
    A1_80_WINDOWS,
    BANDS,
    CHECKPOINT_BAND,
    CHECKPOINT_HZ,
    CHECKPOINT_KINDS,
    measurement_frequency_supported,
    utc_now,
)

ROOT = Path(__file__).resolve().parent
MAX_POINTS = 1001
HISTORY_DEPTH = 8
RUN_ID = re.compile(r"[0-9a-f]{32}")
ROLES = {
    "reference": "Load reference",
    "load-route": "Load route",
    "antenna": "Antenna",
    "checkpoint": "Terminated input",
    "screen": "Unqualified input",
}


def read_json(path):
    return json.loads(path.read_text())


def frequencies(job, request):
    start, stop, count = (request.get(k) for k in ("start", "stop", "points"))
    if any(type(n) is not int for n in (start, stop, count)):
        raise ValueError("Use whole Hz and a whole number of points.")
    if job["kind"] in CHECKPOINT_KINDS:
        if job["band"] != CHECKPOINT_BAND or (start, stop, count) != (
            CHECKPOINT_HZ,
            CHECKPOINT_HZ,
            1,
        ):
            raise ValueError(
                f"Terminated 2x1 inputs require one spot at {CHECKPOINT_HZ // 1000} kHz."
            )
        return [CHECKPOINT_HZ]
    lo, hi = BANDS[job["band"]]
    if not lo <= start <= stop <= hi:
        raise ValueError(
            f"Choose frequencies from {lo/1000:g} to {hi/1000:g} kHz for this route."
        )
    if not 1 <= count <= min(MAX_POINTS, stop - start + 1) or (start == stop) != (
        count == 1
    ):
        raise ValueError(
            f"Choose one frequency or an increasing sweep of 2–{MAX_POINTS} distinct points."
        )
    grid = (
        [start]
        if count == 1
        else [start + i * (stop - start) // (count - 1) for i in range(count)]
    )
    valid = [f for f in grid if measurement_frequency_supported(job["endpoint"], f)]
    if not valid:
        raise ValueError(f"A1-80 supports {A1_80_COVERAGE}.")
    return valid


def take_lock(file):
    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)


def compact_reading(row):
    return {k: row[k] for k in ("f", "SWR", "R", "X", "ts", "weekly") if k in row}


def comparable_points(samples, latest):
    lo, hi = latest[0]["f"], latest[-1]["f"]
    return [
        dict(f=p["f"], SWR=p["SWR"], ts=p["ts"]) for p in samples if lo <= p["f"] <= hi
    ]


class Acquisition(NamedTuple):
    stamp: str
    samples: list
    error: str | None
    missing: tuple
    complete: bool


@lru_cache(maxsize=256)
def archive_series(folder, start, stamp):
    """Keep a route sweep and subsequent isolation spot checks as distinct readings."""
    series = defaultdict(list)

    def add(route, rows, expected=()):
        samples = [compact_reading(p) for _, p in sorted(points(rows).items())]
        for sample in samples:
            sample.setdefault("ts", start)
        error = next((r["error"] for r in reversed(rows) if r.get("error")), None)
        grid = {r["f"] for r in samples}
        missing = tuple(sorted(set(expected) - grid))
        if samples or error or missing:
            ts = max((r.get("ts", start) for r in rows), default=start)
            ok = not error and (
                not expected or complete(rows, {"frequencies": expected})
            )
            series[route].append(Acquisition(ts, samples, error, missing, ok))

    requested = {}
    if (folder / "plan.json").is_file():
        for job in assessment_jobs(read_json(folder / "plan.json")):
            requested[key(job)] = job["frequencies"]
    for route, rows in records(folder).items():
        add(route, rows, requested.get(route, ()))
    if (folder / "run.json").is_file():
        for case in read_json(folder / "run.json").get("isolation", []):
            for control in case["controls"]:
                row = control.get("reading")
                if (
                    row
                    and points([row])
                    and measurement_frequency_supported(control["endpoint"], row["f"])
                ):
                    add(
                        (
                            control["endpoint"],
                            case["band"],
                            " -> ".join(control["path"]),
                        ),
                        [row],
                    )
    for entries in series.values():
        entries.sort(key=lambda entry: entry[0], reverse=True)
    return series


def archived(folder, start):
    files = (folder / "measure.jsonl", folder / "run.json", folder / "plan.json")
    stamp = []
    for file in files:
        try:
            stat = file.stat()
            stamp.append((stat.st_ino, stat.st_size, stat.st_mtime_ns))
        except FileNotFoundError:
            stamp.append(None)
    return archive_series(folder, start, tuple(stamp))


def is_locked(path):
    with path.open("a") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def worker_state(folder):
    outcome = folder / "outcome.json"
    if not outcome.exists() and is_locked(folder / "worker.lock"):
        return "running", None
    if outcome.exists():
        error = read_json(outcome)["error"]
        return ("failed" if error else "complete"), error
    return "failed", "Measurement worker stopped before recording completion."


class Measurements:
    def __init__(self, plan, data, broker, port):
        self.plan = plan
        self.manual = data / "manual"
        self.history = data / "daily"
        self.checks = data / "full-checks"
        self.comparisons = Sessions()
        self.summary_cache = None
        self.broker, self.port = broker, port
        self.routes = {route_id(j): j for j in candidate_routes(plan)}
        topology = [
            plan["devices"],
            plan.get("route_catalog", plan["jobs"]),
            plan.get("no_vna_route", []),
        ]
        self.catalog_version = hashlib.sha256(
            json.dumps(topology, sort_keys=True).encode()
        ).hexdigest()
        self.targets = set().union(*(physical_devices(j) for j in self.routes.values()))
        self.guard = threading.Lock()
        self.manual.mkdir(parents=True, exist_ok=True)

    def station_runs(self):
        for f in self.history.glob("*/run.json"):
            meta = read_json(f)
            if (
                meta["state"] == "finished"
                or ("covered" in meta and meta["state"] != "running")
            ) and meta.get("source_route_verified") is not False:
                yield meta["start"], "Station run", f.parent

    def measurement_runs(self, rid=None):
        runs = list(self.station_runs())
        for f in (self.history.parent / "commissioning").glob("*/run.json"):
            meta = read_json(f)
            if (
                meta.get("state") == "finished"
                and meta.get("source_route_verified") is True
            ):
                runs.append((meta["start"], "Commissioning", f.parent))
        for f in self.manual.glob("*/request.json"):
            if (f.parent / "outcome.json").is_file():
                request = read_json(f)
                if rid is None or request["route"] == rid:
                    runs.append((request["created"], "Manual", f.parent / "run"))
        return sorted(runs, reverse=True)

    def full_runs(self):
        for path in self.history.glob("*/run.json"):
            meta = read_json(path)
            if meta.get("endpoints") or meta.get("source_route_verified") is False:
                continue
            scope = meta.get("scope")
            if scope is None:  # Older CLI archives predate the scope field.
                plan = read_json(path.parent / "plan.json")
                scope = plan.get("purpose") or "full"
                if meta.get("selected", len(plan["jobs"])) < sum(
                    not j.get("fallback_for") for j in plan["jobs"]
                ):
                    continue
            if scope == "full":
                yield meta["start"], path.parent, meta

    def measurement_revision(self):
        # A manual worker publishes its outcome after closing its measurement archive.
        versions = []
        for receipt in self.manual.glob("*/outcome.json"):
            versions.append((receipt.parent.name, receipt.stat().st_mtime_ns))
        return hashlib.sha256(json.dumps(sorted(versions)).encode()).hexdigest()

    def overview(self):
        runs = sorted(
            self.full_runs(), key=lambda item: (item[0], item[1].name), reverse=True
        )
        receipts = self.checks.glob("*/request.json")
        latest = max(receipts, key=lambda p: p.stat().st_mtime_ns, default=None)
        request = read_json(latest) if latest else {}
        state, error = worker_state(latest.parent) if latest else (None, None)
        progress = None
        if state == "running":
            progress = dict(
                id=request["id"],
                start=request["created"],
                measured=0,
                failed=0,
                total=request["total"],
                unit=request.get("unit", "routes"),
            )
        last = None
        for start, folder, meta in runs:
            own = folder.name == request.get("archive")
            if meta["state"] == "running" or (own and state == "running"):
                pid = meta.get("runner_pid")
                live = (
                    state == "running"
                    if own
                    else (pid is None or Path(f"/proc/{pid}").exists())
                    and is_locked(STATION_LOCK)
                )
                if live:
                    if progress is None or own:
                        progress = dict(
                            id=request.get("id") if own else folder.name,
                            start=start,
                            measured=meta.get("completed", 0),
                            failed=meta.get("failed", 0),
                            total=meta["selected"],
                        )
                        if "covered" in meta:
                            progress.update(
                                unit="devices",
                                measured=len(meta["covered"]),
                                failed=0,
                                total=len(meta["covered"]) + len(meta["unchecked"]),
                            )
                        if "required_count" in meta:
                            progress.update(
                                unit="measurements",
                                total=meta["required_count"],
                                measured=meta["required_count"]
                                - len(meta["pending_measurements"]),
                                failed=0,
                            )
                    continue
                meta = dict(meta, state="interrupted")
            if last is None:
                stamp = (
                    folder,
                    (folder / "run.json").stat().st_mtime_ns,
                    (
                        (folder / "measure.jsonl").stat().st_mtime_ns
                        if (folder / "measure.jsonl").exists()
                        else None
                    ),
                    meta["state"],
                )
                cached = self.summary_cache
                if cached is None or stamp != cached[0]:
                    try:
                        previous = next(
                            (
                                m
                                for t, _, m in runs
                                if t < start and m["state"] == "finished"
                            ),
                            None,
                        )
                        result = summarize(folder, meta, self.routes, previous)
                    except (ValueError, KeyError, OSError) as exc:
                        # The worker lock and current progress are independent of historical evidence.
                        error = f"Cannot summarize archived run {folder.name}: {exc}"
                        break
                    result["id"] = folder.name
                    cached = stamp, result
                    self.summary_cache = cached
                last = cached[1]
                break
        if (
            error
            and last
            and last["id"] != request.get("archive")
            and request["created"] < last["start"]
        ):
            error = None
        with self.guard:
            busy = is_locked(STATION_LOCK)
        return dict(
            last=last,
            active=progress,
            busy=busy,
            error=error,
            total=len(self.targets),
            catalog_version=self.catalog_version,
            measurement_revision=self.measurement_revision(),
        )

    def catalog(self):
        measurement_revision = self.measurement_revision()
        devices = self.plan["devices"]
        direct, through, routes = defaultdict(list), defaultdict(list), {}
        for rid, j in self.routes.items():
            name, port = j["endpoint"].split(":")
            if name in VIRTUAL or j["path"][0] != SOURCE:
                continue
            limits = (
                (CHECKPOINT_HZ, CHECKPOINT_HZ)
                if j["kind"] in CHECKPOINT_KINDS
                else BANDS[j["band"]]
            )
            routes[rid] = dict(
                endpoint=j["endpoint"],
                band=j["band"],
                role=ROLES[j["kind"]],
                path=j["path"],
                bypass=uses_bypass(j["path"]),
                default=j["frequencies"][0],
                limits=limits,
                windows=A1_80_WINDOWS if name == "A1-80" else [limits],
            )
            direct[name].append(dict(id=rid, port=port))
            for uid, pair in transitions(j["path"]):
                if uid not in VIRTUAL and uid != name:
                    through[uid].append(dict(id=rid, port=pair))
        last = max(
            (
                item
                for item in self.full_runs()
                if item[2]["state"] == "finished"
                or ("covered" in item[2] and item[2]["state"] != "running")
            ),
            key=lambda item: item[0],
            default=None,
        )
        station_rows = records(last[1], include_controls=True) if last else {}

        coverage = last[2] if last and "covered" in last[2] else None
        findings = (last[2].get("rf_review", {}) if last else {}).get("findings")
        flagged = (
            {tuple(route) for route in coverage.get("flagged_routes", [])}
            if coverage and findings is None
            else set()
        )
        if last and (findings is None or (coverage or {}).get("isolation")):
            plan_file = last[1] / "plan.json"
            archive_plan = (
                read_json(plan_file)
                if plan_file.exists()
                else {"jobs": list(self.routes.values())}
            )
            primary_rows = records(last[1])
            limit = last[2].get("reference_limit", 1.5)
            cases = [
                case
                for case in (coverage or {}).get("isolation", ())
                if all(
                    field in case for field in ("frequency", "band", "path", "suspects")
                )
            ]
            reconcile_cases(cases, archive_plan, primary_rows, limit)
            if findings is None:
                findings = []
                for job in assessment_jobs(archive_plan):
                    route_key = key(job)
                    for row in points(primary_rows.get(route_key, [])).values():
                        decisions = point_findings(job, row, limit)
                        if decisions:
                            flagged.discard(route_key)
                            findings.extend(decisions)

        latest = {}
        for start, _, folder in self.measurement_runs():
            for route, entries in archived(folder, start).items():
                stamp = max(
                    (p["ts"] for entry in entries for p in entry.samples),
                    default=None,
                )
                if stamp and stamp > latest.get(route, ""):
                    latest[route] = stamp

        for rid, route in routes.items():
            route["last_measured"] = latest.get(key(self.routes[rid]))

        reports = list(last[2].get("errors", [])) if last else []
        faults = {}
        for route_key, rows in station_rows.items():
            for row in rows:
                reason = (row.get("error") or "").partition(": {")[0]
                if reason:
                    reports.append(reason)
                if reason.endswith(" did not confirm INTERNAL"):
                    uid = reason.split()[0]
                    if not (
                        row.get("kind") == "screen"
                        and route_key[0].split(":")[0] == uid
                        and not terminated_input(devices, route_key[0])
                    ):
                        fault_key = (
                            route_key[0]
                            if terminated_input(devices, route_key[0])
                            and route_key[0].partition(":")[0] == uid
                            else uid
                        )
                        faults.setdefault(fault_key, "Relay selection unconfirmed")
        endpoint_findings = {}
        for finding in findings or ():
            # Use the archived endpoint even when the exact route has since retired.
            if finding["status"] in {"confirmed", "inconclusive"}:
                uid = (
                    finding["endpoint"]
                    if terminated_input(devices, finding["endpoint"])
                    else finding["endpoint"].partition(":")[0]
                )
                if uid not in endpoint_findings or finding["status"] == "confirmed":
                    endpoint_findings[uid] = finding
        suspect_devices = set()
        for case in (coverage or {}).get("isolation", []):
            reports.extend(case.get("unavailable", {}))
            reports.extend(c["error"] for c in case["controls"] if c.get("error"))
            for control in case["controls"]:
                if control.get("result") == "high or changed":
                    flagged.add(key(dict(control, band=case["band"])))
            ep = case["endpoint"]
            if (
                not case.get("narrowed")
                or not case.get("suspects")
                or not (
                    ep == "LOAD-2KA:1"
                    or devices.get(ep.split(":")[0], {}).get("type") == "ANTENNA"
                    or terminated_input(devices, ep)
                )
            ):
                continue
            suspects = case["suspects"]
            named = [
                (
                    c.split()[1]
                    if c.startswith("Termination ")
                    else c.split()[1].split(":")[0]
                )
                for c in suspects
                if c.startswith(("Contact ", "Endpoint ", "Termination "))
            ]
            suspect_devices.update(named)
            # A remaining cable, or another device, prevents unit-level attribution.
            if len(named) == len(suspects) and len(set(named)) == 1:
                faults.setdefault(
                    named[0],
                    f"Probable fault isolated on the route to {ep} ({case['band'][1:]} m)",
                )

        offline = {uid for reason in reports if (uid := offline_device(reason))}

        def choices_for(uid):
            choices = list(direct.get(uid) or through.get(uid, []))
            choices.sort(
                key=lambda c: latest.get(key(self.routes[c["id"]]), ""), reverse=True
            )
            return choices

        def summary(uid, choices, passthrough, endpoint=None):
            subject = endpoint or uid
            if uid in offline:
                return "Reported offline", "gray"
            if passthrough:
                if uid in faults:
                    return "Faulty · " + faults[uid], "red"
                if not choices:
                    return "No fault identified · no VNA route", "green"
                if uid not in (coverage or {}).get("covered", []):
                    return "No fault identified · coverage unverified", "green"
                return "No fault identified", "green"
            if not choices:
                return "No VNA route", "orange"
            if subject in faults or uid in faults:
                status = faults[subject] if subject in faults else faults[uid]
                mixed = status == "Relay selection unconfirmed" and uid in (
                    coverage or {}
                ).get("covered", [])
                return status, "orange" if mixed else "red"
            if not last:
                return "Awaiting full check", "orange"
            if subject in endpoint_findings:
                return finding_description(endpoint_findings[subject]), "orange"
            if coverage:
                if any(
                    (ep == endpoint if endpoint else ep.split(":")[0] == uid)
                    for ep, band in coverage.get("pending_measurements", [])
                ):
                    return "Endpoint measurements incomplete", "orange"
                if uid in coverage["unchecked"]:
                    return "Unchecked", "orange"
                if uid not in coverage["covered"]:
                    return "Outside last check", "orange"
                if subject in suspect_devices or uid in suspect_devices:
                    return "In suspect section", "orange"
            if any(key(self.routes[c["id"]]) in flagged for c in choices):
                return "On a flagged route", "orange"
            if coverage:
                if not any(
                    points(station_rows.get(key(self.routes[c["id"]]), []))
                    for c in choices
                ):
                    return "No endpoint reading in last check", "orange"
                return "Measured", "green"
            route_rows = [
                station_rows.get(key(self.routes[c["id"]]), []) for c in choices
            ]
            covered = sum(
                complete(rows, self.routes[c["id"]])
                for c, rows in zip(choices, route_rows)
            )
            if covered != len(choices):
                return f"{covered}/{len(choices)} routes measured", "orange"
            if all(
                row.get("weekly", {}).get("status")
                in {"within range", "cleared on repeat"}
                for rows in route_rows
                for row in rows
            ):
                return "Within 20%", "green"
            return "Measured", "green"

        inventory = {}
        for uid in sorted(
            direct.keys() | through.keys() | set(self.plan.get("no_vna_route", []))
        ):
            if excluded_selector(uid):
                continue
            choices = choices_for(uid)
            passthrough = not (
                uid in direct
                or devices[uid]["type"] == "ANTENNA"
                or uid == "LOAD-2KA"
                or (devices[uid]["type"] == "2x1" and not choices)
            )
            status, color = summary(uid, choices, passthrough)
            stamp = routes[choices[0]["id"]]["last_measured"] if choices else None
            bands = devices[uid].get("bands", [])
            if devices[uid]["type"] == "ANTENNA" and "*" in bands:
                bands = list(HF)
            inventory[uid] = dict(
                role="Passthrough" if passthrough else "Measurement endpoint",
                type=devices[uid]["type"],
                bands=bands,
                direct=uid in direct,
                routes=choices,
                status=status,
                color=color,
                last_measured=None if passthrough else stamp,
                last_route_reading=stamp,
            )
            if devices[uid]["type"] == "2x1" and uid in direct:
                inputs = []
                for port in sorted({choice["port"] for choice in choices}):
                    endpoint = f"{uid}:{port}"
                    port_routes = [
                        choice for choice in choices if choice["port"] == port
                    ]
                    status, color = summary(uid, port_routes, False, endpoint)
                    stamp = routes[port_routes[0]["id"]]["last_measured"]
                    inventory[endpoint] = dict(
                        inventory[uid],
                        parent=uid,
                        routes=port_routes,
                        status=status,
                        color=color,
                        last_measured=stamp,
                        last_route_reading=stamp,
                    )
                    inputs.append(endpoint)
                inventory[uid]["inputs"] = inputs
        return dict(
            routes=routes,
            devices=inventory,
            max_points=MAX_POINTS,
            last_station_run=last[0] if last else None,
            catalog_version=self.catalog_version,
            measurement_revision=measurement_revision,
        )

    def prior(self, rid, before=None):
        job = self.routes[rid]
        cutoff = None
        wanted = set()
        if before:
            request = read_json(self.manual / before / "request.json")
            if request["route"] != rid:
                raise ValueError("The measurement belongs to another route.")
            cutoff = request["created"]
            wanted.update(frequencies(job, request))
        matching = {}
        result = dict(kind=None, ts=None, readings=[], previous=[], error=None)
        for ts, kind, folder in self.measurement_runs(rid):
            if cutoff and ts >= cutoff:
                continue
            for entry in archived(folder, ts).get(key(job), []):
                samples, error = entry.samples, entry.error
                if before:
                    for row in samples:
                        if row["f"] in wanted:
                            matching.setdefault(row["f"], compact_reading(row))
                    if matching.keys() == wanted:
                        return dict(result, readings=list(matching.values()))
                elif not result["readings"]:
                    result["error"] = result["error"] or error
                    if samples:
                        result.update(
                            kind=kind,
                            ts=max(p.get("ts", entry.stamp) for p in samples),
                            readings=[compact_reading(p) for p in samples],
                        )
                else:
                    overlap = comparable_points(samples, result["readings"])
                    if overlap:
                        result["previous"].append(overlap)
                        if len(result["previous"]) == HISTORY_DEPTH:
                            return result
        if before:
            result["readings"] = list(matching.values())
        return result

    def antenna_history(self, uid):
        routes = {
            key(job): rid
            for rid, job in self.routes.items()
            if job["kind"] == "antenna" and job["endpoint"].partition(":")[0] == uid
        }
        by_band = defaultdict(list)
        latest = None
        for start, kind, folder in self.measurement_runs():
            archive = archived(folder, start)
            for route, rid in routes.items():
                for entry in archive.get(route, ()):
                    if entry.samples:
                        last = max(reversed(entry.samples), key=lambda p: p["ts"])
                        if latest is None or last["ts"] > latest["ts"]:
                            latest = last
                    by_band[route[1]].append((entry, rid, kind))

        bands = {}
        for band, series in by_band.items():
            series.sort(key=lambda item: (item[0].stamp, item[1]), reverse=True)
            # Prefer a complete sweep, then a completed spot. Keep later partial evidence visible.
            finished = [
                i
                for i, (entry, _, _) in enumerate(series)
                if entry.complete and entry.samples
            ]
            index = next(
                (i for i in finished if len(series[i][0].samples) > 1),
                finished[0] if finished else 0,
            )
            chosen, rid, kind = series[index]
            samples = chosen.samples
            previous = []
            for earlier, other_route, _ in series[index + 1 :]:
                if earlier.complete and other_route == rid and samples:
                    overlap = comparable_points(earlier.samples, samples)
                    if overlap:
                        previous.append(overlap)
                        if len(previous) == HISTORY_DEPTH:
                            break
            bands[band] = dict(
                route=rid,
                kind=kind,
                ts=chosen.stamp,
                readings=samples,
                previous=previous,
            )
            partial = next(
                ((e, r) for e, r, _ in series[: index + 1] if not e.complete), None
            )
            if partial:
                e, r = partial
                bands[band]["partial"] = dict(
                    route=r, ts=e.stamp, missing=e.missing, error=e.error
                )
            bands[band]["complete"] = chosen.complete
        return dict(latest=latest, bands=bands)

    def trend(self, rid, frequency):
        weeks = {}
        for day, samples in sorted(
            station_history(self.history).get(key(self.routes[rid]), {}).items()
        ):
            if frequency in samples:
                weeks[date.fromisoformat(day).isocalendar()[:2]] = compact_reading(
                    samples[frequency]
                )
        return list(weeks.values())[-9:]

    def start(self, body):
        if not isinstance(body, dict) or set(body) != {
            "id",
            "route",
            "start",
            "stop",
            "points",
        }:
            raise ValueError("Choose a saved route and test frequencies.")
        rid = body["route"]
        if not isinstance(rid, str) or rid not in self.routes:
            existing = self.existing_request(self.manual, body)
            if existing is not None:
                return existing
            raise ValueError("Choose a route in the station plan.")
        job = self.routes[rid]
        fs = frequencies(job, body)
        selected = {k: v for k, v in job.items() if k != "alternatives"}
        manifest = dict(
            diagram=self.plan.get("diagram"),
            purpose="manual",
            jobs=[dict(selected, frequencies=fs)],
        )
        return self.launch(
            self.manual, body, manifest, dict(total=len(fs), endpoint=job["endpoint"])
        )

    def comparison_plan(self, rid, device, frequency=None):
        if (
            not isinstance(rid, str)
            or rid not in self.routes
            or not isinstance(device, str)
        ):
            raise ValueError("Choose a current measurement route.")
        job = self.routes[rid]
        if device != job["endpoint"] and device not in physical_devices(job):
            raise ValueError("The route does not cross this device.")
        recent = max(
            (item for item in self.full_runs() if item[2]["state"] == "finished"),
            key=lambda item: item[0],
            default=None,
        )
        meta = recent[2] if recent else {}
        cases = [c for c in meta.get("isolation", ()) if key(c) == key(job)]
        frequency = (
            (cases[0]["frequency"] if cases else job["frequencies"][0])
            if frequency is None
            else frequency
        )
        frequencies(job, dict(start=frequency, stop=frequency, points=1))
        case = next(
            (c for c in cases if c["frequency"] == frequency and c.get("narrowed")), {}
        )
        rows = alternatives(
            self.routes, rid, device, self.plan["devices"], case.get("suspects", [])
        )
        for number, row in enumerate(rows, 1):
            row["number"] = number
        return dict(
            endpoint=job["endpoint"],
            frequency=frequency,
            rows=rows,
            limit=meta.get("reference_limit", 1.5),
        )

    def start_comparison(self, body):
        if (
            not isinstance(body, dict)
            or set(body) != {"id", "route", "device", "frequency", "selected"}
            or not isinstance(body["id"], str)
            or not RUN_ID.fullmatch(body["id"])
        ):
            raise ValueError("Invalid comparison request.")
        token = body["id"]
        if self.comparisons.existing(token, body):
            return token
        if type(body["frequency"]) is not int:
            raise ValueError("Choose a frequency in whole Hz.")
        plan = self.comparison_plan(body["route"], body["device"], body["frequency"])
        selected = body["selected"]
        if (
            not isinstance(selected, list)
            or not 1 <= len(selected) <= 5
            or not all(isinstance(s, str) for s in selected)
        ):
            raise ValueError("Select one to five routes.")
        rows = [r for r in plan["rows"] if r["id"] in selected]
        if len(rows) != len(selected):
            raise ValueError(
                "The available routes changed. Preview the comparison again."
            )
        plan.update(
            rows=rows,
            jobs=[
                dict(self.routes[r["id"]], frequencies=[plan["frequency"]])
                for r in rows
            ],
            diagram=self.plan.get("diagram"),
        )
        return self.comparisons.start(token, body, plan, self.broker, self.port)

    def start_full(self, body):
        if not isinstance(body, dict) or set(body) != {"id"}:
            raise ValueError("Measure all takes a request ID.")
        return self.launch(
            self.checks,
            body,
            {"diagram": self.plan.get("diagram")},
            dict(total=0, unit="planning", scope="full"),
        )

    def existing_request(self, directory, body):
        token = body["id"]
        if not isinstance(token, str) or not RUN_ID.fullmatch(token):
            raise ValueError("Invalid request ID.")
        path = directory / token / "request.json"
        if path.exists():
            existing = read_json(path)
            if any(existing[k] != v for k, v in body.items()):
                raise ValueError("This request ID belongs to another test.")
            return token
        return None

    def launch(self, directory, body, manifest, metadata):
        with self.guard, ExitStack() as stack:
            existing = self.existing_request(directory, body)
            if existing is not None:
                return existing
            token = body["id"]
            folder = directory / token
            lock = stack.enter_context(STATION_LOCK.open("a"))
            take_lock(lock)
            folder.mkdir(parents=True, exist_ok=True)
            marker = stack.enter_context((folder / "worker.lock").open("a"))
            take_lock(marker)
            created = utc_now()
            if directory == self.checks:
                metadata["archive"] = (
                    created.translate(str.maketrans("", "", "-:"))
                    .replace("T", "-")
                    .rstrip("Z")
                    + "-"
                    + token
                )
            save(folder / "request.json", dict(body, created=created, **metadata))
            try:
                save(folder / "manual-plan.json", manifest)
                log = stack.enter_context((folder / "worker.log").open("w"))
                # The child retains both advisory locks through relay restoration, including if HTTP restarts.
                child = subprocess.Popen(
                    [
                        sys.executable,
                        __file__,
                        "worker",
                        str(folder),
                        "--broker",
                        self.broker,
                        "--mqtt-port",
                        str(self.port),
                        "--lock-fds",
                        str(lock.fileno()),
                        str(marker.fileno()),
                    ],
                    pass_fds=(lock.fileno(), marker.fileno()),
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
                threading.Thread(target=child.wait, daemon=True).start()
            except Exception:
                save(
                    folder / "outcome.json",
                    {"error": "Could not start the measurement worker."},
                )
                raise
        return token

    def status(self, token):
        folder = self.manual / token
        request = read_json(folder / "request.json")
        run = folder / "run"
        state, error = worker_state(folder)
        rows = []
        if (run / "measure.jsonl").is_file():
            with (run / "measure.jsonl").open() as source:
                for line in source:
                    if line.endswith("\n"):
                        row = json.loads(line)
                        if "SWR" in row:
                            rows.append(compact_reading(row))
        return dict(
            id=token,
            route=request["route"],
            endpoint=request["endpoint"],
            state=state,
            total=request["total"],
            readings=rows,
            error=error,
        )


def worker(folder, broker, port, lock_fds=None):
    outcome = folder / "outcome.json"
    if outcome.exists():
        return
    with ExitStack() as stack:
        paths = (STATION_LOCK, folder / "worker.lock")
        for i, path in enumerate(paths):
            if lock_fds is None:
                file = stack.enter_context(path.open("a"))
            else:
                fd = lock_fds[i]
                if not os.path.samestat(os.fstat(fd), path.stat()):
                    raise ValueError(f"Worker lock descriptor does not match {path}")
                file = stack.enter_context(os.fdopen(os.dup(fd), "rb"))
            # Re-taking a flock on the inherited open file description is idempotent.
            take_lock(file)
            if i == 0:
                station_lock = file
        if not outcome.exists():
            _run_worker(folder, broker, port, station_lock)


def _run_worker(folder, broker, port, station_lock):
    signal.signal(signal.SIGTERM, stop_on_termination)
    args = SimpleNamespace(
        broker=broker,
        port=port,
        settle_ms=DEFAULT_SETTLE_MS,
        order="staged",
        baseline=None,
        allow_fallback=False,
        endpoint=None,
        swr_delta=0.3,
        reference_limit=1.5,
        reflection_floor=0.05,
    )
    error = None
    try:
        request = read_json(folder / "request.json")
        history = folder.parent.parent / "daily"
        full = request.get("scope") == "full"
        parent = history if full else folder
        name = request["archive"] if full else "run"
        archive = parent / name / "run.json"
        if archive.is_file():
            saved = read_json(archive)
            if not saved.get("end"):
                raise RuntimeError(
                    "The previous worker stopped before finalizing this measurement."
                )
            failed = saved.get("completeness") != "complete"
        else:
            failed = execute(
                args,
                read_json(folder / "manual-plan.json"),
                parent,
                run_name=name,
                history_dir=history,
                catalog_path=history.parent / "daily-plan.json",
                station_lock=station_lock,
            )
        if failed and not full:
            error = (
                " · ".join(read_json(parent / name / "run.json")["errors"])
                or "Measurement incomplete."
            )
    except (Exception, KeyboardInterrupt) as exc:
        error = str(exc) or "Measurement interrupted."
        raise
    finally:
        save(folder / "outcome.json", {"error": error})


class StationCatalog:
    """Give each HTTP request a consistent view of the last successfully discovered topology."""

    def __init__(self, data, broker, port):
        self.data, self.broker, self.port = data, broker, port
        self.file = data / "daily-plan.json"
        self.lock = threading.Lock()
        self.stamp = None
        self.app = Measurements({"devices": {}, "jobs": []}, data, broker, port)

    def current(self):
        with self.lock:
            try:
                stat = self.file.stat()
            except FileNotFoundError:
                return self.app
            stamp = (stat.st_ino, stat.st_mtime_ns)
            if stamp != self.stamp:
                app = Measurements(
                    read_json(self.file), self.data, self.broker, self.port
                )
                app.comparisons = self.app.comparisons
                app.guard = self.app.guard
                self.app, self.stamp = app, stamp
            return self.app


class Handler(BaseHTTPRequestHandler):
    timeout = 15

    def reply(self, status, value, mime="application/json"):
        body = (
            json.dumps(value, allow_nan=False).encode()
            if mime == "application/json"
            else value
        )
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path).path
        app = self.server.catalog.current()
        if path == "/":
            return self.reply(
                200, (ROOT / "device_review.html").read_bytes(), "text/html"
            )
        if path == "/api/overview":
            return self.reply(200, app.overview())
        if path == "/measurement-chart.js":
            return self.reply(
                200, (ROOT / "measurement-chart.js").read_bytes(), "text/javascript"
            )
        if path == "/api/devices":
            return self.reply(200, app.catalog())
        if path.startswith("/api/antenna-history/"):
            uid = unquote(path.removeprefix("/api/antenna-history/"))
            if app.plan["devices"].get(uid, {}).get("type") == "ANTENNA":
                return self.reply(200, app.antenna_history(uid))
        if path.startswith("/api/trend/"):
            rid = path.removeprefix("/api/trend/")
            if rid in app.routes:
                try:
                    f = int(parse_qs(urlsplit(self.path).query).get("f", [""])[0])
                except ValueError:
                    return self.reply(400, {"error": "Choose a recorded frequency."})
                return self.reply(200, app.trend(rid, f))
        if path.startswith("/api/history/"):
            rid = path.removeprefix("/api/history/")
            if rid in app.routes:
                before = parse_qs(urlsplit(self.path).query).get("before", [None])[0]
                if before and not RUN_ID.fullmatch(before):
                    return self.reply(400, {"error": "Invalid measurement ID."})
                try:
                    return self.reply(200, app.prior(rid, before))
                except (ValueError, FileNotFoundError):
                    return self.reply(
                        400, {"error": "Cannot match the archived measurement."}
                    )
        if path == "/api/comparison-plan":
            values = parse_qs(urlsplit(self.path).query)
            try:
                freq = int(values["frequency"][0]) if "frequency" in values else None
                return self.reply(
                    200,
                    app.comparison_plan(
                        values.get("route", [""])[0],
                        values.get("device", [""])[0],
                        freq,
                    ),
                )
            except ValueError as err:
                return self.reply(400, {"error": str(err)})
        if path.startswith("/api/comparisons/"):
            token = path.removeprefix("/api/comparisons/")
            try:
                return self.reply(200, app.comparisons.status(token))
            except KeyError:
                return self.reply(
                    404,
                    {
                        "error": "This temporary comparison is unavailable or has expired."
                    },
                )
        if path.startswith("/api/tests/"):
            token = path.removeprefix("/api/tests/")
            if RUN_ID.fullmatch(token):
                try:
                    return self.reply(200, app.status(token))
                except FileNotFoundError:
                    pass
        self.reply(404, {"error": "Unknown device, route, or measurement."})

    do_HEAD = do_GET

    def do_POST(self):
        if self.path not in {"/api/tests", "/api/checks", "/api/comparisons"}:
            return self.reply(404, {"error": "Unknown action."})
        host = self.headers.get("Host", "")
        address, port = self.connection.getsockname()[:2]
        allowed = {
            f"{name}:{port}"
            for name in (address, socket.gethostname(), socket.getfqdn(), "localhost")
        }
        if host not in allowed or self.headers.get("Origin") != "http://" + host:
            return self.reply(
                403, {"error": "Start measurements from the station page."}
            )
        if self.headers.get_content_type() != "application/json":
            return self.reply(415, {"error": "Send a JSON measurement request."})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 2048:
                raise ValueError("Invalid measurement request length.")
            app = self.server.catalog.current()
            start = {
                "/api/tests": app.start,
                "/api/checks": app.start_full,
                "/api/comparisons": app.start_comparison,
            }[self.path]
            token = start(json.loads(self.rfile.read(length)))
        except (ValueError, UnicodeError) as exc:
            return self.reply(400, {"error": str(exc)})
        except BlockingIOError:
            return self.reply(
                409,
                {
                    "error": "The VNA is busy with another test. Try again after it finishes."
                },
            )
        self.reply(202, {"id": token})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="action", required=True)
    serve = modes.add_parser("serve")
    serve.add_argument("--bind", default="10.0.10.9")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--data", type=Path, default=ROOT / "data")
    work = modes.add_parser("worker")
    work.add_argument("folder", type=Path)
    work.add_argument("--lock-fds", type=int, nargs=2, help=argparse.SUPPRESS)
    for sub in (serve, work):
        sub.add_argument("--broker", default="10.0.10.9")
        sub.add_argument("--mqtt-port", type=int, default=4883)
    args = parser.parse_args()
    if args.action == "worker":
        worker(args.folder, args.broker, args.mqtt_port, args.lock_fds)
        return
    with ThreadingHTTPServer((args.bind, args.port), Handler) as server:
        server.catalog = StationCatalog(
            args.data.resolve(), args.broker, args.mqtt_port
        )
        server.serve_forever()


if __name__ == "__main__":
    main()
