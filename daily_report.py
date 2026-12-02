"""Generate an offline daily view using the station dashboard's existing theme."""

import json
import math
from collections import Counter, defaultdict
from datetime import datetime
from html import escape
from pathlib import Path
from statistics import median

from daily_plan import HF, VIRTUAL, transitions

DASHBOARD = Path(__file__).with_name("dashboard.html")


def load(folder, name):
    return json.loads((folder / name).read_text())


def key(job):
    return (job["endpoint"], job["band"], " -> ".join(job["path"]))


def records(folder):
    grouped = defaultdict(list)
    file = folder / "measure.jsonl"
    if file.exists():
        for number, line in enumerate(file.read_text().splitlines(), 1):
            try:
                row = json.loads(line)
            except ValueError:
                raise ValueError(f"{file}:{number} is invalid JSON") from None
            grouped[row["endpoint"], row["band"], row["path"]].append(row)
    return grouped


def points(rows):
    return {
        r["f"]: r
        for r in rows
        if not r.get("error")
        and all(
            isinstance(r.get(k), (int, float)) and math.isfinite(r[k])
            for k in ("SWR", "R", "X", "f")
        )
        and r["SWR"] >= 1
    }


def complete(rows, job):
    return len(rows) == len(job["frequencies"]) and set(points(rows)) == set(
        job["frequencies"]
    )


def comparable(folder, latest):
    """Use only prior finished daily sweeps, with one observation per test per UTC day."""
    result = defaultdict(dict)
    for file in sorted(folder.parent.glob("*/run.json")):
        m = load(file.parent, "run.json")
        if m["state"] != "finished" or m["start"][:10] >= latest[:10]:
            continue
        grouped = records(file.parent)
        prior_plan = load(file.parent, "plan.json")
        if prior_plan.get("purpose") == "diagnostic":
            continue
        for job in prior_plan["jobs"]:
            k = key(job)
            if complete(grouped[k], job):
                result[k][m["start"][:10]] = points(grouped[k])
    return result


def chart(series, unit, xunit):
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
        vertices = " ".join(f"{x:.2f},{y:.2f}" for x, y in coords)
        lines.append(
            f'<polyline points="{vertices}" fill="none" stroke="{color}" stroke-width="2.4"/>'
        )
        for x, y in coords:
            if len(coords) <= 8:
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


