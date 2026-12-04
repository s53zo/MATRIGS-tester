"""Operator summary of a full station check, grouped by the evidence in its archive."""

import hashlib
import json
import re
from collections import Counter

from daily_plan import excluded_selector
from daily_diagnosis import components, reconcile_cases, representative
from daily_plan import uses_bypass
from measure_v11 import measurement_frequency_supported
from daily_report import (
    assessment_jobs,
    filter_selector_results,
    complete,
    finding_description,
    key,
    point_findings,
    points,
    records,
)


def route_id(job):
    return hashlib.sha256(json.dumps(key(job)).encode()).hexdigest()[:20]


def offline_device(reason):
    # Run summaries prefix the device report with the attempted endpoint and band.
    match = re.fullmatch(
        r"(?:\S+ B\d+: )?(\S+) reported MODE OFFLINE", reason.partition(": {")[0]
    )
    return match[1] if match else None


def failure_group(reason):
    if uid := offline_device(reason):
        return "offline", uid + " offline"
    reason = reason.split(": {", 1)[0]
    if " in use by " in reason or reason.endswith(" already has an active connection"):
        return "busy", reason
    if reason.endswith(" did not confirm INTERNAL"):
        return "error", reason.split()[0] + " relay selection failed"
    return "error", reason


def isolation_card(case, current_routes):
    endpoint, freq = case["endpoint"], case["frequency"]
    suspects = set(case["suspects"]) if case.get("narrowed") else set()
    pins = case["path"]
    cables = [
        f"{a} → {b}" for a, b in zip(pins, pins[1:]) if f"Cable {a} → {b}" in suspects
    ]
    involved = {endpoint}
    for component in suspects:
        for pin in re.findall(r"[\w-]+:[\w-]+", component):
            if pin == endpoint or component.startswith("Termination "):
                involved.add(pin)
            else:
                involved.add(pin.split(":")[0])
    strength = "Cause still open"
    headline = f"Check the route to {endpoint}"
    why = "The repeated reading triggered a review. The route comparisons did not identify one section."
    first = f"Repeat the original route to {endpoint} at {freq / 1000:g} kHz."
    suggestion = None
    if case.get("criterion") == "reflection":
        why = "The impedance change repeated. The SWR comparisons cannot locate it."
    elif case.get("status") == "inconclusive":
        why = "The readings conflict. No single persistent fault explains the failing and passing paths."
    if suspects:
        strength = (
            "Isolated to one component"
            if len(suspects) == 1
            else "Narrowed to a section"
        )
        headline = (
            ("Inspect " + next(iter(suspects)))
            if len(suspects) == 1
            else (
                f"Inspect the branch from {cables[0].split()[0]} to {cables[-1].split()[-1]}"
                if cables
                else f"Inspect the shared section on the route to {endpoint}"
            )
        )
        single = next(iter(suspects)) if len(suspects) == 1 else ""
        if single.startswith("Termination "):
            name, port = single.split()[1].split(":")
            headline = f"Check the termination on {name} input {port}"
        why = (
            f"The comparisons leave {len(suspects)} possible components on the measured path."
            if len(suspects) > 1
            else "Only this component fits the comparisons under a single persistent fault."
        )
        crossings = [x for x in case.get("conflicts", []) if x["endpoint"] != endpoint]
        if crossings:
            crossing = max(crossings, key=lambda x: len(x["components"]))
            why += f" The route to {crossing['endpoint']} shared part of the path and passed (SWR {crossing['swr']:.3f})."
        if cables:
            first = f"Inspect the jumper and connectors from {cables[-1].split()[0]} to {cables[-1].split()[-1]}."
        else:
            first = "Inspect " + ", ".join(sorted(suspects)) + "."
        if single.startswith("Termination "):
            first = f"Verify the 50 Ω termination with input {port} inactive."
        tried = {tuple(pins), *(tuple(c["path"]) for c in case["controls"])}
        options = []
        for rid, j in current_routes.items():
            if (
                j["kind"] not in {"load-route", "reference", "checkpoint"}
                or j["band"] != case["band"]
                or tuple(j["path"]) in tried
                or not measurement_frequency_supported(
                    j["endpoint"], freq, kind=j["kind"]
                )
            ):
                continue
            shared = suspects & components(j)
            if 0 < len(shared) < len(suspects):
                options.append(
                    (
                        (
                            j["endpoint"] != endpoint,
                            -len(shared) * (len(suspects) - len(shared)),
                            not uses_bypass(j["path"]),
                            len(j["path"]),
                            rid,
                        ),
                        rid,
                        j,
                        shared,
                    )
                )
        if (
            options
            and len(suspects) > 1
            and not any(s.startswith("Termination ") for s in suspects)
        ):
            _, rid, j, shared = min(options, key=lambda o: o[0])
            different = [
                pin
                for pin in j["path"]
                if pin not in pins
                and pin.partition(":")[0] in {p.partition(":")[0] for p in pins}
            ]
            via = f" via {different[-1]}" if different else " on an alternate path"
            first = f"Measure {j['endpoint']}{via} at {freq / 1000:g} kHz. A pass would clear the shared part. A repeatable high SWR would point back to it."
            suggestion = dict(route=rid, endpoint=j["endpoint"], frequency=freq)
    return dict(
        headline=headline,
        strength=strength,
        why=why,
        first=first,
        devices=sorted(involved),
        endpoints=[endpoint],
        frequency=freq,
        suggestion=suggestion,
    )


