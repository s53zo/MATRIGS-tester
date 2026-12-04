import fcntl
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import daily
import manual_web as web
from daily_report import weekly_medians


class ManualTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.job = dict(
            kind="antenna",
            endpoint="A1-80:1",
            band="B80",
            path=["VNA-RE:A", "AB-B3-VNA:2", "AB-B3-VNA:A", "A1-80:1"],
            frequencies=[3501000],
        )
        self.app = web.Measurements(
            dict(jobs=[self.job], devices={"A1-80": {"type": "ANTENNA"}}),
            self.root,
            "localhost",
            4883,
        )
        self.rid = web.route_id(self.job)
        self.body = dict(
            id="a" * 32, route=self.rid, start=3501000, stop=3799000, points=50
        )

    def test_allowed_points_and_server_side_validation(self):
        self.assertEqual(len(web.frequencies(self.job, self.body)), 36)
        for changes in [
            dict(start=3600000, stop=3600000, points=1),
            dict(points=True),
            dict(points=0),
            dict(start=350000, stop=350000, points=1),
            dict(points=1002),
        ]:
            with self.assertRaises(ValueError):
                web.frequencies(self.job, {**self.body, **changes})
        self.assertEqual(set(self.app.catalog()["devices"]), {"A1-80"})

    def test_manual_terminated_input_is_a_single_14100_khz_spot(self):
        j = dict(
            self.job,
            kind="checkpoint",
            endpoint="S:1",
            band="B20",
            path=["VNA-RE:A", "S:1"],
        )
        app = web.Measurements(
            dict(jobs=[j], devices={"S": {"type": "2x1"}}), self.root, "", 0
        )
        route = app.catalog()["routes"][web.route_id(j)]
        self.assertEqual(route["default"], 14_100_000)
        self.assertEqual(tuple(route["limits"]), (14_100_000, 14_100_000))
        self.assertEqual(
            web.frequencies(j, dict(start=14100000, stop=14100000, points=1)),
            [14100000],
        )
        for stop, count in [(14175000, 2), (14100000, 2)]:
            with self.assertRaisesRegex(ValueError, "14100 kHz"):
                web.frequencies(j, dict(start=14100000, stop=stop, points=count))
        with self.assertRaisesRegex(ValueError, "14100 kHz"):
            web.frequencies(j, dict(start=14175000, stop=14175000, points=1))

    def test_switch_inputs_have_independent_readings_and_status(self):
        jobs = [
            dict(
                kind="checkpoint",
                endpoint=ep,
                band="B20",
                path=["VNA-RE:A", ep],
                frequencies=[14100000],
            )
            for ep in ("S:1", "S:2")
        ]
        app = web.Measurements(
            dict(jobs=jobs, devices={"S": {"type": "2x1"}}), self.root, "", 0
        )
        run = app.history / "run"
        run.mkdir(parents=True)
        ts = "2026-01-01T10:00:00Z"
        web.save(
            run / "run.json",
            dict(
                state="finished",
                scope="full",
                start=ts,
                covered=["S"],
                unchecked=[],
                pending_measurements=[["S:2", "B20"]],
            ),
        )
        row = dict(
            jobs[0],
            path=" -> ".join(jobs[0]["path"]),
            ts=ts,
            f=14100000,
            SWR=1.1,
            R=50,
            X=0,
        )
        (run / "measure.jsonl").write_text(json.dumps(row))
        devices = app.catalog()["devices"]
        self.assertEqual(devices["S"]["inputs"], ["S:1", "S:2"])
        for j in jobs:
            self.assertEqual(
                [c["id"] for c in devices[j["endpoint"]]["routes"]], [web.route_id(j)]
            )
        self.assertEqual(devices["S:1"]["color"], "green")
        self.assertEqual(devices["S:1"]["last_measured"], ts)
        self.assertEqual(devices["S:2"]["color"], "orange")
        self.assertIsNone(devices["S:2"]["last_measured"])

    def test_catalog_exposes_configured_antenna_bands_even_without_a_route(self):
        bands = ["B20", "B15", "B10"]
        self.app.plan["devices"]["SPARE"] = dict(type="ANTENNA", bands=bands)
        self.app.plan["no_vna_route"] = ["SPARE"]
        device = self.app.catalog()["devices"]["SPARE"]
        self.assertEqual(device["bands"], bands)
        self.assertEqual(device["routes"], [])

    def test_lock_idempotence_and_interruption(self):
        with patch.object(web, "STATION_LOCK", self.root / "lock"), patch.object(
            web.subprocess, "Popen"
        ) as launch:
            with web.STATION_LOCK.open("a") as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                with self.assertRaises(BlockingIOError):
                    self.app.start(self.body)
                self.assertEqual(list(self.app.manual.iterdir()), [])
            token = self.app.start(self.body)
            self.assertEqual(self.app.start(self.body), token)
            with self.assertRaises(ValueError):
                self.app.start({**self.body, "points": 25})
            self.assertEqual(launch.call_count, 1)
            self.assertEqual(self.app.status(token)["state"], "failed")

    def test_weekly_median_and_repeat(self):
        from datetime import date, timedelta

        for i in range(9):
            directory = self.root / str(i)
            directory.mkdir()
            ts = (date(2025, 1, 6) + timedelta(days=i * 7)).isoformat() + "T10:00:00Z"
            row = dict(
                endpoint="A1-80:1",
                band="B80",
                path=" -> ".join(self.job["path"]),
                f=3501000,
                R=50,
                X=0,
                SWR=1 + i * 0.1,
                ts=ts,
            )
            (directory / "measure.jsonl").write_text(json.dumps(row) + "\n")
            web.save(directory / "plan.json", dict(jobs=[self.job]))
            web.save(directory / "run.json", dict(state="finished", start=ts))
        history = weekly_medians(self.root, "2025-03-10T00:00:00Z")
        ref = history[web.key(self.job)][3501000]
        self.assertAlmostEqual(ref, 1.45)
        station = Mock()
        station.read.return_value = dict(f=3501000, SWR=2, R=50, X=0)
        point = dict(f=3501000, SWR=1.2 * ref)
        daily.check_weekly_reading(station, self.job, point, ref)
        station.read.assert_not_called()
        point["SWR"] = 2.1
        daily.check_weekly_reading(station, self.job, point, ref)
        self.assertEqual(point["weekly"]["status"], "review")

    def test_full_request_starts_discovery_and_uses_weekly_archive(self):
        body = {"id": "c" * 32}
        with patch.object(web, "STATION_LOCK", self.root / "lock"), patch.object(
            web.subprocess, "Popen"
        ) as launch:
            with self.assertRaises(ValueError):
                self.app.start_full(dict(body, route=self.rid))
            token = self.app.start_full(body)
            self.assertEqual(self.app.start_full(body), token)
            launch.assert_called_once()
            receipt = self.app.checks / token
            self.assertEqual(
                web.read_json(receipt / "manual-plan.json"), {"diagram": None}
            )
            self.assertEqual(
                web.read_json(receipt / "request.json")["unit"], "planning"
            )
            with patch.object(
                web, "execute", return_value=False
            ) as execute, patch.object(web.signal, "signal"):
                web.worker(receipt, "127.0.0.1", 1)
            args, plan, parent = execute.call_args.args
            self.assertIsNone(args.endpoint)
            self.assertEqual(args.settle_ms, 50)
            self.assertEqual(parent, self.app.history)
            self.assertEqual(plan, {"diagram": None})
            self.assertEqual(
                execute.call_args.kwargs["catalog_path"], self.root / "daily-plan.json"
            )
            self.assertEqual(
                execute.call_args.kwargs["run_name"],
                web.read_json(receipt / "request.json")["archive"],
            )

    def test_server_picks_up_topology_changes_and_retries_a_retired_manual_route(self):
        cache = web.StationCatalog(self.root, "localhost", 4883)
        self.assertEqual(cache.current().routes, {})
        web.save(cache.file, self.app.plan)
        initial = cache.current()
        with patch.object(web, "STATION_LOCK", self.root / "lock"), patch.object(
            web.subprocess, "Popen"
        ) as launch:
            token = initial.start(self.body)
            web.save(cache.file, {"devices": {}, "jobs": []})
            current = cache.current()
            self.assertIn(self.rid, initial.routes)
            self.assertNotIn(self.rid, current.routes)
            self.assertNotEqual(initial.catalog_version, current.catalog_version)
            self.assertEqual(current.start(self.body), token)
            launch.assert_called_once()
            self.assertEqual(current.start_full({"id": "b" * 32}), "b" * 32)

    def test_worker_requires_both_locks_and_terminal_receipt_is_immutable(self):

        with patch.object(
            web, "STATION_LOCK", self.root / "station.lock"
        ), patch.object(web.subprocess, "Popen") as launch, patch.object(
            web, "execute", return_value=False
        ) as execute:
            receipt = self.app.manual / self.app.start(self.body)
            self.assertIn("--lock-fds", launch.call_args.args[0])
            with web.STATION_LOCK.open("a") as station, (receipt / "worker.lock").open(
                "a"
            ) as marker:
                web.take_lock(station)
                with self.assertRaises(BlockingIOError):
                    web.worker(receipt, "", 0)
                self.assertFalse((receipt / "outcome.json").exists())
                with self.assertRaises(ValueError):
                    web.worker(receipt, "", 0, (marker.fileno(), station.fileno()))
                fcntl.flock(station, fcntl.LOCK_UN)
                web.take_lock(marker)
                with self.assertRaises(BlockingIOError):
                    web.worker(receipt, "", 0)
                execute.assert_not_called()
                web.take_lock(station)

                def check_ownership(*args, **kwargs):
                    self.assertTrue(web.is_locked(web.STATION_LOCK))
                    self.assertTrue(web.is_locked(receipt / "worker.lock"))
                    return False

                execute.side_effect = check_ownership
                web.worker(receipt, "", 0, (station.fileno(), marker.fileno()))
            outcome = receipt / "outcome.json"
            original = (outcome.read_bytes(), outcome.stat().st_ino)
            web.worker(receipt, "", 0)
            execute.assert_called_once()
            self.assertEqual((outcome.read_bytes(), outcome.stat().st_ino), original)

    def test_partial_sweep_cannot_replace_complete_operating_window_curve(self):
        grid = [3501000, 3600000, 3661000, 3799000]
        for day in (1, 2):
            folder = self.app.history / str(day)
            folder.mkdir(parents=True)
            ts = f"2026-01-0{day}T12:00:00Z"
            web.save(folder / "run.json", dict(start=ts, state="finished"))
            web.save(
                folder / "plan.json", dict(jobs=[dict(self.job, frequencies=grid)])
            )
            base = dict(
                endpoint=self.job["endpoint"],
                band="B80",
                path=" -> ".join(self.job["path"]),
                ts=ts,
            )
            rows = [dict(base, f=f, R=50, X=0, SWR=1 + day / 10) for f in grid]
            if day == 2:
                rows[-1] = dict(base, f=grid[-1], error="Analyzer timeout")
            (folder / "measure.jsonl").write_text("\n".join(map(json.dumps, rows)))
        data = self.app.antenna_history("A1-80")
        series = data["bands"]["B80"]
        self.assertEqual(
            [r["f"] for r in series["readings"]], [grid[0], grid[2], grid[3]]
        )
        self.assertEqual(series["ts"], "2026-01-01T12:00:00Z")
        self.assertEqual(list(series["partial"]["missing"]), [grid[-1]])
        self.assertEqual(series["partial"]["ts"], data["latest"]["ts"])
        self.assertEqual(series["partial"]["error"], "Analyzer timeout")

    def test_interrupted_jsonl_tail_preserves_overview_and_measure_all(self):
        run = self.app.history / "interrupted"
        run.mkdir(parents=True)
        stamp = "2026-01-01T10:00:00Z"
        web.save(run / "run.json", dict(start=stamp, state="interrupted", scope="full"))
        web.save(run / "plan.json", dict(jobs=[self.job]))
        row = dict(
            endpoint=self.job["endpoint"],
            band="B80",
            path=" -> ".join(self.job["path"]),
            f=3501000,
            SWR=1.2,
            R=50,
            X=0,
            ts=stamp,
        )
        (run / "measure.jsonl").write_text(json.dumps(row) + '\n{"endpoint":')
        with patch.object(
            web, "STATION_LOCK", self.root / "station.lock"
        ), patch.object(web.subprocess, "Popen") as start:
            overview = self.app.overview()
            self.assertFalse(overview["busy"])
            self.assertEqual(overview["last"]["measured"], 1)
            self.assertIn("truncated", json.dumps(overview["last"]["issues"]))
            token = "b" * 32
            self.assertEqual(self.app.start_full({"id": token}), token)
            start.assert_called_once()

    def test_matrix_uses_archived_rf_finding_and_manual_revision(self):
        folder = self.app.history / "archived"
        folder.mkdir(parents=True)
        row = dict(
            endpoint=self.job["endpoint"],
            band="B80",
            path=" -> ".join(self.job["path"]),
            f=3501000,
            R=50,
            X=0,
            SWR=1.70,
        )
        (folder / "measure.jsonl").write_text(json.dumps(row))
        web.save(folder / "plan.json", dict(jobs=[self.job]))
        for verdict in ("confirmed", "inconclusive", "cleared"):
            finding = dict(
                endpoint=row["endpoint"],
                band="B80",
                path=self.job["path"],
                frequency=row["f"],
                criterion="accepted",
                status=verdict,
            )
            web.save(
                folder / "run.json",
                dict(
                    state="finished",
                    start="2026-01-01",
                    scope="full",
                    rf_review=dict(findings=[finding]),
                ),
            )
            output = self.app.catalog()
            device = output["devices"]["A1-80"]
            if verdict != "cleared":
                self.assertEqual(device["color"], "orange")
                self.assertIn(verdict.capitalize(), device["status"])
                self.assertIn("accepted baseline", device["status"])
            else:
                self.assertEqual(device["color"], "green")
        receipt = self.app.manual / ("1" * 32)
        receipt.mkdir()
        web.save(receipt / "outcome.json", {"error": None})
        self.assertNotEqual(
            self.app.measurement_revision(), output["measurement_revision"]
        )

    def test_weekly_trend_uses_cleared_repeats(self):
        from datetime import date, timedelta

        job = dict(
            kind="reference",
            endpoint="LOAD-2KA:1",
            path=["VNA-RE:A", "LOAD-2KA:1"],
            band="B20",
            frequencies=[14100000],
        )
        app = web.Measurements(
            dict(jobs=[job], devices={"LOAD-2KA": {"type": "LOAD"}}), self.root, "", 0
        )
        for i in range(8):
            folder = app.history / str(i)
            folder.mkdir(parents=True)
            ts = (date(2026, 1, 1) + timedelta(weeks=i)).isoformat() + "T12:00:00Z"
            web.save(folder / "run.json", dict(start=ts, state="finished"))
            web.save(folder / "plan.json", dict(jobs=[job]))
            point = dict(
                endpoint=job["endpoint"],
                path=" -> ".join(job["path"]),
                band="B20",
                f=14100000,
                SWR=2.7,
                R=50,
                X=0,
                ts=ts,
            )
            point["load_check"] = dict(confirmed=False, repeat=dict(point, SWR=1.1))
            (folder / "measure.jsonl").write_text(json.dumps(point))
        self.assertEqual(
            [r["SWR"] for r in app.trend(web.route_id(job), 14100000)], [1.1] * 8
        )

    def test_legacy_load_alert_reports_the_evidence_available_for_its_repeat(self):
        job = dict(
            kind="reference",
            endpoint="LOAD-2KA:1",
            path=["VNA-RE:A", "LOAD-2KA:1"],
            band="B20",
            frequencies=[14100000],
        )
        app = web.Measurements(
            dict(jobs=[job], devices={"LOAD-2KA": {"type": "LOAD"}}), self.root, "", 0
        )
        folder = app.history / "legacy"
        folder.mkdir(parents=True)
        web.save(
            folder / "run.json",
            dict(
                start="2026-01-01",
                state="finished",
                scope="full",
                covered=["LOAD-2KA"],
                unchecked=[],
                flagged_routes=[web.key(job)],
            ),
        )
        web.save(folder / "plan.json", dict(jobs=[job]))
        row = dict(
            endpoint=job["endpoint"],
            band=job["band"],
            f=14100000,
            path=" -> ".join(job["path"]),
            SWR=2.1,
            R=50,
            X=0,
            ts="2026-01-01T10:00:00Z",
        )
        for repeat, expected in (
            (None, "Inconclusive"),
            (2.1, "Confirmed"),
            (1.1, "Measured"),
        ):
            if repeat is not None:
                row["load_check"] = dict(
                    confirmed=repeat > 1.5,
                    repeat=dict(f=row["f"], SWR=repeat, R=50, X=0),
                )
            (folder / "measure.jsonl").write_text(json.dumps(row))
            device = app.catalog()["devices"]["LOAD-2KA"]
            self.assertTrue(device["status"].startswith(expected), device)
            self.assertEqual(
                device["color"], "green" if expected == "Measured" else "orange"
            )

    def test_overview_groups_offline_and_skipped_routes_and_preserves_full_check(self):
        jobs = [
            dict(self.job, path=["VNA-RE:A", f"X:{i}", "A1-80:1"]) for i in range(3)
        ]
        folder = self.app.history / "initial"
        folder.mkdir(parents=True)
        meta = dict(state="finished", start="2026-01-01T10:00:00Z", selected=3)
        web.save(folder / "run.json", meta)
        web.save(folder / "plan.json", dict(jobs=jobs))
        rows = [
            dict(
                f=None,
                error=msg,
                path=" -> ".join(j["path"]),
                endpoint=j["endpoint"],
                band=j["band"],
            )
            for j, msg in zip(
                jobs, ["AMP-A reported MODE OFFLINE"] * 2 + ["AMP-B in use by RTX-A1"]
            )
        ]
        (folder / "measure.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows)
        )
        for purpose in ("manual", "diagnostic", "selected"):
            later = self.app.history / purpose
            later.mkdir()
            web.save(later / "run.json", dict(meta, start="2026-01-02", scope=purpose))
        with patch.object(web, "STATION_LOCK", self.root / "lock"):
            summary = self.app.overview()["last"]
        self.assertEqual(summary["id"], "initial")
        self.assertEqual(summary["measured"], 0)
        self.assertEqual(
            [(i["category"], len(i["evidence"])) for i in summary["issues"]],
            [("offline", 2), ("busy", 1)],
        )

    def test_overview_only_clears_after_an_assessed_run(self):
        folder = self.app.history / "run"
        folder.mkdir(parents=True)
        web.save(
            folder / "run.json", dict(state="finished", start="2026-01-01", selected=1)
        )
        web.save(folder / "plan.json", dict(jobs=[self.job]))

        def summarize():
            return web.summarize(
                folder, web.read_json(folder / "run.json"), self.app.routes
            )

        self.assertTrue(summarize()["issues"])
        row = dict(
            f=3501000,
            path=" -> ".join(self.job["path"]),
            endpoint="A1-80:1",
            band="B80",
            SWR=1.1,
            R=50,
            X=0,
        )
        (folder / "measure.jsonl").write_text(json.dumps(row) + "\n")
        self.assertEqual(summarize()["issues"], [])
        row["weekly"] = dict(status="review", median=1.5, repeat=dict(SWR=1.1))
        (folder / "measure.jsonl").write_text(json.dumps(row) + "\n")
        finding = summarize()["issues"][0]
        self.assertEqual(finding["category"], "weekly")
        self.assertEqual(finding["evidence"][0]["frequency"], 3501000)

    def test_previous_value_across_manual_frequencies(self):
        for i, (f, swr) in enumerate([(3501000, 1.1), (3502000, 1.2), (3501000, 1.3)]):
            folder = self.app.manual / (str(i) * 32)
            (folder / "run").mkdir(parents=True)
            ts = f"2026-01-0{i+1}T00:00:00Z"
            web.save(
                folder / "request.json",
                {**self.body, "created": ts, "start": f, "stop": f, "points": 1},
            )
            web.save(folder / "outcome.json", dict(error=None))
            row = dict(
                ts=ts,
                f=f,
                SWR=swr,
                R=50,
                X=0,
                endpoint="A1-80:1",
                band="B80",
                path=" -> ".join(self.job["path"]),
            )
            (folder / "run" / "measure.jsonl").write_text(json.dumps(row) + "\n")
        prior = self.app.prior(self.rid, "2" * 32)
        self.assertEqual([r["SWR"] for r in prior["readings"]], [1.1])
        plot = self.app.prior(self.rid)
        self.assertEqual([r["SWR"] for r in plot["readings"]], [1.3])
        self.assertEqual([[r["SWR"] for r in s] for s in plot["previous"]], [[1.1]])
        self.assertEqual(self.app.catalog()["devices"]["A1-80"]["last_measured"], ts)

    def test_multiband_hover_selects_sweeps_across_routes_and_keeps_spot_fallback(self):
        bands = ["B20", "B15", "B10", "B40"]
        end = "BEAM:1"
        path = ["VNA-RE:A", end]
        detour = ["VNA-RE:A", "AB:A", "AB:1", end]
        jobs = [
            dict(self.job, endpoint=end, band=band, path=path, alternatives=[detour])
            for band in bands
        ]
        app = web.Measurements(
            dict(jobs=jobs, devices={"BEAM": dict(type="ANTENNA", bands=bands)}),
            self.root,
            "localhost",
            4883,
        )

        def record(day, band, path, frequencies):
            folder = app.history / str(day)
            folder.mkdir(parents=True)
            ts = f"2026-01-{day:02d}T12:00:00Z"
            web.save(folder / "run.json", dict(start=ts, state="finished"))
            rows = [
                dict(
                    endpoint=end,
                    band=band,
                    path=" -> ".join(path),
                    f=f,
                    R=50,
                    X=0,
                    SWR=1 + day / 10,
                    ts=ts,
                )
                for f in frequencies
            ]
            (folder / "measure.jsonl").write_text("\n".join(map(json.dumps, rows)))

        grid = [14_000_000, 14_350_000]
        record(1, "B20", detour, grid)
        record(2, "B20", path, grid)
        record(3, "B20", detour, grid)
        record(4, "B15", path, [21_100_000])
        record(5, "B10", path, [28_000_000, 29_000_000])
        record(6, "B20", path, grid[:1])
        record(7, "B20", detour, grid[:1])
        data = app.antenna_history("BEAM")
        self.assertEqual(data["latest"]["SWR"], 1.7)
        self.assertEqual(set(data["bands"]), {"B20", "B15", "B10"})
        twenty = data["bands"]["B20"]
        self.assertEqual(app.routes[twenty["route"]]["path"], detour)
        self.assertEqual([p["SWR"] for p in twenty["readings"]], [1.3, 1.3])
        self.assertEqual(
            [[p["SWR"] for p in s] for s in twenty["previous"]], [[1.1, 1.1]]
        )
        self.assertEqual(
            [p["f"] for p in data["bands"]["B15"]["readings"]], [21_100_000]
        )

    def test_sweep_archive_keeps_isolation_spots_separate(self):
        folder = self.app.history / "run"
        folder.mkdir(parents=True)
        ts = "2026-01-03T11:00:00Z"
        row = dict(
            endpoint="A1-80:1",
            band="B80",
            path=" -> ".join(self.job["path"]),
            SWR=1.3,
            R=50,
            X=0,
            ts=ts,
            f=3501000,
        )
        (folder / "measure.jsonl").write_text(
            "\n".join(json.dumps(dict(row, f=f)) for f in [3799000, 3600000, 3501000])
        )
        control = dict(self.job, reading=dict(row, SWR=2, ts="2026-01-03T12:00:00Z"))
        web.save(
            folder / "run.json",
            dict(
                start=ts,
                state="finished",
                scope="full",
                isolation=[dict(band="B80", controls=[control])],
            ),
        )
        plot = self.app.prior(self.rid)
        self.assertEqual([r["SWR"] for r in plot["readings"]], [2])
        self.assertEqual([r["f"] for r in plot["previous"][0]], [3501000])
        later = self.app.manual / ("1" * 32)
        (later / "run").mkdir(parents=True)
        ts = "2026-01-04T11:00:00Z"
        web.save(later / "request.json", {**self.body, "created": ts})
        web.save(later / "outcome.json", dict(error=None))
        (later / "run" / "measure.jsonl").write_text(
            "\n".join(json.dumps(dict(row, ts=ts, f=f)) for f in [3799000, 3501000])
        )
        plot = self.app.prior(self.rid)
        self.assertEqual(plot["kind"], "Manual")
        self.assertEqual([r["f"] for r in plot["readings"]], [3501000, 3799000])
        self.assertEqual(
            [[r["f"] for r in s] for s in plot["previous"]],
            [[3501000], [3501000, 3799000]],
        )

    def test_matrix_marks_device_command_faults_and_shared_route_evidence(self):
        job = dict(self.job, path=["VNA-RE:A", "AMP-4:IN", "AMP-4:OUT", "A1-80:1"])
        devices = {
            "A1-80": {"type": "ANTENNA"},
            "AMP-4": {"type": "AMP"},
            "SPARE": {"type": "ANTENNA"},
        }
        app = web.Measurements(
            dict(jobs=[job], devices=devices, no_vna_route=["SPARE"]),
            self.root,
            "localhost",
            4883,
        )
        folder = app.history / "run"
        folder.mkdir(parents=True)
        meta = dict(
            state="finished",
            scope="full",
            start="2026-01-01",
            covered=["A1-80"],
            unchecked=["AMP-4"],
            flagged_routes=[web.key(job)],
        )
        web.save(folder / "run.json", meta)
        row = dict(
            endpoint=job["endpoint"],
            band=job["band"],
            path=" -> ".join(job["path"]),
            error="AMP-4 reported MODE OFFLINE",
            f=None,
        )
        (folder / "measure.jsonl").write_text(json.dumps(row))
        matrix = app.catalog()["devices"]
        self.assertEqual(
            (matrix["AMP-4"]["color"], matrix["AMP-4"]["status"]),
            ("gray", "Reported offline"),
        )
        self.assertEqual(matrix["A1-80"]["color"], "orange")
        self.assertEqual(matrix["SPARE"]["routes"], [])
        self.assertEqual(matrix["SPARE"]["color"], "orange")
        web.save(folder / "run.json", dict(meta, flagged_routes=[]))
        self.assertEqual(app.catalog()["devices"]["A1-80"]["color"], "orange")
        # A crossed route cannot give its intermediate amplifier an SWR of its own.
        row.pop("error")
        row.update(SWR=2, R=40, X=1, f=3501000, ts=meta["start"])
        (folder / "measure.jsonl").write_text(json.dumps(row))
        case = dict(
            endpoint="A1-80:1",
            band="B80",
            path=job["path"],
            narrowed=True,
            controls=[],
            suspects=["Contact AMP-4:IN → AMP-4:OUT", "Cable AMP-4:OUT → A1-80:1"],
        )
        web.save(folder / "run.json", dict(meta, isolation=[case]))
        amp = app.catalog()["devices"]["AMP-4"]
        self.assertEqual(
            (amp["role"], amp["color"], amp["last_measured"]),
            ("Passthrough", "green", None),
        )
        self.assertEqual(amp["last_route_reading"], meta["start"])
        case["suspects"].pop()
        web.save(folder / "run.json", dict(meta, isolation=[case]))
        self.assertEqual(app.catalog()["devices"]["AMP-4"]["color"], "red")

    def test_matrix_offline_reports_from_controls_and_run_summary(self):
        run = self.app.history / "run"
        run.mkdir(parents=True)
        meta = dict(
            state="finished",
            scope="full",
            start="2026-01-01",
            covered=[],
            unchecked=["A1-80"],
            flagged_routes=[],
        )
        reason = "A1-80 reported MODE OFFLINE"
        case = dict(endpoint="A1-80:1", narrowed=False, controls=[])
        for evidence in [
            dict(errors=["A1-80:1 B80: " + reason]),
            dict(isolation=[dict(case, unavailable={reason: "A1-80:1"})]),
            dict(isolation=[dict(case, controls=[dict(error=reason)])]),
        ]:
            with self.subTest(evidence=evidence):
                web.save(run / "run.json", dict(meta, **evidence))
                device = self.app.catalog()["devices"]["A1-80"]
                self.assertEqual(
                    (device["status"], device["color"]), ("Reported offline", "gray")
                )
        later = self.app.history / "later"
        later.mkdir()
        web.save(
            later / "run.json",
            dict(meta, start="2026-01-02", errors=["A1-80 in use by RTX-A1"]),
        )
        self.assertEqual(self.app.catalog()["devices"]["A1-80"]["color"], "orange")


if __name__ == "__main__":
    unittest.main()
