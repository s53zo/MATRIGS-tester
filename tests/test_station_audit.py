"""Offline station guards, graph search and full-run accounting."""

import fcntl
import json
import runpy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import networkx as nx

import daily
import daily_plan as planner
from tests import isolate_station_lock as setUpModule
from daily_report import key, records
from station_overview import summarize
from tests.test_legacy_audit import OfflineBus


def route(kind, endpoint, via=(), band="B20", frequencies=(14_175_000,)):
    return dict(
        kind=kind,
        endpoint=endpoint,
        band=band,
        path=[planner.SOURCE, *via, endpoint],
        frequencies=list(frequencies),
    )


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.bus = OfflineBus()
        self.devices = {
            uid: dict(type=kind, bands=["*"])
            for uid, kind in self.bus.device_types.items()
        }
        for uid, kind in (("LOAD-2KA", "LOAD"), ("A-P", "ANTENNA"), ("AMP-P", "AMP")):
            self.devices[uid] = dict(type=kind, bands=["*"])
            self.bus.status_cache[uid] = {"MODE": "NORMAL"}
        self.station = daily.Station(self.bus, self.devices, settle=0)
        self.args = SimpleNamespace(
            broker="",
            port=0,
            settle_ms=0,
            endpoint=None,
            baseline=None,
            reference_limit=1.5,
            reflection_floor=0.05,
            swr_delta=0.3,
            allow_fallback=False,
            order="staged",
        )
        self.load = route("reference", "LOAD-2KA:1", ["S:1", "S:A"])
        self.antenna = route("antenna", "A-P:1", ["AMP-P:IN", "AMP-P:OUT"])

    def manifest(self, jobs):
        return dict(
            devices=self.devices, jobs=jobs, gaps=[], unqualified=[], uncovered=[]
        )

    def test_hardware_entry_points_share_station_ownership(self):
        import measure_v11

        with daily.STATION_LOCK.open("a") as owner, patch.object(
            daily, "discover_catalog"
        ) as discovery:
            fcntl.flock(owner, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                daily.execute(self.args, {}, Path("."))
            discovery.assert_not_called()
        for filename in (
            "measure_v9.py",
            "measure_v10.py",
            "measure_v11-backup.py",
            "measure_v11.1.py",
        ):
            script = runpy.run_path(str(Path(__file__).resolve().parents[1] / filename))
            self.assertIs(script["run"], measure_v11.run)
            self.assertIs(script["main"], measure_v11.main)

    def test_read_requires_a_prepared_band_and_path(self):
        with self.assertRaisesRegex(daily.UnavailableDevice, "not been prepared"):
            self.station.read(self.antenna, 14_175_000)
        self.station.prepare(self.load)
        self.station.read(self.load, 14_175_000)
        self.station.restore_owned()
        with self.assertRaisesRegex(daily.UnavailableDevice, "not been prepared"):
            self.station.read(self.load, 14_175_000)

    def test_reflection_only_evidence_keeps_attribution_unresolved(self):
        row = dict(
            f=14_175_000,
            SWR=1.3,
            repeat_swr=1.3,
            rf_checks=[dict(metric="reflection", status="confirmed")],
        )
        case = daily.isolate_route(
            self.station, self.antenna, row, [self.load], {}, 1.5
        )
        daily.reconcile_cases([case], self.manifest([self.load, self.antenna]), [], 1.5)
        self.assertEqual(
            (case["status"], case["controls"], case["narrowed"]),
            ("unresolved", [], False),
        )
        self.assertFalse(self.bus.commands)

    def test_operator_takes_a1_between_points_and_during_settle(self):
        job = route(
            "antenna", "A1-80:1", band="B80", frequencies=[3_501_000, 3_661_000]
        )
        self.station.prepare(job)
        self.station.read(job, 3_501_000)
        count = len(self.bus.commands)

        def take_antenna(*args):
            self.bus.status_cache[daily.ROUTED] = {
                "A1-80": {"1-SINK": {"source": ["RTX-A1"]}}
            }

        with patch.object(self.station, "wait_for_relays", side_effect=take_antenna):
            with self.assertRaisesRegex(daily.UnavailableDevice, "RTX-A1"):
                self.station.read(job, 3_661_000)
        self.assertEqual(len(self.bus.commands), count)
        self.bus.client.publish.reset_mock()
        with self.assertRaisesRegex(daily.UnavailableDevice, "RTX-A1"):
            self.station.read(job, 3_661_000)
        self.bus.client.publish.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, "Restore failed"):
            self.station.restore_owned()
        self.assertEqual(len(self.bus.commands), count)
        self.assertEqual(self.station.owned, {"A1-80"})

    def test_passive_offline_or_retuned_source_invalidates_acquisition(self):
        self.station.prepare(self.antenna)

        def offline(f):
            self.bus.status_cache["AMP-P"]["MODE"] = "OFFLINE"
            return dict(f=f, SWR=1, R=50, X=0)

        with patch.object(
            self.station.analyzer, "measure", side_effect=offline
        ) as analyzer:
            with self.assertRaisesRegex(daily.UnavailableDevice, "AMP-P"):
                self.station.read(self.antenna, 14_175_000)
            self.assertEqual(analyzer.call_count, 1)
        self.bus.status_cache["AMP-P"]["MODE"] = "NORMAL"

        def retuned(f):
            self.bus.status_cache["VNA-RE"]["F"] = 1_900_000
            return dict(f=f, SWR=1, R=50, X=0)

        with patch.object(
            self.station.analyzer, "measure", side_effect=retuned
        ) as analyzer:
            with self.assertRaisesRegex(daily.AcquisitionError, "tuning changed"):
                self.station.read(self.antenna, 14_175_000)
            self.assertEqual(analyzer.call_count, 2)

    def test_persistent_source_fault_stops_on_first_path_and_restores(self):
        alternate = route("load-route", "LOAD-2KA:1")
        catalog = self.manifest([self.load, alternate, self.antenna])
        with TemporaryDirectory() as tmp, patch.object(
            daily, "discover_catalog", return_value=(catalog, {})
        ), patch.object(daily, "DailyBus", return_value=self.bus), patch(
            "daily.time.sleep"
        ), patch.object(
            daily.Analyzer, "measure", return_value=None
        ) as analyzer:
            self.assertTrue(daily.execute(self.args, {}, Path(tmp), run_name="failed"))
            meta = json.loads((Path(tmp) / "failed/run.json").read_text())
            self.assertEqual(meta["state"], "acquisition suspended")
            self.assertEqual(len(meta["pending_measurements"]), 2)
            self.assertEqual(
                (meta["completed"], meta["failed"], analyzer.call_count), (0, 1, 2)
            )
            self.assertEqual(self.bus.status_cache["S"]["MODE"], "NORMAL")
            self.assertEqual(
                sum(f == "MODE" and v == "TEST" for u, f, v in self.bus.commands), 1
            )
        self.station.prepare(self.load)
        sample = dict(f=14_175_000, SWR=1.1, R=50, X=1)
        with patch.object(
            self.station.analyzer, "measure", side_effect=[None, sample]
        ) as analyzer:
            self.assertEqual(self.station.read(self.load, 14_175_000), sample)
            self.assertEqual(analyzer.call_count, 2)

    def test_missing_reference_loss_and_empty_catalog(self):
        with TemporaryDirectory() as tmp, patch.object(
            daily, "DailyBus", return_value=self.bus
        ), patch("daily.time.sleep"):
            root = Path(tmp)
            cache = root / "daily-plan.json"
            expected = {
                "required_measurements": [["OB:1", "B15"], ["LOAD-2KA:1", "B20"]]
            }
            daily.save(cache, expected)
            with patch.object(
                daily,
                "discover_catalog",
                return_value=(self.manifest([self.antenna]), {}),
            ):
                self.assertTrue(
                    daily.execute(
                        self.args, {}, root, run_name="partial", catalog_path=cache
                    )
                )
            meta = json.loads((root / "partial/run.json").read_text())
            self.assertEqual(meta["completeness"], "partial")
            self.assertEqual(meta["pending_measurements"], [["LOAD-2KA:1", "B20"]])
            issues = summarize(root / "partial", meta, {})["issues"]
            self.assertTrue(any("reference outstanding" in i["title"] for i in issues))
            self.assertEqual(
                json.loads(cache.read_text())["lost_measurements"], [["OB:1", "B15"]]
            )
            previous = cache.read_bytes()
            with patch.object(
                daily, "discover_catalog", return_value=(self.manifest([]), {})
            ), self.assertRaisesRegex(ValueError, "no measurable VNA routes"):
                daily.measurement_plan(self.args, {}, root, cache)
            self.assertEqual(previous, cache.read_bytes())

    def test_persist_confirmation_before_repeat_and_baseline_finding(self):
        sample = dict(f=14_175_000, SWR=1.7, R=50, X=0)
        with patch.object(
            self.station, "read", side_effect=daily.AcquisitionError("timeout")
        ), self.assertRaises(daily.AcquisitionError):
            daily.check_coverage_point(
                self.station,
                self.load,
                sample,
                1.1,
                1.5,
                accepted=dict(SWR=1.1, R=50, X=0),
            )
        self.assertIsNone(sample["load_check"]["confirmed"])
        self.assertEqual(sample["weekly"]["status"], "repeat incomplete")
        self.assertEqual(sample["rf_checks"][0]["status"], "inconclusive")
        with TemporaryDirectory() as tmp, patch.object(
            daily, "DailyBus", return_value=self.bus
        ), patch("daily.time.sleep"):
            root = Path(tmp)
            catalog = self.manifest([self.load, self.antenna])
            baseline = root / "accepted"
            baseline.mkdir()
            daily.save(baseline / "plan.json", catalog)
            daily.save(
                baseline / "run.json",
                dict(state="finished", start="2025-01-01", errors=[]),
            )
            initial = dict(
                sample,
                endpoint=self.antenna["endpoint"],
                band="B20",
                kind="antenna",
                path=" -> ".join(self.antenna["path"]),
                SWR=1.1,
                ts="2025-01-01",
            )
            for field in ("weekly", "load_check", "rf_checks"):
                initial.pop(field)
            (baseline / "measure.jsonl").write_text(json.dumps(initial) + "\n")
            self.args.baseline = baseline

            def measured(f):
                swr = 1.1 if self.bus.status_cache["S"]["MODE"] == "TEST" else 1.7
                return dict(f=f, SWR=swr, R=50, X=0)

            with patch.object(
                daily, "discover_catalog", return_value=(catalog, {})
            ), patch.object(daily.Analyzer, "measure", side_effect=measured):
                self.assertFalse(daily.execute(self.args, {}, root, run_name="check"))
            meta = json.loads((root / "check/run.json").read_text())
            found = [
                f for f in meta["rf_review"]["findings"] if f["criterion"] == "accepted"
            ]
            self.assertEqual(
                [(i["status"], i["endpoint"], i["frequency"]) for i in found],
                [("confirmed", "A-P:1", 14_175_000)],
            )
            self.assertEqual(len(meta["isolation"]), 1)
            self.assertEqual(
                records(root / "check")[key(self.antenna)][0]["repeat_swr"], 1.7
            )

    def test_reentry_does_not_create_false_termination_and_bounds_branching(self):
        loop = [planner.SOURCE, "S:1", "S:A", "X:1", "X:A", "S:2"]
        graph = nx.DiGraph()
        nx.add_path(graph, loop)
        self.assertFalse(planner.physical_path(loop))
        self.assertIsNone(planner.route_through(graph, "S:2"))
        bad = route("checkpoint", "S:2", loop[1:-1], frequencies=[14_100_000])
        self.assertIsNone(daily.diagnostic_path(bad, self.devices, {"B20": graph}))
        with self.assertRaisesRegex(ValueError, "re-enter"):
            planner.settings(bad, self.devices)
        nx.add_path(graph, [planner.SOURCE, "OTHER:1", "OTHER:A", "S:2"])
        self.assertIsNotNone(planner.route_through(graph, "S:2"))
        graph = nx.DiGraph()
        prev = "BPF-TX-B-BYPASS:A"
        nx.add_path(graph, [planner.SOURCE, "BPF-TX-B-BYPASS:1", prev])
        for i in range(14):
            end = f"J{i}:1"
            for side in "LR":
                nx.add_path(graph, [prev, f"{side}{i}:1", f"{side}{i}:A", end])
            prev = end
        graph.add_edge(prev, "A-P:1")
        paths = list(planner.bypass_paths(graph, {"A-P:1"}))
        self.assertLessEqual(len(paths), 29)  # 16,384 physical combinations.
        self.assertTrue(all(planner.physical_path(p) for p in paths))
        avoid = {f"L{i}" for i in range(14)}
        recovered = planner.recovery_path(graph, "A-P:1", avoid, set())
        self.assertTrue(recovered and planner.uses_bypass(recovered))
        self.assertFalse(avoid.intersection(p.split(":")[0] for p in recovered))

    def test_recovery_searches_live_graph_beyond_catalog(self):
        original = route("antenna", "A-P:1", ["S:1", "S:A"])
        longer = route(
            "antenna",
            "A-P:1",
            ["BPF-TX-B-BYPASS:1", "BPF-TX-B-BYPASS:A", "AMP-P:IN", "AMP-P:OUT"],
        )
        graph = nx.DiGraph()
        for job in (original, longer):
            nx.add_path(graph, job["path"])
        self.devices[planner.BYPASS] = dict(type="BPF", bands=["*"])
        self.bus.status_cache[planner.BYPASS] = {"MODE": "NORMAL"}
        self.bus.status_cache["S"]["MODE"] = "OFFLINE"
        candidates = daily.LiveRoutes([original], {"B20": graph})
        manifest = self.manifest([original])
        meta = dict(
            selected=1,
            pending_measurements=[["A-P:1", "B20"]],
            unchecked=["A-P"],
            failed=0,
            isolation=[],
        )
        with TemporaryDirectory() as tmp:
            batches = daily.coverage_batches(
                manifest, candidates, self.station, meta, Path(tmp), set()
            )
            self.assertEqual(next(batches), [original])
            meta["failed"] += 1
            (alternate,) = next(batches)
            self.assertEqual(alternate["path"], longer["path"])

    def test_unscheduled_transitions_and_selected_denominator(self):
        catalog = self.manifest([self.antenna, self.load])
        catalog.update(
            reachable_connections=["AB-B-2:1-A", "S:1-A"],
            reachable_band_connections=["B15 BPF-TX-B:1-A"],
        )
        with TemporaryDirectory() as tmp, patch.object(
            daily, "discover_catalog", return_value=(catalog, {})
        ):
            root = Path(tmp)
            full, _, _ = daily.measurement_plan(self.args, {}, root)
            self.assertIn("AB-B-2:1-A", full["uncovered"])
            self.assertIn("B15 BPF-TX-B:1-A", full["uncovered_bands"])
            self.args.endpoint = ["A-P:1"]
            selected, _, _ = daily.measurement_plan(self.args, {}, root)
            self.assertEqual(
                (len(selected["jobs"]), selected["station_required_count"]), (1, 2)
            )