def summarize(folder, meta, current_routes, previous=None):
    plan = json.loads((folder / "plan.json").read_text())
    meta = dict(meta)
    filter_selector_results(plan, meta)
    damage = []
    measured = records(folder, warnings=damage)
    groups = {}
    totals = Counter()
    recorded_errors = set()
    limit = meta.get("reference_limit", 1.5)

    reconcile_cases(meta.get("isolation", []), plan, measured, limit)
    persisted = meta.get("rf_review", {}).get("findings")
    rf_findings = [] if persisted is None else list(persisted)

    def finding(category, title, detail, job=None, frequency=None):
        group = groups.setdefault(
            (category, title), dict(category=category, title=title, evidence=[])
        )
        evidence = dict(text=detail)
        if job is not None:
            rid = route_id(job)
            f = frequency or job["frequencies"][0]
            evidence.update(endpoint=job["endpoint"], band=job["band"], frequency=f)
            if rid in current_routes:
                evidence["route"] = rid
        group["evidence"].append(evidence)

    for job in assessment_jobs(plan):
        rows = measured.get(key(job), [])
        primary = not job.get("fallback_for")
        valid = points(rows)
        if primary:
            totals["planned"] += 1
            totals["measured"] += complete(rows, job)
            if valid and not all("weekly" in r for r in valid.values()):
                totals["baseline_pending"] += 1

        errors = [r for r in rows if r.get("error")]
        for row in errors:
            reason = row["error"]
            recorded_errors.add(f'{job["endpoint"]} {job["band"]}: {reason}')
            category, title = failure_group(reason)
            finding(category, title, reason, job, row.get("f"))
        if primary and not errors and not complete(rows, job):
            finding(
                "coverage",
                "Routes with missing measurements",
                f'{len(valid)} of {len(job["frequencies"])} points recorded',
                job,
            )
        if persisted is None:
            for row in valid.values():
                rf_findings.extend(point_findings(job, row, limit))

    isolated = {(key(c), c["frequency"]) for c in meta.get("isolation", [])}
    for item in rf_findings:
        if excluded_selector(item["endpoint"]) or item["status"] == "cleared":
            continue
        if item["status"] == "confirmed" and (key(item), item["frequency"]) in isolated:
            continue
        category = "rf"
        title = item["endpoint"] + " · " + item["criterion"]
        if item["status"] == "inconclusive":
            category = "coverage"
            title = item["endpoint"] + " · RF readings needing confirmation"
        elif item["criterion"] == "weekly":
            category = "weekly"
            title = item["endpoint"] + " · confirmed weekly change"
        elif item["criterion"] == "load_swr":
            title = "High SWR on paths to " + item["endpoint"].split(":")[0]
        finding(category, title, finding_description(item), item, item["frequency"])

    for warning in damage:
        finding("run", "Measurement archive damaged", warning)
    if plan.get("lost_measurements"):
        finding(
            "coverage",
            "Previously reachable measurements missing from topology",
            ", ".join(f"{ep} · {b}" for ep, b in plan["lost_measurements"]),
        )
    if any(ep == "LOAD-2KA:1" for ep, _ in meta.get("pending_measurements", [])):
        finding(
            "coverage",
            "Required LOAD-2KA reference outstanding",
            "The full check has no completed primary load reference.",
        )

    if "covered" in meta:
        if meta.get("pending_measurements"):
            finding(
                "coverage",
                "Required endpoint measurements outstanding",
                ", ".join(
                    f"{ep} · {band[1:]} m" for ep, band in meta["pending_measurements"]
                ),
            )
        if meta["unchecked"]:
            finding(
                "coverage",
                f'{len(meta["unchecked"])} devices unchecked',
                ", ".join(meta["unchecked"]),
            )
        sections = {}
        for case in meta.get("isolation", []):
            identity = (
                case["band"],
                case["frequency"],
                tuple(sorted(case["suspects"])) if case["narrowed"] else key(case),
            )
            title = sections.setdefault(
                identity,
                f"{case['endpoint']} · {case['frequency']/1000:g} kHz · fault isolation {len(sections)+1}",
            )
            job = dict(endpoint=case["endpoint"], band=case["band"], path=case["path"])
            detail = f'Original SWR {case["swr"]:.3f}, repeat {case["repeat"]:.3f}. '
            if case.get("note"):
                detail += case["note"]
            elif case.get("status") == "inconclusive":
                detail += "Inconclusive attribution. No single persistent SWR-visible component fits the observations."
            elif case["narrowed"]:
                detail += (
                    "Possible components assuming one persistent fault: "
                    + ", ".join(case["suspects"])
                )
            else:
                detail += "The available controls could not separate the components on this route."
            finding("rf", title, detail + " " + " → ".join(case["path"]), job, case["frequency"])
            group = groups["rf", title]
            if "card" not in group:
                group["card"] = isolation_card(case, current_routes)
            card = group["card"]
            if case["endpoint"] not in card["endpoints"]:
                card["endpoints"].append(case["endpoint"])
                card["devices"].append(case["endpoint"])
            for other in case.get("other_high_paths", []):
                text = (
                    f'Same termination on another path · SWR {other["swr"]:.3f}, repeat {other["repeat"]:.3f} · '
                    + " → ".join(other["path"])
                )
                finding(
                    "rf", title, text, dict(job, path=other["path"]), case["frequency"]
                )
            for conflict in case.get("conflicts", []):
                text = (
                    f'In-limit crossing · SWR {conflict["swr"]:.3f} at {conflict["ts"] or "unknown time"} · '
                    + " → ".join(conflict["path"])
                    + " · "
                    + ", ".join(conflict["components"])
                )
                finding(
                    "rf",
                    title,
                    text,
                    dict(conflict, band=case["band"]),
                    case["frequency"],
                )
            for control in case["controls"]:
                value = control.get("swr")
                result = control["result"] + (
                    f" · SWR {value:.3f}" if value is not None else ""
                )
                finding(
                    "rf",
                    title,
                    result + " · " + " → ".join(control["path"]),
                    dict(job, endpoint=control["endpoint"], path=control["path"]),
                    case["frequency"],
                )

    for reason in dict.fromkeys(meta.get("errors", [])):
        if reason in recorded_errors:
            continue
        title = (
            "Device restoration needs checking"
            if "restore" in reason.lower()
            else "Station check error"
        )
        finding("run", title, reason)
    if meta["state"] != "finished":
        finding("run", "Station check stopped early", meta["state"].capitalize())
    if not totals["planned"]:
        finding(
            "coverage",
            "No routes were assessed",
            "The archived plan contains no primary measurements.",
        )

    for group in groups.values():
        if group["category"] == "rf" and group["title"].startswith("High SWR"):
            bands = sorted(
                {int(item["band"][1:]) for item in group["evidence"]}, reverse=True
            )
            group["title"] += " · " + ", ".join(str(b) for b in bands) + " m"
    priorities = ["run", "weekly", "rf", "error", "offline", "coverage", "busy"]
    issues = sorted(
        groups.values(),
        key=lambda g: (
            priorities.index(g["category"]),
            {"Isolated to one component": 0, "Narrowed to a section": 1}.get(
                g.get("card", {}).get("strength"), 2
            ),
            -len(g["evidence"]),
            g["title"],
        ),
    )
    later_passes = []
    for case in (previous or {}).get("isolation", []):
        if (
            excluded_selector(case["endpoint"])
            or (key(case), case["frequency"]) in isolated
        ):
            continue
        rows = [
            r for r in measured.get(key(case), []) if r.get("f") == case["frequency"]
        ]
        if not rows or rows[-1].get("kind") not in {
            "checkpoint",
            "reference",
            "load-route",
        }:
            continue
        reading = representative(rows[-1], limit)
        if reading and reading["SWR"] <= limit:
            card = isolation_card(case, {})
            card["later"] = (
                f"The same route passed at {case['frequency']/1000:g} kHz with SWR {reading['SWR']:.3f} in the latest check."
            )
            later_passes.append(
                dict(
                    category="history",
                    title=case["endpoint"],
                    card=card,
                    evidence=[
                        dict(
                            text=f"Earlier SWR {case['swr']:.3f}, repeat {case['repeat']:.3f}. "
                            + " → ".join(case["path"])
                        )
                    ],
                )
            )
    return dict(
        later_passes=later_passes,
        start=meta["start"],
        end=meta.get("end"),
        measured=totals["measured"],
        planned=totals["planned"],
        baseline_pending=totals["baseline_pending"],
        issues=issues,
        **(
            dict(
                covered=len(meta["covered"]),
                devices=len(plan["coverage_targets"]),
                no_vna_route=plan.get("no_vna_route", []),
                **(
                    dict(
                        required=len(plan["required_measurements"]),
                        measured_required=len(plan["required_measurements"])
                        - len(meta["pending_measurements"]),
                    )
                    if "pending_measurements" in meta
                    else {}
                ),
            )
            if "covered" in meta
            else {}
        ),
    )
