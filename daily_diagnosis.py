"""Frequency-specific RF comparisons and route discrimination."""

from collections import defaultdict
from math import isfinite
from statistics import median

from daily_plan import VIRTUAL, excluded_selector, uses_bypass
from measure_v11 import measurement_frequency_supported, utc_now
from station_errors import AcquisitionError


def components(job):
    """The through contact, the coax to it and its terminated input are distinct."""
    result = set()
    left = None
    via = []
    for right in job["path"]:
        uid = right.split(":")[0]
        if uid in VIRTUAL or excluded_selector(uid):
            if uid not in via:
                via.append(uid)
            continue
        if left is not None:
            if via:
                result.add(f"Route segment {left} → {right} via {', '.join(via)}")
            elif left.split(":")[0] == uid:
                result.add(f"Contact {left} → {right}")
            else:
                result.add(f"Cable {left} → {right}")
        left, via = right, []
    role = "Termination" if job["kind"] in ("screen", "checkpoint") else "Endpoint"
    result.add(f"{role} {job['endpoint']}")
    return result


def signatures(jobs, suspects):
    groups = defaultdict(list)
    paths = [components(job) for job in jobs]
    for c in sorted(suspects):
        groups[tuple(i for i, path in enumerate(paths) if c in path)].append(c)
    return list(groups.values())


def valid_sample(row):
    return (
        bool(row)
        and not row.get("error")
        and all(
            isinstance(row.get(k), (int, float)) and isfinite(row[k])
            for k in ("SWR", "R", "X", "f")
        )
        and row["SWR"] >= 1
    )


def representative(row, limit=1.5):
    """Choose one eligible observation, preserving the original row on disk."""
    if not valid_sample(row):
        return None
    repeat = None
    weekly = row.get("weekly", {})
    if weekly.get("status") == "cleared on repeat":
        repeat = weekly.get("repeat")
        if not repeat:
            return None
    elif weekly.get("status") not in {None, "within range"}:
        return None
    load = row.get("load_check")
    if load is not None:
        if load.get("confirmed") is not False or not load.get("repeat"):
            return None
        repeat = load["repeat"]
        limit = load.get("limit", limit)
    for check in row.get("rf_checks", ()):
        if check.get("status") != "cleared" or not check.get("repeat"):
            return None
        repeat = check["repeat"]
    if repeat is not None:
        if not valid_sample(repeat) or repeat["f"] != row["f"]:
            return None
        row = dict(row, **repeat)
    if (
        row.get("kind") in {"reference", "load-route", "checkpoint"}
        and row["SWR"] > limit
    ):
        return None
    return row


