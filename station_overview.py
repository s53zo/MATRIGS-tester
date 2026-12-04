"""Operator summary of a full station check, grouped by the evidence in its archive."""

import hashlib
import json
import re
from collections import Counter

from daily_diagnosis import reconcile_cases
from daily_report import (
    assessment_jobs,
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


def summarize(folder, meta, current_routes):
    plan = json.loads((folder / "plan.json").read_text())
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

    for item in rf_findings:
        if item["status"] == "cleared":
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
        for case in meta.get("isolation", []):
            title = case["endpoint"].split(":")[0] + " · fault isolation"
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
            finding("rf", title, detail, job, case["frequency"])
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
            -len(g["evidence"]),
            g["title"],
        ),
    )
    return dict(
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