def make_report(folder, baseline=None, delta=0.3, limit=1.5):
    m = load(folder, "run.json")
    plan = load(folder, "plan.json")
    grouped = records(folder)
    history = comparable(folder, m["start"])
    originating = None
    if plan.get("purpose") == "diagnostic" and plan.get("original_run"):
        origin = Path(plan["original_run"])
        if (origin / "measure.jsonl").is_file():
            originating = records(origin)
    accepted = {}
    if baseline:
        bm = load(baseline, "run.json")
        if bm["state"] != "finished" or bm["start"] >= m["start"]:
            raise ValueError("Select an earlier finished run as the accepted baseline")
        raw = records(baseline)
        accepted = {
            key(j): points(raw[key(j)])
            for j in load(baseline, "plan.json")["jobs"]
            if complete(raw[key(j)], j)
        }
    totals = Counter()
    seen = set()
    findings, details, refs = [], [], {}
    queue = defaultdict(list)
    bands = defaultdict(Counter)
    shared = defaultdict(set)
    unassessed = 0
    followups = {}
    qualified = qualified_ports(plan)

    def repeat(job, frequency):
        k = key(job)
        if k not in followups:
            followups[k] = dict(job, frequencies=[])
        if frequency not in followups[k]["frequencies"]:
            followups[k]["frequencies"].append(frequency)

    for job in plan["jobs"]:
        k = key(job)
        uid, band, path = k
        rows = grouped.get(k, [])
        now = points(rows)
        expected = job["frequencies"]
        ok = complete(rows, job)
        title = f"{uid} · {band[1:]} m"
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
        comparison_notes = []
        errors = [str(r["error"]) for r in rows if r.get("error")]
        if not ok:
            state = "Incomplete" if rows else "Pending"
        else:
            state = "Measured"
            seen.update(
                f"{u}:{p}" for u, p in transitions(job["path"]) if u not in VIRTUAL
            )
        if now:
            if originating is not None:
                original = points(originating.get(k, []))
                for f in now.keys() & original.keys():
                    comparison_notes.append(
                        f'Repeat at {f/1e6:g} MHz: original SWR {original[f]["SWR"]:.2f}, now {now[f]["SWR"]:.2f}.'
                    )
            worst = max(now, key=lambda f: now[f]["SWR"])
            if job["kind"] != "antenna" and now[worst]["SWR"] > limit:
                suspect_freqs.append(worst)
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
                    if abs(diff) >= delta:
                        suspect_freqs.append(f)
                        alerts.append(f"{diff:+.2f} SWR vs {label} at {f/1e6:g} MHz")
            if ok and job["kind"] == "antenna" and not previous and not recent:
                unassessed += 1
        if ok and job["kind"] == "reference":
            refs.setdefault(band, {}).update(now)
        totals[state] += 1
        bands[band][state] += 1
        if alerts or errors:
            prefix = [p for p in job["path"][:-1] if p in qualified]
            hint = "Repeat at the same frequency and band."
            if prefix:
                hint += f" Compare the shared approach ending at {prefix[-1]}."
            elif job["kind"] != "reference":
                hint += " Check LOAD-2KA on this band."
            for f in set(suspect_freqs):
                for device, connection in transitions(job["path"]):
                    if device not in VIRTUAL:
                        shared[band, f, device, connection].add(uid)
                repeat(job, f)
                if prefix:
                    pin = prefix[-1]
                    repeat(
                        dict(
                            job,
                            kind="checkpoint",
                            endpoint=pin,
                            path=job["path"][: job["path"].index(pin) + 1],
                        ),
                        f,
                    )
                if job["kind"] != "reference":
                    load_job = next(
                        (
                            j
                            for j in plan["jobs"]
                            if j["kind"] == "reference" and j["band"] == band
                        ),
                        None,
                    )
                    if load_job:
                        repeat(load_job, f)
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
            f'<tr><td>{f/1e6:.6f}</td><td>{p["SWR"]:.4f}</td><td>{p["R"]:.3f}</td><td>{p["X"]:+.3f}</td><td>{escape(p["ts"])}</td></tr>'
            for f, p in sorted(now.items())
        )
        detail += f'<p class="route">{escape(path)}</p>{plots}<p>{escape(" ".join(comparison_notes))}</p>'
        if entries:
            detail += f"<details><summary>Measurement points</summary><table><tr><th>MHz</th><th>SWR</th><th>R (Ω)</th><th>X (Ω)</th><th>UTC</th></tr>{entries}</table></details>"
        details.append(
            (
                job["kind"],
                detail + (listing("Errors", errors) if errors else "") + "</details>",
            )
        )
    jobs = len(plan["jobs"])
    complete_n = totals["Measured"]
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
    body = f"""<main class="daily"><header><div><h1>MATRIGS · Daily station check</h1><p>{escape(m['start'])} · {escape(m['state'])} · {m['writes']} confirmed switch writes</p></div></header>
    <div class="cards">{cards}</div><div class="daily-grid"><section><h2>Station findings</h2>"""
    if m.get("endpoints"):
        body += "<p>Commissioning run · " + escape(", ".join(m["endpoints"])) + "</p>"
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
    body += f'<h2>Detailed measurements</h2><p>Review thresholds: load or checkpoint SWR above {limit:g}, or an absolute SWR change of {delta:g} at the same frequency and route. Recent comparison uses the pointwise median of 3–7 prior measured days. Accepted baseline: {escape(str(baseline or "none"))}.</p>'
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
            jobs=list(followups.values()),
            gaps=[],
            uncovered=[],
        )
        diag["planned_connections"] = sorted(
            {
                f"{u}:{p}"
                for j in diag["jobs"]
                for u, p in transitions(j["path"])
                if u not in VIRTUAL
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


def qualified_ports(plan):
    return {j["endpoint"] for j in plan["jobs"] if j["kind"] == "checkpoint"}