def reconcile_cases(cases, manifest, rows, limit):
    """Apply same-frequency in-limit crossings to the provisional control results."""
    if not cases:
        return
    if not hasattr(rows, "items"):
        grouped = defaultdict(list)
        for row in rows:
            grouped[row["endpoint"], row["band"], row["path"]].append(row)
        rows = grouped
    observations = defaultdict(list)
    high_terminations = defaultdict(list)
    for job in manifest["jobs"]:
        samples = rows.get((job["endpoint"], job["band"], " -> ".join(job["path"])), [])
        if len(samples) != len(job["frequencies"]) or {
            r["f"] for r in samples if valid_sample(r)
        } != set(job["frequencies"]):
            continue
        section = components(job)
        for sample in samples:
            load = sample.get("load_check", {})
            repeat = load.get("repeat")
            if (
                job["kind"] in {"reference", "load-route", "checkpoint"}
                and load.get("confirmed") is True
                and valid_sample(repeat)
                and repeat["f"] == sample["f"]
                and min(sample["SWR"], repeat["SWR"]) > limit
            ):
                high_terminations[job["endpoint"], job["band"], sample["f"]].append(
                    (job, sample, section)
                )
            reading = representative(dict(sample, kind=job["kind"]), limit)
            if not reading or job["kind"] == "screen":
                continue
            if job["kind"] == "antenna" and sample.get("weekly", {}).get(
                "status"
            ) not in {"within range", "cleared on repeat"}:
                continue
            observations[job["band"], reading["f"]].append((job, reading, section))
    for case in cases:
        for control in case.get("controls", []):
            reading = control.get("reading")
            if (
                control.get("result") == "within limit"
                and valid_sample(reading)
                and reading["f"] == case["frequency"]
            ):
                observations[case["band"], reading["f"]].append(
                    (control, reading, components(control))
                )
    for case in cases:
        original = set(case.setdefault("original_suspects", list(case["suspects"])))
        if case.get("criterion") == "reflection":
            case.update(
                conflicts=[],
                suspects=sorted(original),
                narrowed=False,
                status="unresolved",
            )
            continue
        remaining = set(original)
        conflicts = []
        seen = set()
        case["other_high_paths"] = []
        # A repeatable high result on another chain to the same termination
        # constrains a shared explanation. Separate endpoints can have independent faults.
        for job, reading, section in high_terminations[
            case["endpoint"], case["band"], case["frequency"]
        ]:
            if job["path"] == case["path"] or min(case["swr"], case["repeat"]) <= limit:
                continue
            remaining.intersection_update(section)
            case["other_high_paths"].append(
                dict(
                    path=job["path"],
                    ts=reading.get("ts"),
                    swr=reading["SWR"],
                    repeat=reading["load_check"]["repeat"]["SWR"],
                )
            )
        for job, reading, section in observations[case["band"], case["frequency"]]:
            shared = original & section
            marker = (tuple(job["path"]), reading.get("ts"), reading["SWR"])
            if not shared or job["path"] == case["path"] or marker in seen:
                continue
            seen.add(marker)
            remaining -= shared
            conflicts.append(
                dict(
                    endpoint=job["endpoint"],
                    path=job["path"],
                    frequency=reading["f"],
                    ts=reading.get("ts"),
                    swr=reading["SWR"],
                    components=sorted(shared),
                )
            )
        case["conflicts"] = conflicts
        case["suspects"] = sorted(remaining)
        case["narrowed"] = bool(remaining) and (
            case.get("narrowed", False) or remaining != original
        )
        case["status"] = (
            "inconclusive"
            if not remaining
            else "narrowed" if case["narrowed"] else "unresolved"
        )


def discriminator(original, jobs, controls, comparable=()):
    already = {tuple(j["path"]) for j in [original, *controls]}
    # Count previously indistinguishable pairs which a new observation can separate.
    groups = [set(group) for group in signatures(controls, components(original))]
    candidates = []
    for job in jobs:
        path = tuple(job["path"])
        if (
            job["band"] != original["band"]
            or path in already
            or job["kind"] == "screen"
        ):
            continue
        route = components(job)
        gain = sum(len(group & route) * len(group - route) for group in groups)
        if gain:
            candidates.append(
                (
                    path not in comparable,
                    not uses_bypass(path),
                    -gain,
                    len(path),
                    path,
                    job,
                )
            )
    return min(candidates, key=lambda x: x[:-1])[-1] if candidates else None


def gamma(row):
    z = complex(row["R"], row["X"])
    if z.real < 0:
        raise ValueError("Negative resistance in passive reflection measurement")
    return (z - 50) / (z + 50)


def reflection_trigger(reading, history, accepted=None, floor=0.05):
    """Estimate repeatability on the same path/frequency on at least 3 prior days."""
    if (
        len(history) < 3
        or any(r["R"] < 0 for r in [reading, *history])
        or (accepted and accepted["R"] < 0)
    ):
        return None
    samples = [gamma(r) for r in history]
    middle = complex(median(x.real for x in samples), median(x.imag for x in samples))
    scatter = median(abs(x - middle) for x in samples)
    # A nonzero floor avoids alarms based solely on display rounding.
    limit = max(floor, 4 * scatter)
    center = gamma(accepted) if accepted else middle
    distance = abs(gamma(reading) - center)
    if distance < limit:
        return None
    return dict(
        metric="reflection",
        center=[center.real, center.imag],
        threshold=limit,
        original=distance,
        days=len(samples),
    )


def repeat_verdict(trigger, reading):
    if not reading:
        return "inconclusive"
    if trigger["metric"] == "reflection":
        if reading["R"] < 0:
            return "inconclusive"
        distance = abs(gamma(reading) - complex(*trigger["center"]))
        return "confirmed" if distance >= trigger["threshold"] else "cleared"
    if trigger["metric"] == "load_swr":
        return "confirmed" if reading["SWR"] > trigger["threshold"] else "cleared"
    difference = reading["SWR"] - trigger["healthy"]
    if abs(difference) < trigger["threshold"]:
        return "cleared"
    return (
        "confirmed"
        if difference * (trigger["original"] - trigger["healthy"]) > 0
        else "inconclusive"
    )


