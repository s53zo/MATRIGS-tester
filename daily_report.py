"""Generate an offline daily view using the station dashboard's existing theme."""

import json
from collections import Counter, defaultdict
from datetime import datetime
from html import escape
from pathlib import Path
from statistics import median

from daily_diagnosis import (
    components,
    discriminator,
    reconcile_cases,
    representative,
    reflection_trigger,
    repeat_verdict,
    signatures,
    valid_sample,
)
from daily_plan import (
    HF,
    VIRTUAL,
    excluded_selector,
    candidate_routes,
    transitions,
    uses_bypass,
)
from measure_v11 import (
    A1_80_COVERAGE,
    A1_80_WINDOWS,
    CHECKPOINT_HZ,
    measurement_frequency_supported,
)

DASHBOARD = Path(__file__).with_name("dashboard.html")


def load(folder, name):
    return json.loads((folder / name).read_text())


def key(job):
    return (job["endpoint"], job["band"], " -> ".join(job["path"]))


def filter_selector_results(plan, meta):
    for record, fields in (
        (
            plan,
            (
                "coverage_targets",
                "no_vna_route",
                "required_measurements",
                "lost_measurements",
            ),
        ),
        (meta, ("covered", "unchecked", "pending_measurements")),
    ):
        for field in fields:
            if field in record:
                record[field] = [
                    item
                    for item in record[field]
                    if not excluded_selector(item if isinstance(item, str) else item[0])
                ]
    for field in (
        "planned_connections",
        "reachable_connections",
        "uncovered",
        "scheduled_band_connections",
        "reachable_band_connections",
        "uncovered_bands",
    ):
        if field in plan:
            plan[field] = [
                contact
                for contact in plan[field]
                if not excluded_selector(contact.split()[-1])
            ]
    if "isolation" in meta:
        meta["isolation"] = [
            c for c in meta["isolation"] if not excluded_selector(c["endpoint"])
        ]


def assessment_jobs(plan):
    """Project archived A1-80 sweeps and repeat requests onto the operating windows."""
    for job in plan["jobs"]:
        endpoint = job["endpoint"]
        if excluded_selector(endpoint):
            continue
        if endpoint == "A1-80:1":
            frequencies = [
                f
                for f in job["frequencies"]
                if measurement_frequency_supported(endpoint, f)
            ]
            if not frequencies:
                continue
            job = dict(job, frequencies=frequencies)
            for field in ("cases", "triggers"):
                if field in job:
                    job[field] = [
                        item for item in job[field] if item["f"] in frequencies
                    ]
        yield job


def records(folder, *, include_controls=False, warnings=None):
    grouped = defaultdict(list)
    file = folder / "measure.jsonl"
    if file.exists():
        lines = file.read_bytes().splitlines(keepends=True)
        for number, line in enumerate(lines, 1):
            try:
                row = json.loads(line)
            except ValueError:
                if number == len(lines) and not line.endswith((b"\r", b"\n")):
                    if warnings is not None:
                        warnings.append(
                            f"{file.name} line {number} is truncated. Earlier complete records are available."
                        )
                    break
                if warnings is not None:
                    warnings.append(
                        f"{file.name} line {number} contains invalid JSON. Other complete records are available."
                    )
                continue
            if not isinstance(row, dict) or not all(
                isinstance(row.get(k), str) for k in ("endpoint", "band", "path")
            ):
                if warnings is not None:
                    warnings.append(
                        f"{file.name} line {number} lacks a valid measurement route."
                    )
                continue
            f = row.get("f")
            if isinstance(f, (int, float)) and not measurement_frequency_supported(
                row["endpoint"], f
            ):
                continue
            grouped[row["endpoint"], row["band"], row["path"]].append(row)
    if include_controls and (folder / "run.json").is_file():
        for case in load(folder, "run.json").get("isolation", []):
            for control in case["controls"]:
                reading = control.get("reading")
                if reading:
                    k = control["endpoint"], case["band"], " -> ".join(control["path"])
                    grouped[k].append(reading)
                    grouped[k].sort(key=lambda row: row["ts"])
    return grouped


def points(rows):
    return {r["f"]: r for r in rows if valid_sample(r)}


def complete(rows, job):
    return len(rows) == len(job["frequencies"]) and set(points(rows)) == set(
        job["frequencies"]
    )


def healthy_points(rows, job, limit):
    return {
        sample["f"]: sample
        for row in rows
        if (sample := representative(dict(row, kind=job["kind"]), limit)) is not None
    }


def accepted_baseline(folder, start, limit):
    """Load complete, comparable healthy observations from an explicitly accepted run."""
    if folder is None:
        return {}
    meta = load(folder, "run.json")
    manifest = load(folder, "plan.json")
    if (
        meta["state"] != "finished"
        or meta.get("completeness", "complete") != "complete"
        or meta.get("scope", "full") != "full"
        or manifest.get("purpose") not in {None, "full"}
        or meta.get("source_route_verified") is False
        or meta.get("errors")
        or meta["start"] >= start
    ):
        raise ValueError(
            "Select an earlier complete, finished full run as the accepted baseline"
        )
    damage = []
    raw = records(folder, warnings=damage)
    if damage:
        raise ValueError("Accepted baseline archive is damaged: " + " ".join(damage))
    result = {}
    for job in assessment_jobs(manifest):
        route = key(job)
        if complete(raw[route], job):
            samples = healthy_points(
                raw[route], job, meta.get("reference_limit", limit)
            )
            if set(samples) == set(job["frequencies"]):
                result[route] = samples
    return result


def origin_run(folder, plan):
    original = Path(plan.get("original_run", ""))
    run_id = Path(plan.get("original_run_id") or original.name).name
    if not run_id:
        return None
    candidates = [folder.parent / run_id]
    candidates.extend(
        folder.parent.parent / family / run_id
        for family in ("daily", "commissioning", "diagnostics")
    )
    if original.is_absolute():
        candidates.append(original)
    return next((p for p in candidates if (p / "measure.jsonl").is_file()), None)


