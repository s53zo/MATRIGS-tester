"""Offline regression fixtures for RF evidence, history, and diagnostic replay."""

import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock

from daily_diagnosis import components, isolate_route, reconcile_cases
from daily_report import key, make_report, records, representative, weekly_medians
from station_errors import AcquisitionError
from station_overview import summarize


FREQUENCY = 14_100_000


def job(endpoint, kind, frequencies=None):
    return dict(
        endpoint=endpoint,
        kind=kind,
        band="B20",
        path=["VNA-RE:A", "S:1", "S:A", endpoint],
        frequencies=frequencies or [FREQUENCY],
    )


def row(route, swr, frequency=FREQUENCY, **extra):
    return dict(
        endpoint=route["endpoint"],
        kind=route["kind"],
        band=route["band"],
        path=key(route)[2],
        ts="2026-02-01T10:00:00Z",
        SWR=swr,
        R=50.0,
        X=0.0,
        f=frequency,
        **extra,
    )


def archive(folder, jobs, rows, *, day="2026-02-01", plan=None, meta=None):
    folder.mkdir(parents=True)
    (folder / "plan.json").write_text(
        json.dumps(
            dict(
                jobs=jobs,
                planned_connections=[],
                gaps=[],
                unqualified=[],
                uncovered=[],
                **(plan or {}),
            )
        )
    )
    run = dict(
        start=day, state="finished", writes=0, errors=[], scope="full", **(meta or {})
    )
    (folder / "run.json").write_text(json.dumps(run))
    (folder / "measure.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    return run


class RFEvidenceTests(unittest.TestCase):
    def test_cards_group_only_identical_sections_and_matching_frequencies(self):
        jobs = [job(ep, "checkpoint") for ep in ("A:2", "B:2", "C:2")]
        shared = ["Contact S:1 → S:A"]
        cases = [
            dict(
                j,
                frequency=FREQUENCY,
                swr=3,
                repeat=3,
                controls=[],
                narrowed=True,
                suspects=shared.copy(),
            )
            for j in jobs[:2]
        ]
        cases.append(dict(cases[0], frequency=FREQUENCY + 1))
        previous = dict(
            isolation=[
                dict(
                    jobs[2],
                    frequency=FREQUENCY,
                    swr=3,
                    repeat=3,
                    controls=[],
                    narrowed=True,
                    suspects=["Termination C:2"],
                )
            ]
        )
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work) / "test"
            meta = archive(
                folder,
                jobs,
                [row(jobs[2], 1.2)],
                plan=dict(coverage_targets=[]),
                meta=dict(covered=[], unchecked=[], isolation=cases),
            )
            # The passing route uses a different switch, so it cannot clear S.
            plan = json.loads((folder / "plan.json").read_text())
            j = plan["jobs"][2]
            j["path"] = ["VNA-RE:A", "T:1", "T:A", "C:2"]
            previous["isolation"][0]["path"] = j["path"]
            (folder / "plan.json").write_text(json.dumps(plan))
            (folder / "measure.jsonl").write_text(json.dumps(row(j, 1.2)))
            summary = summarize(folder, meta, {}, previous)
            cards = [g["card"] for g in summary["issues"] if "card" in g]
            self.assertEqual(len(cards), 2)
            card = next(c for c in cards if c["frequency"] == FREQUENCY)
            self.assertEqual(card["endpoints"], ["A:2", "B:2"])
            self.assertIn("S", card["devices"])
            self.assertEqual(card["strength"], "Isolated to one component")
            self.assertIn("1.200", summary["later_passes"][0]["card"]["later"])
            previous["isolation"][0]["frequency"] += 1
            self.assertFalse(summarize(folder, meta, {}, previous)["later_passes"])

    def test_in_limit_crossing_refutes_residual_on_same_frequency(self):
        suspect, control = job("A:1", "checkpoint"), job("LOAD-2KA:1", "reference")
        shared = sorted(components(suspect) & components(control))
        case = dict(
            endpoint="A:1",
            band="B20",
            path=suspect["path"],
            frequency=FREQUENCY,
            swr=2,
            repeat=2.1,
            controls=[],
            suspects=shared,
            narrowed=True,
        )
        measured = [row(control, 1.1)]
        plan = dict(jobs=[suspect, control])
        for reading in (row(control, 1.1, FREQUENCY + 1), row(control, 2)):
            reconcile_cases([case], plan, [reading], 1.5)
            self.assertEqual(case["suspects"], shared)
        reconcile_cases([case], plan, measured, 1.5)
        self.assertEqual(case["status"], "inconclusive")
        self.assertEqual(case["suspects"], [])
        self.assertEqual(case["original_suspects"], shared)
        self.assertFalse(case["narrowed"])
        self.assertEqual(case["conflicts"][0]["path"], control["path"])
        self.assertEqual(case["conflicts"][0]["components"], shared)
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work) / "run"
            meta = archive(
                folder,
                [control],
                measured,
                plan=dict(coverage_targets=[]),
                meta=dict(covered=[], unchecked=[], isolation=[case]),
            )
            make_report(folder)
            self.assertIn(
                "Inconclusive attribution", (folder / "report.html").read_text()
            )
            self.assertIn("In-limit crossing", str(summarize(folder, meta, {})))

    def test_isolation_propagates_unavailable_analyzer(self):
        suspect, control = job("C:1", "checkpoint"), job("LOAD-2KA:1", "reference")
        station = Mock()
        station.switching_cost.return_value = (1, 1)
        station.read.side_effect = AcquisitionError("No current data")
        with self.assertRaises(AcquisitionError):
            isolate_route(
                station,
                suspect,
                dict(f=FREQUENCY, SWR=2.1, repeat_swr=2.1),
                [control],
                {},
                1.5,
            )

    def test_weekly_history_uses_the_clearing_repeat(self):
        load = job("LOAD-2KA:1", "reference")
        first = row(load, 2.7, load_check=dict(confirmed=False, repeat=row(load, 1.1)))
        self.assertIsNone(representative(dict(first, load_check=dict(confirmed=None))))
        self.assertIsNone(representative(dict(first, weekly=dict(status="review"))))
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            for week in range(8):
                day = str(date(2025, 1, 6) + timedelta(weeks=week))
                archive(root / day, [load], [first], day=day)
            result = weekly_medians(root, "2025-03-10")
            self.assertAlmostEqual(result[key(load)][FREQUENCY], 1.1)

    def test_failed_load_repeat_and_confirmed_lower_point(self):
        route = job("LOAD-2KA:1", "reference", [FREQUENCY, FREQUENCY + 1])
        rows = [
            row(route, 3.2, load_check=dict(confirmed=None)),
            row(
                route,
                2.1,
                FREQUENCY + 1,
                load_check=dict(confirmed=True, repeat=row(route, 2.11, FREQUENCY + 1)),
            ),
        ]
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work) / "run"
            meta = archive(folder, [route], rows)
            summary = make_report(folder)
            self.assertEqual(
                [(i["frequency"], i["status"]) for i in summary["findings"]],
                [(FREQUENCY, "inconclusive"), (FREQUENCY + 1, "confirmed")],
            )
            self.assertEqual(summary["rf_alert_tests"], 1)
            followup = json.loads((folder / "followup-plan.json").read_text())
            self.assertEqual(followup["jobs"][0]["frequencies"], [FREQUENCY + 1])
            issues = summarize(folder, dict(meta, rf_review=summary), {})["issues"]
            self.assertIn("Inconclusive load", str(issues))
            self.assertIn("Confirmed load", str(issues))

    def test_baseline_and_impedance_findings_share_status_with_overview(self):
        antenna = job("ANT:1", "antenna")
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            previous = root / "previous"
            archive(previous, [antenna], [row(antenna, 1.1)], day="2026-01-01")
            folder = root / "current"
            reading = row(antenna, 1.7)
            repeated = row(antenna, 1.71)
            reading["rf_checks"] = [
                dict(
                    metric="swr_change",
                    reference="accepted",
                    healthy=1.1,
                    original=1.7,
                    threshold=0.3,
                    status="confirmed",
                    repeat=repeated,
                ),
                dict(
                    metric="reflection",
                    center=[0, 0],
                    original=0.08,
                    threshold=0.05,
                    status="inconclusive",
                ),
            ]
            meta = archive(folder, [antenna], [reading])
            summary = make_report(folder, previous)
            self.assertEqual(
                [(i["criterion"], i["status"]) for i in summary["findings"]],
                [("accepted", "confirmed"), ("reflection", "inconclusive")],
            )
            issues = summarize(folder, dict(meta, rf_review=summary), {})["issues"]
            self.assertIn("Confirmed SWR change vs accepted baseline", str(issues))
            self.assertIn("Inconclusive complex reflection", str(issues))

    def test_truncated_tail_preserves_earlier_points_and_warns(self):
        route = job("A1-80:1", "antenna", [3_501_000])
        route["band"] = "B80"
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work) / "run"
            sample = row(
                route,
                1.12,
                3_501_000,
                confirmation_basis="assumed from A1-80 sink selection",
            )
            meta = archive(folder, [route], [sample])
            with (folder / "measure.jsonl").open("ab") as out:
                out.write(b'{"truncated":"\xe2')
            self.assertEqual(records(folder)[key(route)], [sample])
            self.assertIn(
                "Measurement archive damaged", str(summarize(folder, meta, {}))
            )
            make_report(folder)
            html = (folder / "report.html").read_text()
            self.assertIn("Archive damage", html)
            self.assertIn(sample["confirmation_basis"], html)

    def test_moved_origin_and_terminated_control_replay(self):
        route = job("ANT:1", "antenna")
        control = job("LOAD-2KA:1", "reference")
        trigger = dict(
            metric="swr_change",
            reference="accepted",
            original=2.1,
            threshold=0.3,
            healthy=1.1,
            f=FREQUENCY,
        )
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            origin = root / "daily" / "old-id"
            archive(origin, [route], [row(route, 2.1)], day="2026-01-01")
            for label, control_swr, region in [
                ("low", 1.11, "Endpoint ANT:1"),
                ("high", 1.65, "Contact S:1 → S:A"),
            ]:
                folder = root / "diagnostics" / label
                contrast = dict(
                    control, healthy=None if label == "low" else {"SWR": 1.40}
                )
                target = dict(
                    route,
                    triggers=[trigger],
                    cases=[dict(f=FREQUENCY, controls=[contrast])],
                )
                archive(
                    folder,
                    [target, control],
                    [row(target, 2.2), row(control, control_swr)],
                    plan=dict(
                        purpose="diagnostic", original_run="/former/daily/old-id"
                    ),
                )
                make_report(folder)
                html = (folder / "report.html").read_text()
                self.assertIn("original SWR 2.10, now 2.20", html)
                region_text = html.split(
                    "possible region assuming one persistent SWR-visible fault: "
                )[1].split("</li>")[0]
                self.assertIn(region, region_text)
                self.assertNotIn("no comparable control", region_text)

    def test_multi_frequency_reconciliations_preserve_unexplained_terminations(self):
        # The two observed case distributions exercise both singleton and grouped suspects.
        for total, contradicted, singleton in [(46, 31, True), (45, 37, False)]:
            plan = dict(jobs=[])
            rows, cases = [], []
            bands = [("B10", 28_850_000), ("B20", 14_175_000), ("B160", 1_900_000)]
            for band, frequency in bands:
                control = dict(job("LOAD-2KA:1", "reference", [frequency]), band=band)
                plan["jobs"].append(control)
                rows.append(row(control, 1.1, frequency))
            for i in range(total):
                band, frequency = bands[i % len(bands)]
                original = dict(job(f"C{i}:1", "checkpoint", [frequency]), band=band)
                control = plan["jobs"][i % len(bands)]
                shared = sorted(components(original) & components(control))
                residual = shared[:1] if singleton else shared
                if i >= contradicted:
                    residual = residual + [f'Termination {original["endpoint"]}']
                cases.append(
                    dict(
                        original,
                        frequency=frequency,
                        narrowed=True,
                        swr=2,
                        repeat=2.1,
                        suspects=residual,
                        controls=[],
                    )
                )
            reconcile_cases(cases, plan, rows, 1.5)
            self.assertEqual(
                sum(c["status"] == "inconclusive" for c in cases), contradicted
            )
            self.assertTrue(
                all(
                    c["suspects"] == [f'Termination {c["endpoint"]}']
                    for c in cases[contradicted:]
                )
            )

    def test_damaged_history_skipped_and_missing_origin_disclosed(self):
        from daily_report import station_history

        route = job("ANT:1", "antenna")
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            for name in ("valid", "bad-record", "bad-plan"):
                archive(root / name, [route], [row(route, 1.1)])
            with (root / "bad-record" / "measure.jsonl").open("a") as out:
                out.write("broken\n" + json.dumps(row(route, 1.3)) + "\n")
            (root / "bad-plan" / "plan.json").write_text('{"jobs":')
            warnings = []
            result = station_history(root, warnings=warnings)
            self.assertEqual(result[key(route)]["2026-02-01"][FREQUENCY]["SWR"], 1.1)
            self.assertTrue(
                any("invalid JSON" in w and "bad-record" in w for w in warnings)
            )
            self.assertTrue(any("bad-plan" in w for w in warnings))
            diag = root / "diagnostic"
            archive(
                diag,
                [route],
                [row(route, 1.2)],
                day="2026-02-02",
                plan=dict(purpose="diagnostic", original_run_id="missing"),
            )
            make_report(diag)
            self.assertIn(
                "Diagnostic origin unavailable", (diag / "report.html").read_text()
            )

    def test_accepted_baseline_uses_archived_limit_and_revalidates_repeats(self):
        from daily_report import accepted_baseline

        load = job("LOAD-2KA:1", "reference")
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work) / "baseline"
            meta = archive(
                folder, [load], [row(load, 1.65)], meta=dict(reference_limit=1.8)
            )
            self.assertEqual(
                accepted_baseline(folder, "2026-02-02", 1.5)[key(load)][FREQUENCY][
                    "SWR"
                ],
                1.65,
            )
            (folder / "run.json").write_text(
                json.dumps(dict(meta, completeness="partial"))
            )
            with self.assertRaises(ValueError):
                accepted_baseline(folder, "2026-02-02", 1.5)
            today = Path(work) / "today"
            sample = row(
                load,
                1.9,
                load_check=dict(limit=1.5, confirmed=True, repeat=row(load, 1.6)),
            )
            archive(today, [load], [sample])
            self.assertEqual(
                make_report(today, limit=1.7)["findings"][0]["status"], "cleared"
            )

    def test_selected_denominator_and_band_connection_counts(self):
        route = job("ANT:1", "antenna")
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work) / "run"
            meta = archive(
                folder,
                [route],
                [row(route, 1.1)],
                plan=dict(
                    station_required_count=2,
                    reachable_connections=["S:1-A", "T:1-A"],
                    scheduled_band_connections=[],
                    reachable_band_connections=["B20 T:1-A"],
                    lost_measurements=[["LOAD-2KA:1", "B20"]],
                ),
            )
            make_report(folder)
            html = (folder / "report.html").read_text()
            self.assertIn("1 primary tests selected", html)
            self.assertIn("full station plan requires 2", html)
            self.assertIn("0 scheduled connections exercised", html)
            self.assertIn(
                "Previously reachable measurements missing",
                str(summarize(folder, meta, {})),
            )