def isolate_route(station, job, point, candidates, medians, limit, *, archive=None):
    """Probe the confirmed frequency. Interpret controls under a single-fault hypothesis."""
    freq = point["f"]
    original = components(job)
    remaining = set(original)
    result = dict(
        endpoint=job["endpoint"],
        band=job["band"],
        path=job["path"],
        frequency=freq,
        swr=point["SWR"],
        repeat=point["repeat_swr"],
        ts=point.get("ts"),
        original_components=sorted(original),
        suspects=sorted(original),
        narrowed=False,
        controls=[],
    )
    if archive is not None:
        archive.append(result)
    if any(
        c["metric"] == "reflection" and c["status"] == "confirmed"
        for c in point.get("rf_checks", ())
    ) and not (
        point.get("load_check", {}).get("confirmed")
        or point.get("weekly", {}).get("status") == "review"
        or any(
            c["metric"] == "swr_change" and c["status"] == "confirmed"
            for c in point.get("rf_checks", ())
        )
    ):
        result.update(
            criterion="reflection",
            status="unresolved",
            note="The impedance change repeated. SWR-only controls cannot isolate this change.",
        )
        return result
    options = []
    for other in candidates:
        if other["band"] != job["band"] or other["path"] == job["path"]:
            continue
        if other["kind"] == "screen" or not measurement_frequency_supported(
            other["endpoint"], freq, kind=other["kind"]
        ):
            continue
        median = medians.get(
            (other["endpoint"], other["band"], " -> ".join(other["path"])), {}
        ).get(freq)
        if other["kind"] == "antenna" and median is None:
            continue
        options.append((other, components(other), median))
    # Three independent controls keep one broad sweep anomaly from monopolizing the station.
    while options and len(result["controls"]) < 3 and len(remaining) > 1:
        ranked = []
        for other, section, median in options:
            overlap = len(remaining & section)
            gain = overlap * (len(remaining) - overlap)
            if gain:
                same_load = job["endpoint"] == other["endpoint"] and job["kind"] in {
                    "reference",
                    "load-route",
                }
                ranked.append(
                    (
                        not (same_load and not result["controls"]),
                        not uses_bypass(other["path"]),
                        -gain,
                        station.switching_cost(other, frequency=freq),
                        len(other["path"]),
                        other["path"],
                        other,
                        section,
                        median,
                    )
                )
        if not ranked:
            break
        *_, other, section, median = min(ranked, key=lambda x: x[:-3])
        options.remove((other, section, median))
        control = dict(
            endpoint=other["endpoint"], kind=other["kind"], path=other["path"]
        )
        try:
            station.preflight(other)
        except AcquisitionError:
            raise
        except RuntimeError as err:
            # No device was acquired. Other saved controls may still be available.
            result.setdefault("unavailable", {})[str(err)] = other["endpoint"]
            continue
        result["controls"].append(control)
        try:
            station.prepare(other)
            reading = station.read(other, freq)

            # Known 50-ohm controls have an absolute limit. An antenna needs its own median.
            def verdict(swr):
                if other["kind"] != "antenna":
                    return int(swr > limit)
                return -1 if swr < median * 0.8 else int(swr > median * 1.2)

            observed = verdict(reading["SWR"])
            control.update(
                swr=reading["SWR"], median=median, reading=dict(reading, ts=utc_now())
            )
            if observed:
                control["repeat_reading"] = dict(
                    station.read(other, freq), ts=utc_now()
                )
                control["repeat"] = control["repeat_reading"]["SWR"]
                if verdict(control["repeat"]) != observed:
                    control["result"] = "inconclusive"
                    continue
            control["result"] = "high or changed" if observed else "within limit"
            if observed:
                remaining &= section
            else:
                remaining -= section
            result.update(
                suspects=sorted(remaining),
                narrowed=bool(remaining) and remaining != original,
            )
        except AcquisitionError as err:
            control.update(result="unavailable", error=str(err))
            raise
        except RuntimeError as err:
            control.update(result="unavailable", error=str(err))
            station.release(station.owned.copy())
    result["suspects"] = sorted(remaining)
    result["narrowed"] = bool(remaining) and remaining != original
    return result