def point_findings(job, row, limit):
    """Return archived per-criterion decisions, including unresolved repeats."""
    findings = []

    def add(criterion, status, repeat, **details):
        findings.append(
            dict(
                endpoint=job["endpoint"],
                band=job["band"],
                path=job["path"],
                frequency=row["f"],
                criterion=criterion,
                status=status,
                original=row["SWR"],
                repeat=repeat,
                **details,
            )
        )

    for check in row.get("rf_checks", ()):
        trigger = check.get("trigger", check)
        criterion = (
            trigger.get("reference")
            if trigger["metric"] == "swr_change"
            else trigger["metric"]
        )
        add(
            criterion or trigger["metric"],
            check["status"],
            check.get("repeat"),
            trigger={k: v for k, v in trigger.items() if k not in {"repeat", "status"}},
        )
    weekly = row.get("weekly", {})
    status = {
        "review": "confirmed",
        "cleared on repeat": "cleared",
        "inconclusive": "inconclusive",
        "repeat incomplete": "inconclusive",
    }.get(weekly.get("status"))
    if status:
        add("weekly", status, weekly.get("repeat"), median=weekly.get("median"))
    if (
        job["kind"] in {"reference", "load-route", "checkpoint", "screen"}
        and row["SWR"] > limit
    ):
        check = row.get("load_check", {})
        repeat = check.get("repeat")
        confirmed = check.get("confirmed")
        if not valid_sample(repeat) or repeat["f"] != row["f"] or confirmed is None:
            confirmed = None
        else:
            confirmed = repeat["SWR"] > limit
        status = {True: "confirmed", False: "cleared", None: "inconclusive"}[confirmed]
        add("load_swr", status, check.get("repeat"), threshold=limit)
    return findings


def finding_description(item):
    label = {
        "accepted": "SWR change vs accepted baseline",
        "recent": "SWR change vs recent median",
        "weekly": "weekly SWR change",
        "reflection": "complex reflection change",
        "load_swr": "load or checkpoint SWR",
    }.get(item["criterion"], item["criterion"])
    text = f'{item["status"].capitalize()} {label} at {item["frequency"]/1e6:g} MHz'
    if item.get("original") is not None:
        text += f' · first SWR {item["original"]:.3f}'
    if item.get("repeat") and item["repeat"].get("SWR") is not None:
        text += f', repeat {item["repeat"]["SWR"]:.3f}'
    return text


def station_history(directory, latest=None, *, warnings=None):
    """Use only prior finished daily sweeps, with one observation per test per UTC day."""
    result = defaultdict(dict)
    for file in sorted(directory.glob("*/run.json")):
        try:
            m = load(file.parent, "run.json")
            if (
                m["state"] != "finished"
                or m.get("scope", "full") != "full"
                or m.get("endpoints")
                or m.get("source_route_verified") is False
                or (latest is not None and m["start"][:10] >= latest[:10])
            ):
                continue
            day = datetime.fromisoformat(m["start"][:10]).date().isoformat()
            prior_plan = load(file.parent, "plan.json")
            if prior_plan.get("purpose") not in {None, "full"}:
                continue
            damage = []
            grouped = records(file.parent, warnings=damage)
            if damage:
                if warnings is not None:
                    warnings.extend(
                        f"History {file.parent.name}: {issue}" for issue in damage
                    )
                continue
            observations = {}
            for job in assessment_jobs(prior_plan):
                k = key(job)
                if complete(grouped[k], job):
                    samples = healthy_points(
                        grouped[k], job, m.get("reference_limit", 1.5)
                    )
                    if samples:
                        observations[k] = samples
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as err:
            if warnings is not None:
                warnings.append(f"History {file.parent.name} excluded: {err}")
            continue
        for k, samples in observations.items():
            result[k].setdefault(day, {}).update(samples)
    return result


def comparable(folder, latest, *, warnings=None):
    return station_history(folder.parent, latest, warnings=warnings)


def weekly_medians(directory, latest, *, history=None):
    """Keep the last valid observation in each prior ISO week on the exact route."""
    medians = {}
    current_week = datetime.fromisoformat(latest[:10]).isocalendar()[:2]
    if history is None:
        history = station_history(directory, latest)
    for route, days in history.items():
        by_frequency = defaultdict(dict)
        for day, samples in sorted(days.items()):
            week = datetime.fromisoformat(day).isocalendar()[:2]
            if week < current_week:
                for f, reading in samples.items():
                    by_frequency[f][week] = reading["SWR"]
        medians[route] = {
            f: median(list(weeks.values())[-8:])
            for f, weeks in by_frequency.items()
            if len(weeks) >= 8
        }
    return medians


def chart(series, unit, xunit, *, split_at=None):
    series = [(label, pts, color) for label, pts, color in series if pts]
    if not series:
        return ""
    data = [point for _, values, _ in series for point in values]
    xmin, xmax = min(x for x, y in data), max(x for x, y in data)
    ymin, ymax = min(y for x, y in data), max(y for x, y in data)
    if unit == "SWR":
        ymin = 1
        ymax = max(ymax, 1.1)

    def coord(x, y):
        return (
            55 + (x - xmin) / max(xmax - xmin, 1e-12) * 510,
            102 - (y - ymin) / max(ymax - ymin, 1e-12) * 78,
        )

    def xlabel(x):
        if xunit == "UTC day":
            return datetime.fromordinal(int(x)).date().isoformat()
        return f"{x:g} {xunit}"

    lines = []
    for label, values, color in series:
        coords = [coord(x, y) for x, y in values]
        segments = [[]]
        for i, point in enumerate(coords):
            if i:
                previous_x, x = values[i - 1][0], values[i][0]
                if (split_at is not None and previous_x < split_at <= x) or (
                    xunit == "UTC day" and x - previous_x > 1
                ):
                    segments.append([])
            segments[-1].append(point)
        for segment in segments:
            vertices = " ".join(f"{x:.2f},{y:.2f}" for x, y in segment)
            lines.append(
                f'<polyline points="{vertices}" fill="none" stroke="{color}" stroke-width="2.4"/>'
            )
            if len(coords) <= 8 or len(segment) == 1:
                for x, y in segment:
                    lines.append(f'<circle cx="{x}" cy="{y}" r="3" fill="{color}"/>')
    legend = " · ".join(
        f'<span style="color:{color}">{escape(label)}</span>'
        for label, _, color in series
    )
    return f"""<figure><figcaption>{legend} ({unit})</figcaption><svg viewBox="0 0 600 130" role="img"
     aria-label="{escape(unit)} graph"><path d="M55 24V102H565" stroke="#718195" fill="none"/>
     <text x="3" y="30">{ymax:.2f}</text><text x="3" y="103">{ymin:.2f}</text>
     <text x="55" y="124">{xlabel(xmin)}</text><text x="565" y="124" text-anchor="end">{xlabel(xmax)}</text>
     {''.join(lines)}</svg></figure>"""


def listing(title, items):
    rows = "".join(f"<li>{escape(str(item))}</li>" for item in items)
    return f"<details><summary>{escape(title)} ({len(items)})</summary><ul>{rows}</ul></details>"


def make_report(folder, baseline=None, delta=0.3, limit=None, reflection_floor=0.05):
    m = load(folder, "run.json")
    if limit is None:
        limit = m.get("reference_limit", 1.5)
    if m.get("source_route_verified") is False:
        raise ValueError(
            "This run was excluded because the source route was unverified"
        )
    plan = load(folder, "plan.json")
    filter_selector_results(plan, m)
    archived_count = sum(not excluded_selector(j["endpoint"]) for j in plan["jobs"])
    plan["jobs"] = list(assessment_jobs(plan))
    control_routes = (
        candidate_routes(plan) if plan.get("route_catalog") else plan["jobs"]
    )
    damage = []
    grouped = records(folder, warnings=damage)
    reconcile_cases(m.get("isolation", []), plan, grouped, limit)
    history = comparable(folder, m["start"], warnings=damage)
    originating = None
    if plan.get("purpose") == "diagnostic":
        origin = origin_run(folder, plan)
        if origin:
            originating = records(origin, warnings=damage)
        elif plan.get("original_run_id") or plan.get("original_run"):
            damage.append(
                "Diagnostic origin unavailable. Original-versus-repeat readings could not be compared for "
                + str(plan.get("original_run_id") or plan["original_run"])
            )
    accepted = accepted_baseline(baseline, m["start"], limit)
    totals = Counter()
    seen = set()
    seen_bands = set()
    findings, details, refs = [], [], {}
    rf_findings = []
    queue = defaultdict(list)
    bands = defaultdict(Counter)
    shared = defaultdict(set)
    unassessed = 0
    rf_alert_tests = 0
    followups = {}
    qualified = qualified_ports(plan)

    node_evidence = defaultdict(Counter)
    repeat_counts = Counter()
    isolation_notes = []

    def repeat(job, frequency):
        k = key(job)
        if k not in followups:
            followups[k] = {
                field: value
                for field, value in job.items()
                if field not in ("alternatives", "fallback_for")
            }
            followups[k]["frequencies"] = []
        if frequency not in followups[k]["frequencies"]:
            followups[k]["frequencies"].append(frequency)
        return followups[k]

    for job in plan["jobs"]:
        k = key(job)
        uid, band, path = k
        rows = grouped.get(k, [])
        now = points(rows)
        expected = job["frequencies"]
        ok = complete(rows, job)
        title = f"{uid} · {band[1:]} m"
        if job.get("fallback_for"):
            title += " · availability fallback"
        previous = accepted.get(k, {})
        if set(previous) != set(expected):
            previous = {}
        days = [
            (day, h) for day, h in sorted(history[k].items()) if set(h) == set(expected)
        ][-7:]
        recent = (
            {f: median(h[f]["SWR"] for _, h in days) for f in expected}
            if len(days) >= 3
            else {}
        )
        alerts = []
        suspect_freqs = []
        triggers = defaultdict(list)
        comparison_notes = []
        if uid == "A1-80:1":
            comparison_notes.append(f"A1-80 measurement windows: {A1_80_COVERAGE}.")
        decisions = {
            (r["frequency"], r["criterion"]): r
            for row in now.values()
            for r in point_findings(job, row, limit)
        }
        confirmed_repeat = False

        def comparison(f, trigger):
            criterion = trigger.get("reference", trigger["metric"])
            saved = decisions.get((f, criterion))
            if saved is None or any(
                saved.get("trigger", {}).get(field) != trigger.get(field)
                for field in ("threshold", "center", "healthy")
            ):
                # Older files may have a repeat recorded under another criterion.
                reading = now[f]
                repeated = (
                    (saved or {}).get("repeat")
                    or reading.get("load_check", {}).get("repeat")
                    or reading.get("weekly", {}).get("repeat")
                )
                if repeated and (not valid_sample(repeated) or repeated.get("f") != f):
                    repeated = None
                decisions[f, criterion] = dict(
                    endpoint=uid,
                    band=band,
                    path=job["path"],
                    frequency=f,
                    criterion=criterion,
                    status=repeat_verdict(trigger, repeated),
                    trigger=trigger,
                    original=reading["SWR"],
                    repeat=repeated,
                )
            return decisions[f, criterion]["status"]

        errors = [str(r["error"]) for r in rows if r.get("error")]
        if not ok:
            state = "Incomplete" if rows else "Pending"
        else:
            state = "Measured"
            seen.update(
                f"{u}:{p}"
                for u, p in transitions(job["path"])
                if not excluded_selector(u) and u not in VIRTUAL
            )
            seen_bands.update(
                f"{band} {u}:{p}"
                for u, p in transitions(job["path"])
                if not excluded_selector(u) and u not in VIRTUAL
            )
        for saved in job.get("triggers", []):
            verdict = repeat_verdict(saved, now.get(saved["f"]))
            repeat_counts[verdict] += 1
            confirmed_repeat |= verdict == "confirmed"
            criterion = saved.get("reference", saved["metric"])
            decisions[saved["f"], criterion] = dict(
                endpoint=uid,
                band=band,
                path=job["path"],
                frequency=saved["f"],
                criterion=criterion,
                status=verdict,
                trigger=saved,
                original=saved["original"] if saved["metric"] != "reflection" else None,
                repeat=now.get(saved["f"]),
            )
            text = f'{verdict.capitalize()} {saved["metric"]} trigger at {saved["f"]/1e6:g} MHz · original {saved["original"]:.3f}, threshold {saved["threshold"]:.3f}'
            comparison_notes.append(text)
            if verdict != "cleared":
                alerts.append(text)
        if now:
            if originating is not None:
                original = points(originating.get(k, []))
                for f in now.keys() & original.keys():
                    comparison_notes.append(
                        f'Repeat at {f/1e6:g} MHz: original SWR {original[f]["SWR"]:.2f}, now {now[f]["SWR"]:.2f}.'
                    )
            load_alarms = [
                r
                for r in decisions.values()
                if r["criterion"] == "load_swr"
                and r["status"] != "cleared"
                and r["frequency"] in now
            ]
            if load_alarms:
                worst = max(
                    load_alarms,
                    key=lambda r: (
                        r["status"] == "confirmed",
                        now[r["frequency"]]["SWR"],
                    ),
                )["frequency"]
                suspect_freqs.append(worst)
                triggers[worst].append(
                    dict(metric="load_swr", threshold=limit, original=now[worst]["SWR"])
                )
                alerts.append(
                    f"SWR {now[worst]['SWR']:.2f} exceeds {limit:g} at {worst/1e6:g} MHz"
                )
            for label, comp in (
                ("accepted", {f: p["SWR"] for f, p in previous.items()}),
                ("recent", recent),
            ):
                matches = now.keys() & comp.keys()
                if matches:
                    f = max(matches, key=lambda n: abs(now[n]["SWR"] - comp[n]))
                    diff = now[f]["SWR"] - comp[f]
                    comparison_notes.append(
                        f"Largest change vs {label}: {diff:+.2f} SWR at {f/1e6:g} MHz."
                    )
                    changes = []
                    for frequency in sorted(matches):
                        difference = now[frequency]["SWR"] - comp[frequency]
                        if abs(difference) < delta:
                            continue
                        trigger = dict(
                            metric="swr_change",
                            reference=label,
                            healthy=comp[frequency],
                            threshold=delta,
                            original=now[frequency]["SWR"],
                        )
                        status = comparison(frequency, trigger)
                        if status != "cleared":
                            changes.append(
                                (
                                    status == "confirmed",
                                    abs(difference),
                                    frequency,
                                    trigger,
                                )
                            )
                    if changes:
                        _, _, f, trigger = max(changes, key=lambda change: change[:3])
                        suspect_freqs.append(f)
                        triggers[f].append(trigger)
                        diff = now[f]["SWR"] - comp[f]
                        alerts.append(
                            f"{diff:+.2f} SWR vs {label} at {f/1e6:g} MHz · {decisions[f, label]['status']}"
                        )
            changes = []
            for f, reading in now.items():
                observations = [h[f] for _, h in days if f in h]
                trigger = reflection_trigger(
                    reading, observations, previous.get(f), reflection_floor
                )
                if trigger:
                    status = comparison(f, trigger)
                    if status != "cleared":
                        changes.append(
                            (
                                status == "confirmed",
                                trigger["original"] / trigger["threshold"],
                                f,
                                trigger,
                            )
                        )
            if changes:
                _, _, f, trigger = max(changes, key=lambda change: change[:3])
                triggers[f].append(trigger)
                suspect_freqs.append(f)
                alerts.append(
                    f'Complex reflection changed by {trigger["original"]:.3f} at {f/1e6:g} MHz (limit {trigger["threshold"]:.3f}) · {comparison(f, trigger)}'
                )
            if ok and job["kind"] == "antenna" and not previous and not recent:
                unassessed += 1
        for case in job.get("cases", []):
            f = case["f"]
            outcomes = [
                repeat_verdict(t, now.get(f))
                for t in job.get("triggers", [])
                if t["f"] == f and t["metric"] in ("load_swr", "swr_change")
            ]
            if "confirmed" not in outcomes or job["kind"] == "screen":
                continue
            candidates = components(job)
            constraints = 0
            for control in case["controls"]:
                cr = points(
                    grouped.get(
                        (control["endpoint"], band, " -> ".join(control["path"])), []
                    )
                ).get(f)
                healthy = control.get("healthy")
                if cr is None:
                    continue
                if (
                    control["kind"] == "checkpoint"
                    and list(job["path"][: len(control["path"])]) == control["path"]
                ):
                    isolation_notes.append(
                        f"{title} at {f/1e6:g} MHz · original route repeat {now[f]['SWR']:.3f} SWR. "
                        f"Upstream checkpoint {control['endpoint']} measured {cr['SWR']:.3f} SWR. "
                        "This comparison includes the shared approach and the checkpoint’s own termination."
                    )
                elif control["endpoint"] == uid:
                    isolation_notes.append(
                        f"{title} at {f/1e6:g} MHz · original route repeat {now[f]['SWR']:.3f} SWR. "
                        f"The same endpoint measured {cr['SWR']:.3f} SWR over the comparison route."
                    )
                rule = control.get(
                    "rule",
                    (
                        "load_swr"
                        if control["kind"] in {"reference", "load-route", "checkpoint"}
                        else "swr_change"
                    ),
                )
                if rule == "load_swr":
                    changed = cr["SWR"] > control.get("threshold", limit)
                elif healthy is not None and rule == "swr_change":
                    changed = abs(cr["SWR"] - healthy["SWR"]) >= control.get(
                        "threshold", case.get("swr_delta", delta)
                    )
                else:
                    continue
                section = components(control)
                if changed:
                    candidates &= section
                else:
                    candidates -= section
                constraints += 1
            if constraints:
                region = (
                    ", ".join(sorted(candidates))
                    or "no single component explains these observations"
                )
            else:
                region = "whole measured route; no comparable control with an accepted healthy reading"
            isolation_notes.append(
                f"{title} at {f/1e6:g} MHz · possible region assuming one persistent SWR-visible fault: {region}"
            )
        if ok and job["kind"] == "reference" and not job.get("fallback_for"):
            refs.setdefault(band, {}).update(now)
        if not job.get("fallback_for"):
            totals[state] += 1
            bands[band][state] += 1
        rf_findings.extend(decisions.values())
        for item in decisions.values():
            description = finding_description(item)
            (comparison_notes if item["status"] == "cleared" else alerts).append(
                description
            )
        rf_alert = confirmed_repeat or any(
            r["status"] == "confirmed" for r in decisions.values()
        )
        # Older selected spot/sweep runs scheduled their confirmation as a separate visit.
        if not m.get("scope") and plan.get("purpose") != "diagnostic" and not errors:
            rf_alert |= bool(suspect_freqs)
        rf_alert_tests += rf_alert
        evidence = (
            "incomplete"
            if not ok
            else (
                "flagged"
                if rf_alert
                else "comparable" if previous or recent else "measured"
            )
        )
        for uid_on_path in {
            part.split(":")[0] for part in job["path"] if not excluded_selector(part)
        } - VIRTUAL:
            node_evidence[uid_on_path][evidence if rows else "pending"] += 1
        if job["kind"] == "screen":
            comparison_notes.append(
                "Unqualified input. A high SWR here requires an inactive/through qualification measurement before fault isolation."
            )
        if ok and job["kind"] == "checkpoint":
            comparison_notes.append(
                "Qualified physical input. "
                + (
                    f"Repeatability history covers {len(days)} comparable UTC days."
                    if len(days) >= 3
                    else "This route and band await three comparable measured days for a repeatability estimate."
                )
            )

        if alerts or errors:
            prefix = [p for p in job["path"][:-1] if p in qualified]
            hint = "Repeat at the same frequency and band."
            if prefix and CHECKPOINT_HZ in suspect_freqs:
                hint += f" Compare the shared approach ending at {prefix[-1]}."
            elif job["kind"] != "reference":
                hint += " Check LOAD-2KA on this band."
            for f in (
                sorted(set(suspect_freqs))
                if plan.get("purpose") != "diagnostic"
                else ()
            ):
                if not measurement_frequency_supported(uid, f, kind=job["kind"]):
                    continue
                for device, connection in transitions(job["path"]):
                    if not excluded_selector(device) and device not in VIRTUAL:
                        shared[band, f, device, connection].add(uid)
                repeated = repeat(job, f)
                repeated.setdefault("triggers", []).extend(
                    dict(t, f=f) for t in triggers[f]
                )
                control_jobs = []
                if prefix and f == CHECKPOINT_HZ:
                    pin = prefix[-1]
                    checkpoint = repeat(
                        dict(
                            job,
                            kind="checkpoint",
                            endpoint=pin,
                            path=job["path"][: job["path"].index(pin) + 1],
                        ),
                        f,
                    )
                    control_jobs.append(checkpoint)
                if job["kind"] != "reference":
                    load_job = next(
                        (
                            j
                            for j in control_routes
                            if j["kind"] == "reference" and j["band"] == band
                        ),
                        None,
                    )
                    if load_job and key(load_job) != k:
                        control_jobs.append(repeat(load_job, f))
                if job["kind"] in ("reference", "load-route"):
                    contrasts = []
                    for candidate in control_routes:
                        if (
                            candidate["endpoint"] != uid
                            or candidate["band"] != band
                            or key(candidate) == k
                            or candidate in control_jobs
                        ):
                            continue
                        control_point = points(grouped.get(key(candidate), [])).get(f)
                        if control_point and control_point["SWR"] <= limit:
                            overlap = len(components(candidate) & components(job))
                            contrasts.append(
                                (
                                    not uses_bypass(candidate["path"]),
                                    -overlap,
                                    len(candidate["path"]),
                                    key(candidate),
                                    candidate,
                                    control_point["SWR"],
                                )
                            )
                    if contrasts:
                        *_, candidate, value = min(contrasts, key=lambda x: x[:-2])
                        if all(key(c) != key(candidate) for c in control_jobs):
                            control_jobs.append(repeat(candidate, f))
                        comparison_notes.append(
                            f"Same load and frequency measured {value:.3f} SWR on a different route. The follow-up repeats that route."
                        )
                comparable_paths = {
                    tuple(j["path"])
                    for j in control_routes
                    if j["band"] == band and f in accepted.get(key(j), {})
                }
                eligible = [
                    v
                    for v in control_routes
                    if v["band"] == band
                    and v["kind"] != "screen"
                    and measurement_frequency_supported(
                        v["endpoint"], f, kind=v["kind"]
                    )
                ]
                extra = discriminator(job, eligible, control_jobs, comparable_paths)
                if extra:
                    control_jobs.append(repeat(extra, f))
                # Store controls with the repeat so a diagnostic run can re-evaluate
                # candidate membership even when the daily report is moved.
                repeated.setdefault("cases", []).append(
                    dict(
                        f=f,
                        swr_delta=delta,
                        controls=[
                            dict(
                                endpoint=v["endpoint"],
                                path=v["path"],
                                kind=v["kind"],
                                rule=(
                                    "swr_change"
                                    if v["kind"] == "antenna"
                                    else "load_swr"
                                ),
                                threshold=delta if v["kind"] == "antenna" else limit,
                                healthy=accepted.get(key(v), {}).get(f),
                            )
                            for v in control_jobs
                        ],
                    )
                )
                groups = signatures(eligible, components(job))
                ties = [", ".join(group) for group in groups if len(group) > 1]
                if ties:
                    isolation_notes.append(
                        f"{title} at {f/1e6:g} MHz · inseparable in available routes: "
                        + " / ".join(ties)
                    )
            reason = alerts[0] if alerts else errors[0].split(": {", 1)[0]
            route_label = {
                "load-route": "alternate load route",
                "reference": "reference route",
            }.get(job["kind"])
            label = f"{band[1:]} m" + (f" · {route_label}" if route_label else "")
            queue[uid].append(f"{label} · {reason}")
            findings.append(
                f'<li><b>{escape(title)}</b> · {escape("; ".join(errors+alerts))}. {hint}</li>'
            )
        label = "Review" if alerts else state
        text = f"{len(now)}/{len(expected)} points"
        plots = ""
        if now:
            text += f' · SWR {min(p["SWR"] for p in now.values()):.2f}–{max(p["SWR"] for p in now.values()):.2f}'
            if job["kind"] == "antenna":
                plots = chart(
                    [
                        (
                            "Current",
                            [(f / 1e6, p["SWR"]) for f, p in sorted(now.items())],
                            "#67dfcf",
                        ),
                        (
                            "Accepted",
                            [(f / 1e6, p["SWR"]) for f, p in sorted(previous.items())],
                            "#f4be64",
                        ),
                        (
                            "Recent median",
                            [(f / 1e6, v) for f, v in sorted(recent.items())],
                            "#9aaeff",
                        ),
                    ],
                    "SWR",
                    "MHz",
                    split_at=A1_80_WINDOWS[1][0] / 1e6 if uid == "A1-80:1" else None,
                )
            else:
                p = next(iter(now.values()))
                text += f' · R {p["R"]:.2f} Ω · X {p["X"]:+.2f} Ω'
                if previous:
                    prior = previous.get(next(iter(now)))
                    if prior:
                        comparison_notes.append(
                            f'Change vs accepted: R {p["R"]-prior["R"]:+.2f} Ω, X {p["X"]-prior["X"]:+.2f} Ω.'
                        )
                if days:

                    def impedance_series(field):
                        values = [
                            (
                                datetime.fromisoformat(d).toordinal(),
                                h[next(iter(now))][field],
                            )
                            for d, h in days
                        ]
                        return values + [
                            (
                                datetime.fromisoformat(m["start"][:10]).toordinal(),
                                p[field],
                            )
                        ]

                    plots += chart(
                        [
                            ("Resistance", impedance_series("R"), "#67dfcf"),
                            ("Reactance", impedance_series("X"), "#f4be64"),
                        ],
                        "Ω",
                        "UTC day",
                    )
            if days:
                values = [
                    (
                        datetime.fromisoformat(d).toordinal(),
                        max(p["SWR"] for p in h.values()),
                    )
                    for d, h in days
                ]
                values.append(
                    (
                        datetime.fromisoformat(m["start"][:10]).toordinal(),
                        max(p["SWR"] for p in now.values()),
                    )
                )
                plots += chart([("Peak by day", values, "#9aaeff")], "SWR", "UTC day")
        detail = f'<details class="test" data-observed="{int(bool(rows))}"><summary><strong>{escape(title)}</strong> <span>{label} · {text}</span></summary>'
        entries = "".join(
            f'<tr><td>{f/1e6:.6f}</td><td>{p["SWR"]:.4f}</td><td>{p["R"]:.3f}</td><td>{p["X"]:+.3f}</td><td>{escape(p.get("ts", ""))}</td>'
            + (
                f'<td>{escape(p.get("confirmation_basis", "See command audit; basis not recorded per point"))}</td>'
                if uid == "A1-80:1"
                else ""
            )
            + "</tr>"
            for f, p in sorted(now.items())
        )
        detail += f'<p class="route">{escape(path)}</p>{plots}<p>{escape(" ".join(comparison_notes))}</p>'
        if entries:
            basis = "<th>A1-80 relay confirmation</th>" if uid == "A1-80:1" else ""
            detail += f"<details><summary>Measurement points</summary><table><tr><th>MHz</th><th>SWR</th><th>R (Ω)</th><th>X (Ω)</th><th>UTC</th>{basis}</tr>{entries}</table></details>"
        details.append(
            (
                job["kind"],
                detail + (listing("Errors", errors) if errors else "") + "</details>",
            )
        )
    jobs = sum(not j.get("fallback_for") for j in plan["jobs"])
    complete_n = totals["Measured"]
    for case in m.get("isolation", []):
        for control in case["controls"]:
            if control["result"] in {"within limit", "high or changed"}:
                seen.update(
                    f"{uid}:{pair}"
                    for uid, pair in transitions(control["path"])
                    if not excluded_selector(uid) and uid not in VIRTUAL
                )
                seen_bands.update(
                    f"{case['band']} {u}:{p}"
                    for u, p in transitions(control["path"])
                    if not excluded_selector(u) and u not in VIRTUAL
                )
    remaining = set(plan["planned_connections"]) - seen

    def metric(value, caption):
        return f'<div class="card"><strong>{value}</strong><br>{caption}</div>'

    cards = (
        metric(f"{complete_n} / {jobs}", "Planned tests measured")
        + metric(len(findings), "Tests requiring review")
        + metric(len(seen), "Physical connections exercised")
    )
    levels = sorted(
        (f / 1e6, row["SWR"])
        for measurements in refs.values()
        for f, row in measurements.items()
    )
    series = [("LOAD-2KA", levels, "#67dfcf")]
    if len(levels) > 1:
        series.append(
            ("Review level", [(levels[0][0], limit), (levels[-1][0], limit)], "#f4be64")
        )
    plot = chart(series, "SWR", "MHz")
    summary = "".join(
        (
            f'<tr><th>{b[1:]} m</th><td>{bands[b]["Measured"]} / {sum(bands[b].values())}</td><td>{", ".join(format(p["SWR"], ".3f") for _,p in sorted(refs[b].items()))}</td></tr>'
            if b in refs
            else f'<tr><th>{b[1:]} m</th><td>{bands[b]["Measured"]} / {sum(bands[b].values())}</td><td>—</td></tr>'
        )
        for b in HF
    )
    planned_refs = {
        j["band"]
        for j in plan["jobs"]
        if j["kind"] == "reference" and not j.get("fallback_for")
    }
    high_refs = [
        b
        for b in HF
        if any(
            r["band"] == b
            and r["criterion"] == "load_swr"
            and r["status"] == "confirmed"
            and any(j["kind"] == "reference" and key(j) == key(r) for j in plan["jobs"])
            for r in rf_findings
        )
    ]
    unconfirmed_refs = [
        b
        for b in HF
        if any(
            row["SWR"] > limit and not row.get("load_check", {}).get("repeat")
            for row in refs.get(b, {}).values()
        )
    ]
    missing_refs = [b for b in HF if b in planned_refs and b not in refs]
    body = f"""<main class="daily"><header><div><h1>MATRIGS · Daily station check</h1><p>{escape(m['start'])} · {escape(m['state'])} · {m['writes']} confirmed switch writes</p></div></header>
    <div class="cards">{cards}</div><div class="daily-grid"><section><h2>Station findings</h2>"""
    if "covered" in m:
        body += f'<p><strong>{len(m["covered"])} / {len(plan["coverage_targets"])} physical devices covered by routes</strong></p>'
        if "pending_measurements" in m:
            total = len(plan["required_measurements"])
            body += f'<p>{total - len(m["pending_measurements"])} / {total} required endpoint measurements completed</p>'
            if m["pending_measurements"]:
                body += listing(
                    "Outstanding endpoint measurements",
                    [f"{ep} · {band[1:]} m" for ep, band in m["pending_measurements"]],
                )
        if m["unchecked"]:
            body += listing("Unchecked devices", m["unchecked"])
        if plan.get("no_vna_route"):
            body += listing(
                "HF devices without a VNA measurement route", plan["no_vna_route"]
            )
        for case in m.get("isolation", []):
            evidence = [f'Original SWR {case["swr"]:.3f}, repeat {case["repeat"]:.3f}']
            for other in case.get("other_high_paths", []):
                evidence.append(
                    f'High on the same termination via {" → ".join(other["path"])} · SWR {other["swr"]:.3f}, repeat {other["repeat"]:.3f}'
                )
            for control in case["controls"]:
                observation = control["result"]
                if "swr" in control:
                    observation += f' · SWR {control["swr"]:.3f}'
                evidence.append(" → ".join(control["path"]) + " · " + observation)
            for conflict in case.get("conflicts", []):
                evidence.append(
                    f'In-limit crossing at {conflict["ts"] or "unknown time"} · SWR {conflict["swr"]:.3f} · '
                    + " → ".join(conflict["path"])
                    + " · "
                    + ", ".join(conflict["components"])
                )
            if case.get("note"):
                evidence.append(case["note"])
            elif case.get("status") == "inconclusive":
                evidence.append(
                    "Inconclusive attribution. No single persistent SWR-visible component fits the observations."
                )
            elif case["narrowed"]:
                evidence.append(
                    "Possible components assuming one persistent fault: "
                    + ", ".join(case["suspects"])
                )
            else:
                evidence.append(
                    "Available controls did not separate the components on the route."
                )
            isolation_notes.extend(
                f'{case["endpoint"]} at {case["frequency"]/1e6:g} MHz · {e}'
                for e in evidence
            )
    if archived_count > len(plan["jobs"]):
        body += f"<p>{archived_count - len(plan['jobs'])} archived A1-80 tests fall entirely outside its measurement windows ({A1_80_COVERAGE}).</p>"
    if high_refs:
        names = ", ".join(b[1:] + " m" for b in high_refs)
        body += (
            f"<p><strong>LOAD-2KA reference above {limit:g} SWR on {names}.</strong> "
            "The primary path and load need a repeat. Treat individual device attribution on these bands as provisional.</p>"
        )
    if missing_refs:
        body += (
            "<p>Missing primary load reference on "
            + ", ".join(b[1:] + " m" for b in missing_refs)
            + ".</p>"
        )
    if unconfirmed_refs:
        body += (
            "<p>Above-limit load reference awaiting confirmation on "
            + ", ".join(b[1:] + " m" for b in unconfirmed_refs)
            + ".</p>"
        )
    if damage:
        body += listing("Archive damage", damage)
    if plan.get("lost_measurements"):
        body += listing(
            "Previously reachable measurements missing from topology",
            [f"{ep} · {b}" for ep, b in plan["lost_measurements"]],
        )
    if any(ep == "LOAD-2KA:1" for ep, _ in m.get("pending_measurements", [])):
        body += "<p><strong>Required LOAD-2KA reference outstanding.</strong></p>"
    if plan.get("station_required_count") is not None:
        body += f'<p>{jobs} primary tests selected. The full station plan requires {plan["station_required_count"]} endpoint measurements.</p>'
    if m.get("endpoints"):
        body += "<p>Commissioning run · " + escape(", ".join(m["endpoints"])) + "</p>"
    if m.get("completeness"):
        body += f'<p>Selected tests: {m["completed"]}/{m["selected"]} complete · {escape(m["completeness"])}</p>'
    if m.get("fallback_attempts"):
        body += f'<p>Availability fallback · {m["fallback_completed"]}/{m["fallback_attempts"]} separate routes completed.</p>'
    if repeat_counts:
        body += (
            "<p>Repeat results · "
            + " · ".join(f"{n} {v}" for v, n in repeat_counts.items())
            + "</p>"
        )
    body += listing("Run errors", m["errors"]) if m["errors"] else ""
    if findings:
        body += "<table><tr><th>Endpoint</th><th>Review</th></tr>"
        for endpoint, issues in queue.items():
            preview = "<br>".join(escape(i) for i in issues[:2])
            if len(issues) > 2:
                preview += listing("Additional readings", issues[2:])
            body += f"<tr><th>{escape(endpoint)}</th><td>{preview}</td></tr>"
        body += (
            "</table><details><summary>Evidence and follow-up checks</summary><ul>"
            + "".join(findings)
            + "</ul></details>"
        )
    else:
        body += "<p>No exceptions detected in the available measurements.</p>"
    overlaps = defaultdict(list)
    for (band, f, device, pair), endpoints in shared.items():
        if len(endpoints) > 1:
            overlaps[band, f, tuple(sorted(endpoints))].append(f"{device}:{pair}")
    if overlaps:
        body += listing(
            "Shared connections on flagged routes",
            [
                f"{band} at {f/1e6:g} MHz · {', '.join(ends)} share {', '.join(pairs)}"
                for (band, f, ends), pairs in overlaps.items()
            ],
        )
    if node_evidence:
        rows = "".join(
            "<tr><th>"
            + escape(uid)
            + "</th>"
            + "".join(
                f"<td>{counts[field]}</td>"
                for field in (
                    "comparable",
                    "measured",
                    "flagged",
                    "incomplete",
                    "pending",
                )
            )
            + "</tr>"
            for uid, counts in sorted(node_evidence.items())
        )
        body += f"<details><summary>Evidence by physical device ({len(node_evidence)})</summary><p>Counts include the primary and fallback routes through each device. A flagged route can implicate its contacts, coax or endpoint.</p><table><tr><th>Device</th><th>Within comparison threshold</th><th>Measured only</th><th>RF flag</th><th>Incomplete</th><th>Pending</th></tr>{rows}</table></details>"
    if isolation_notes:
        body += listing("Fault isolation evidence", isolation_notes)
    body += f"<p>{totals['Incomplete']} incomplete · {totals['Pending']} pending. {unassessed} measured antenna sweeps await comparable history or an accepted baseline.</p>"
    body += f"</section><section><h2>Band coverage and load reference</h2>{plot}<table><tr><th>Band</th><th>Tests measured / planned</th><th>Load SWR</th></tr>{summary}</table></section></div>"
    body += (
        "<h2>Coverage gaps</h2>"
        + listing("Missing band routes", plan["gaps"])
        + listing("Inputs awaiting qualification", plan["unqualified"])
        + listing("Reachable connections outside plan", plan["uncovered"])
        + listing("Planned connections without a complete reading", sorted(remaining))
    )
    if plan.get("uncovered_bands"):
        body += listing(
            "Band-specific connections outside plan", plan["uncovered_bands"]
        )
    if "scheduled_band_connections" in plan:
        scheduled_bands = set(plan["scheduled_band_connections"])
        reachable_bands = (
            set(plan.get("reachable_band_connections", [])) | scheduled_bands
        )
        body += f'<p>{len(plan.get("reachable_connections", []))} reachable connections · {len(plan["planned_connections"])} scheduled · {len(seen)} exercised by complete readings.</p>'
        body += f"<p>{len(reachable_bands)} reachable band-specific connections · {len(scheduled_bands)} scheduled · {len(seen_bands & scheduled_bands)} scheduled connections exercised by complete readings.</p>"
        body += listing(
            "Scheduled band-specific connections without a complete reading",
            sorted(scheduled_bands - seen_bands),
        )
    estimate = plan.get("switching_estimate")
    if estimate:
        body += (
            "<details><summary>Relay switching</summary>"
            f"<p>Initial plan including final restoration: {int(estimate['output_changes'])} estimated relay output changes "
            f"and {int(estimate['device_writes'])} device commands.</p>"
            f"<p>Confirmed device commands during this run: {int(m.get('writes', 0))}.</p></details>"
        )
    body += f'<h2>Detailed measurements</h2><p>Review thresholds: load or checkpoint SWR above {limit:g}, or an absolute SWR change of {delta:g} at the same frequency and route. Recent comparison uses the pointwise median of 3–7 prior measured days. Complex reflection uses R and X at 50 Ω with a minimum change of {reflection_floor:g} and four times the historical median scatter. Accepted baseline: {escape(str(baseline or "none"))}.</p>'
    body += '<button class="btn" id="expand">Expand measured tests</button> <button class="btn" id="collapse">Collapse details</button>'
    for kind, title in (
        ("reference", "Load references"),
        ("antenna", "Antenna sweeps"),
        ("checkpoint", "Qualified terminated inputs"),
        ("screen", "Physical AB inputs awaiting qualification"),
        ("load-route", "Supplemental paths to LOAD-2KA"),
    ):
        rows = [d for group, d in details if group == kind]
        if rows:
            body += (
                f'<details class="group"><summary>{title} ({len(rows)})</summary>'
                + "".join(rows)
                + "</details>"
            )
    if followups:
        diag = dict(
            plan,
            purpose="diagnostic",
            original_run=str(folder.resolve()),
            original_run_id=folder.name,
            jobs=list(followups.values()),
            gaps=[],
            uncovered=[],
        )
        for field in (
            "route_catalog",
            "coverage_targets",
            "no_vna_route",
            "switching_estimate",
        ):
            diag.pop(field, None)
        diag["planned_connections"] = sorted(
            {
                f"{u}:{p}"
                for j in diag["jobs"]
                for u, p in transitions(j["path"])
                if not excluded_selector(u) and u not in VIRTUAL
            }
        )
        (folder / "followup-plan.json").write_text(json.dumps(diag, indent=2))
    else:
        (folder / "followup-plan.json").unlink(missing_ok=True)
    links = ['<a href="plan.json">Route plan</a>', '<a href="run.json">Run status</a>']
    if (folder / "measure.jsonl").exists():
        links.append('<a href="measure.jsonl" download>Raw analyzer data</a>')
    if (folder / "commands.jsonl").exists():
        links.append('<a href="commands.jsonl" download>Switch command audit</a>')
    if followups:
        links.append(
            '<a href="followup-plan.json" download>Same-frequency follow-up plan</a>'
        )
    body += "<footer>" + " · ".join(links) + "</footer></main>"
    template = (
        DASHBOARD.read_text()
        .split("<body>", 1)[0]
        .replace("Matrigs Measurements Dashboard", "MATRIGS daily station check")
    )
    tmp = folder / ".report.html.tmp"
    controls = """<script>
    document.querySelector('#expand').onclick = () => {
      for (const test of document.querySelectorAll('.test[data-observed="1"]')) {
        test.closest('.group').open = true;
        test.open = true;
        for (const detail of test.querySelectorAll('details')) detail.open = true;
      }
    };
    document.querySelector('#collapse').onclick = () => {
      for (const detail of document.querySelectorAll('details')) detail.open = false;
    };
    </script>"""
    tmp.write_text(template + "<body>" + body + controls + "</body></html>")
    tmp.replace(folder / "report.html")
    return {
        "review_tests": len(findings),
        "rf_alert_tests": rf_alert_tests,
        "findings": rf_findings,
        "high_reference_bands": (
            high_refs
            if m.get("scope")
            else [b for b in HF if b in high_refs or b in unconfirmed_refs]
        ),
        "unconfirmed_reference_bands": unconfirmed_refs,
        "missing_reference_bands": missing_refs,
        "repeats": dict(repeat_counts),
    }


def qualified_ports(plan):
    return {
        j["endpoint"]
        for j in plan.get("route_catalog", plan["jobs"])
        if j["kind"] == "checkpoint" and not excluded_selector(j["endpoint"])
    }
