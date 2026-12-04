import json
from itertools import permutations, product
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import networkx as nx

from tests import isolate_station_lock as setUpModule
from daily import UnavailableDevice, coverage_batches, execute, measurement_plan
from daily_diagnosis import isolate_route
from daily_plan import (
    BYPASS,
    SOURCE,
    bypass_paths,
    candidate_routes,
    coverage_plan,
    optimize_schedule,
    physical_devices,
    relay_cost,
    uses_bypass,
    switching_estimate,
)
from daily_report import key
from relay_switching import RelayModel
from station_overview import summarize


def route(kind, endpoint, via, band="B20", frequencies=(14175000,)):
    path = [SOURCE]
    for uid in via:
        path.extend([uid + ":1", uid + ":A"])
    path.append(endpoint + ":1")
    return dict(
        kind=kind,
        endpoint=path[-1],
        path=path,
        band=band,
        frequencies=list(frequencies),
    )


class DiscoveryTests(unittest.TestCase):
    def test_bypass_discovery_finds_long_paths_and_excludes_reentry_and_upstream_inputs(
        self,
    ):
        long_path = route("antenna", "ANT", ["S", "BPF", "U", BYPASS, "T"])["path"]
        second = route("antenna", "ANT", ["S", "BPF", "U", BYPASS, "W"])["path"]
        graph = nx.DiGraph()
        for path in (long_path, second, route("antenna", "ANT", ["S"])["path"]):
            nx.add_path(graph, path)
        nx.add_path(graph, [BYPASS + ":A", "S:2", "S:B", "ANT:1"])
        endpoints = {"ANT:1", "S:1", "W:1"}
        self.assertEqual(
            set(bypass_paths(graph, endpoints)),
            {tuple(long_path), tuple(second), tuple(second[:-2])},
        )
        self.assertFalse(uses_bypass([SOURCE, BYPASS + ":1"]))
        graph.remove_edge(BYPASS + ":1", BYPASS + ":A")
        self.assertEqual(list(bypass_paths(graph, endpoints)), [])

    def test_followup_checkpoint_prefix_requires_current_path_and_fixed_frequency(self):
        beam = route("antenna", "ANT", ["S"], "B20", [14100000])
        prefix = beam["path"][:2]
        check = dict(
            kind="checkpoint",
            endpoint="S:1",
            path=prefix,
            band="B20",
            frequencies=[14100000],
            triggers=[{"f": 14100000}],
        )
        catalog = dict(
            devices={
                "ANT": {"type": "ANTENNA", "bands": ["B20"]},
                "S": {"type": "2x1", "bands": ["B20"]},
            },
            jobs=[beam],
            gaps=[],
            uncovered=[],
        )
        graph = nx.DiGraph(zip(beam["path"], beam["path"][1:]))
        args = SimpleNamespace(
            broker="station", port=4883, baseline=None, endpoint=None
        )
        request = dict(purpose="diagnostic", original_run="prior", jobs=[check])
        with TemporaryDirectory() as tmp, patch(
            "daily.discover_catalog", return_value=(catalog, {"B20": graph})
        ):
            result, _, _ = measurement_plan(args, request, Path(tmp))
            self.assertEqual(result["jobs"], [check])
            self.assertEqual(result["original_run"], "prior")
            for wrong in (
                dict(check, frequencies=[14175000]),
                dict(check, band="B40", frequencies=[7100000]),
            ):
                with self.assertRaises(ValueError):
                    measurement_plan(args, dict(request, jobs=[wrong]), Path(tmp))
            graph.remove_edge(*prefix)
            with self.assertRaisesRegex(ValueError, "no longer available"):
                measurement_plan(args, request, Path(tmp))

    def test_runs_read_new_inventory_and_diagram_and_refuse_retired_routes(self):
        args = SimpleNamespace(
            broker="station", port=4883, endpoint=None, baseline=None
        )
        devices = {
            "VNA-RE": {"type": "VNA", "bands": ["B20", "B10"]},
            "LOAD-2KA": {"type": "LOAD", "bands": ["B20", "B10"]},
            "S": {"type": "1x2", "bands": ["B20", "B10"]},
            "BEAM": {"type": "ANTENNA", "bands": ["B20", "B10"]},
        }
        with TemporaryDirectory() as tmp, patch(
            "daily_plan.inventory", return_value=devices
        ) as inventory:
            root = Path(tmp)
            diagram = root / "wiring.xml"
            snapshot = root / "daily-plan.json"
            request = {"diagram": diagram.as_uri(), "jobs": []}
            xml = """<root>
                <object PORTOFUID="VNA-RE" PORT="A" PORTTYPE="RFOUT"/>
                <object PORTOFUID="LOAD-2KA" PORT="1" PORTTYPE="RFIN"/>
                <object PORTOFUID="S" PORT="A" PORTTYPE="RFIN"/>
                <object PORTOFUID="S" PORT="1" PORTTYPE="RFOUT"/>
                <object PORTOFUID="S" PORT="2" PORTTYPE="RFOUT"/>
                <object PORTOFUID="BEAM" PORT="1" PORTTYPE="RFIN"/>
                <mxCell edge="1" EID="VNA-RE:A^S:A"/>
                <mxCell edge="1" EID="S:1^LOAD-2KA:1"/>
                <mxCell edge="1" EID="S:2^BEAM:1"/>
            </root>"""
            diagram.write_text(xml)
            first, _, _ = measurement_plan(args, request, root / "history", snapshot)
            self.assertIn(["BEAM:1", "B10"], first["required_measurements"])
            beam = next(
                j
                for j in first["jobs"]
                if j["endpoint"] == "BEAM:1" and j["band"] == "B20"
            )
            spot = dict(
                request, purpose="manual", jobs=[dict(beam, frequencies=[14_123_000])]
            )
            manual, _, _ = measurement_plan(args, spot, root / "history", snapshot)
            self.assertEqual(
                [(j["path"], j["frequencies"]) for j in manual["jobs"]],
                [(beam["path"], [14_123_000])],
            )
            devices["BEAM"]["bands"] = ["B20"]
            devices["NEW"] = devices.pop("S")
            diagram.write_text(
                xml.replace('UID="S"', 'UID="NEW"').replace("S:", "NEW:")
            )
            second, _, _ = measurement_plan(args, request, root / "history", snapshot)
            self.assertNotIn(["BEAM:1", "B10"], second["required_measurements"])
            self.assertIn("NEW", second["coverage_targets"])
            self.assertNotIn("S", second["coverage_targets"])
            with patch("daily.DailyBus") as bus, self.assertRaisesRegex(
                ValueError, "no longer available"
            ):
                execute(args, spot, root / "manual", catalog_path=snapshot)
            bus.assert_not_called()
            self.assertFalse((root / "manual").exists())
            cached = snapshot.read_bytes()
            diagram.unlink()
            with patch("daily.DailyBus") as bus, self.assertRaisesRegex(
                RuntimeError, "station diagram"
            ):
                execute(args, request, root / "history", catalog_path=snapshot)
            bus.assert_not_called()
            self.assertEqual(snapshot.read_bytes(), cached)
            self.assertFalse((root / "history").exists())
            self.assertEqual(inventory.call_count, 5)


class CoverageTests(unittest.TestCase):
    def setUp(self):
        self.ref = route("reference", "LOAD-2KA", ["AB-B3-VNA", "S"])
        self.control = route("load-route", "LOAD-2KA", ["AB-B3-VNA", "T"])
        self.antenna = route("antenna", "ANT", ["S"], frequencies=[14100000, 14200000])
        self.jobs = [self.ref, self.control, self.antenna]
        self.devices = {
            uid: dict(type="2x1", bands=["B20"])
            for uid in ("S", "T", "AB-B3-VNA", "UNREACHABLE")
        }
        self.devices["ANT"] = dict(type="ANTENNA", bands=["B20"])
        self.devices["LOAD-2KA"] = dict(type="LOAD", bands=["B20"])
        self.manifest = dict(
            devices=self.devices,
            jobs=self.jobs,
            gaps=[],
            uncovered=[],
            unqualified=[],
            planned_connections=[],
        )
        discovery = patch("daily.discover_catalog", return_value=(self.manifest, {}))
        self.discover = discovery.start()
        self.addCleanup(discovery.stop)

    def test_sweeps_every_reachable_antenna_band_and_preserves_catalog(self):
        alternate_band = route("antenna", "ANT", ["S"], "B10", [28001000, 29699000])
        extra_band = route("antenna", "ANT", ["FILTER"], "B15", [21001000, 21449000])
        self.devices["FILTER"] = dict(type="BPF", bands=["B15"])
        self.jobs.extend([alternate_band, extra_band, route("screen", "S", [])])
        candidates = candidate_routes(self.manifest)
        result = coverage_plan(self.manifest, candidates)
        sweeps = [j for j in result["jobs"] if j["kind"] == "antenna"]
        self.assertCountEqual([j["band"] for j in sweeps], ["B20", "B15", "B10"])
        self.assertEqual(
            [j["endpoint"] for j in result["jobs"] if j["kind"] == "checkpoint"],
            ["S:1"],
        )
        self.assertIn(extra_band, result["jobs"])
        self.assertEqual(
            set(result["coverage_targets"]), {"ANT", "S", "T", "FILTER", "LOAD-2KA"}
        )
        self.assertEqual(result["no_vna_route"], ["UNREACHABLE"])
        self.assertEqual(
            result["coverage_targets"],
            sorted(set.union(*(physical_devices(j) for j in result["jobs"]))),
        )
        self.assertEqual(result, coverage_plan(self.manifest, candidates))
        self.assertEqual(len(self.jobs), 6)

    @patch("daily.time.sleep")
    @patch("daily.DailyBus")
    @patch("daily.Station")
    def test_full_run_repeats_isolates_and_preserves_sweeps(self, factory, bus, pause):
        station = factory.return_value
        station.writes = 4
        station.current_settings.return_value = {"T": ("1-A", "B20")}
        station.switching_cost.return_value = (0, 0)

        def read(job, f):
            return dict(
                f=f, SWR=2 if job["path"] == self.ref["path"] else 1.1, R=50, X=0
            )

        station.read.side_effect = read
        args = SimpleNamespace(
            endpoint=None,
            order="staged",
            broker="",
            port=0,
            settle_ms=100,
            baseline=None,
            reference_limit=1.5,
            swr_delta=0.3,
            reflection_floor=0.05,
        )
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            self.assertFalse(execute(args, self.manifest, directory, run_name="run"))
            archive = directory / "run"
            meta = json.loads((archive / "run.json").read_text())
            self.assertEqual(meta["unchecked"], [])
            self.assertEqual(meta["covered"], ["ANT", "LOAD-2KA", "S", "T"])
            (case,) = meta["isolation"]
            self.assertTrue(case["narrowed"])
            self.assertEqual(case["controls"][0]["path"], self.control["path"])
            self.assertEqual(case["controls"][0]["result"], "within limit")
            self.assertNotIn("Endpoint LOAD-2KA:1", case["suspects"])
            self.assertEqual(
                [
                    f
                    for (j, f), _ in station.read.call_args_list
                    if key(j) == key(self.antenna)
                ],
                [14100000, 14200000],
            )
            self.assertEqual(
                [
                    f
                    for (j, f), _ in station.read.call_args_list
                    if key(j) == key(self.ref)
                ],
                [14175000, 14175000],
            )
            self.assertEqual(
                len(
                    [
                        j
                        for (j, _), _ in station.read.call_args_list
                        if key(j) == key(self.control)
                    ]
                ),
                1,
            )
            from daily_report import records

            self.assertFalse(records(archive).get(key(self.control)))
            self.assertEqual(
                records(archive, include_controls=True)[key(self.control)][0]["SWR"],
                1.1,
            )
            overview = summarize(archive, meta, {})
            self.assertEqual((overview["covered"], overview["devices"]), (4, 4))
            self.assertTrue(
                any("fault isolation" in issue["title"] for issue in overview["issues"])
            )

    def test_multiband_antenna_keeps_sweeps_on_shared_and_dedicated_filters(self):
        for uid, band in (("FILTER20", "B20"), ("FILTER15", "B15")):
            self.devices[uid] = dict(type="BPF", bands=[band])
        self.jobs[:] = [
            self.ref,
            route("antenna", "ANT", ["FILTER20"], "B20", [14001000, 14349000]),
            route("antenna", "ANT", ["FILTER15"], "B15", [21001000, 21449000]),
            route("antenna", "ANT", ["S"], "B10", [28001000, 29699000]),
        ]
        jobs = coverage_plan(self.manifest, candidate_routes(self.manifest))["jobs"]
        self.assertEqual(
            {j["band"] for j in jobs if j["kind"] == "antenna"}, {"B20", "B15", "B10"}
        )
        self.assertTrue(
            all(len(j["frequencies"]) == 2 for j in jobs if j["kind"] == "antenna")
        )

    def test_bypass_precedes_baseline_and_switch_cost_and_preserves_exclusive_coverage(
        self,
    ):
        self.devices[BYPASS] = dict(type="BPF", bands=["B20"])
        bypass_ref = route("reference", "LOAD-2KA", [BYPASS])
        bypass_beam = route(
            "antenna", "ANT", [BYPASS, "S"], frequencies=self.antenna["frequencies"]
        )
        upstream = route("checkpoint", "S", [], frequencies=[14100000])
        # A saved catalog can list the bypass to the same load as a detour.
        self.jobs[:] = [
            dict(self.ref, alternatives=[bypass_ref["path"]]),
            self.control,
            upstream,
            self.antenna,
            bypass_beam,
        ]
        history = {("B20", tuple(self.antenna["path"]))}
        result = coverage_plan(self.manifest, candidate_routes(self.manifest), history)
        self.assertEqual(result["jobs"][0], bypass_ref)
        self.assertIn(bypass_beam, result["jobs"])
        self.assertNotIn(self.antenna, result["jobs"])
        self.assertIn(upstream, result["jobs"])
        self.assertIn(self.control, result["jobs"])  # Only route through T.
        self.assertEqual(
            set(result["coverage_targets"]),
            set.union(*(physical_devices(j) for j in result["jobs"])),
        )

    def test_recovery_tries_other_bypass_branches_before_direct_route(self):
        self.devices[BYPASS] = dict(type="BPF", bands=["B20"])
        preferred = route("antenna", "ANT", [BYPASS, "S"])
        other = route("antenna", "ANT", [BYPASS, "T"])
        for busy in (False, True):
            with self.subTest(busy=busy), TemporaryDirectory() as tmp:
                # The direct route and another bypass are already on the schedule.
                jobs = [self.antenna, preferred, other]
                manifest = dict(self.manifest, jobs=jobs)
                station = Mock()
                station.switching_cost.return_value = (1, 1)

                def preflight(job):
                    if busy and job is other:
                        raise UnavailableDevice("T is in use")

                station.preflight.side_effect = preflight
                meta = dict(
                    selected=3,
                    pending_measurements=[["ANT:1", "B20"]],
                    unchecked=["T"],
                    failed=0,
                    isolation=[],
                )
                batches = coverage_batches(
                    manifest, jobs, station, meta, Path(tmp), set()
                )
                self.assertEqual(next(batches), [preferred])
                meta["failed"] += 1
                self.assertEqual(next(batches), [self.antenna if busy else other])
                self.assertEqual(meta["selected"], 3)
                self.assertEqual(len(manifest["jobs"]), 3)

    def test_relay_cost_models_entry_release_idle_endpoints_and_band_changes(self):
        on = {"T": ("1-A", "B20")}
        off = {"T": (None, "B20")}
        self.assertEqual(relay_cost({}, on), (1, 2))
        self.assertEqual(relay_cost(on, {}), (1, 1))
        self.assertEqual(relay_cost(off, {}), (0, 1))
        self.assertEqual(relay_cost(on, off), (1, 1))
        self.assertEqual(relay_cost(off, {"T": (None, "B10")}), (0, 0))
        self.assertEqual(relay_cost(on, {"T": ("1-A", "B10")}), (0, 1))
        self.assertEqual(
            relay_cost(on, dict(on, **{"AB-B3-VNA": ("1-A", "B10")})), (0, 2)
        )

    def test_output_changes_use_the_driver_wiring(self):
        def step(driver, old, new, old_band="B20", new_band="B20"):
            return relay_cost(
                {"S": (old, old_band)},
                {"S": (new, new_band)},
                {"S": {"relay_driver": driver}},
            )

        self.assertEqual(step("2x8-4o3a-16pin", "1-A", "1-B"), (2, 1))
        self.assertEqual(step("2x1-s52ka-2pin", "TX-A", "1-A"), (0, 1))
        self.assertEqual(step("1x2-s52ka-2pin", "2-RX", "1-B"), (0, 1))
        self.assertEqual(step("2x8-4o3a-16pin", "1-A", "1-A", new_band="B40"), (0, 1))
        self.assertEqual(step("bpf-6pin", "1-A", "1-A", new_band="B40"), (2, 1))
        self.assertEqual(step("1x2-1pin", None, "1-A"), (0, 1))
        self.assertEqual(step("sm-sj2w-4pin", None, "1-B"), (2, 1))
        self.assertEqual(step("sm-sj2w-4pin", "1-A", "1-B"), (2, 1))
        self.assertEqual(step("sm-qrocz-12m-4pin", None, "1-D"), (4, 1))
        self.assertEqual(step("sm-qrocz-12m-4pin", "1-D", "1-C"), (1, 1))
        self.assertEqual(step("AUTO-HANDLE", "1-A", "1-B"), (0, 1))

    def test_a1_sweep_counts_only_range_changes_and_holds_its_last_position(self):
        model = RelayModel({"A1-80": {"relay_driver": "ob804020-80m-3pin"}})
        idle = model.state({})
        visit = model.state(
            {"A1-80": ("1-SINK", "B80")}, [3501000, 3661000, 3750000, 3799000]
        )
        self.assertEqual(model.transition(idle, visit), (5, 8))
        self.assertEqual(model.transition(visit, idle), (0, 1))

    def test_driver_mapping_refresh_and_safe_fallback(self):
        import os
        from relay_switching import driver_types

        with TemporaryDirectory() as work:
            path = Path(work) / "flow.json"
            with patch.dict(os.environ, {"MATRIGS_DRIVER_FLOW": str(path)}):
                self.assertEqual(driver_types("offline"), {})
                for model in ("sm-sj2w-4pin", "AUTO-HANDLE"):
                    flow = dict(
                        type="function",
                        name="MAPPINGS",
                        func="global.set('MAPPINGS', { /* commented */ 'S': {type: '"
                        + model
                        + "'}, });",
                    )
                    path.write_text(json.dumps([flow]))
                    self.assertEqual(driver_types("offline"), {"S": model})
                path.write_text(
                    json.dumps([dict(flow, func="global.set('MAPPINGS', {S: code()})")])
                )
                self.assertEqual(driver_types("offline"), {})

    def test_small_tour_matches_exhaustive_route_and_order_search(self):
        # Four sweeps can share either upstream chain. Two other visits require
        # their particular chains. The first fixed reference also shares one.
        devices = {
            u: dict(type="2x1", relay_driver="2x1-s52ka-2pin") for u in ("S", "T")
        }
        ref = route("reference", "LOAD-2KA", ["S"])
        choices = [
            [route("antenna", "A-" + uid, via) for via in variants]
            for uid, variants in (
                ("AA", [["S"]]),
                ("BB", [["T"]]),
                ("CC", [["T"], ["S"]]),
                ("DD", [["S"], ["T"]]),
            )
        ]
        catalog = [ref, *(j for group in choices for j in group)]
        jobs = [ref, *(group[0] for group in choices)]
        required = {(j["endpoint"], j["band"]) for j in jobs}

        def score(tour):
            estimate = switching_estimate(tour, devices)
            return estimate["output_changes"], estimate["device_writes"]

        optimal = min(
            score([ref, *permutation])
            for selected in product(*choices)
            for permutation in permutations(selected)
        )
        planned = optimize_schedule(jobs, catalog, devices, required, set())
        self.assertEqual(score(planned), optimal)
        self.assertLess(score(planned), score(jobs))
        self.assertIs(planned[0], ref)
        self.assertEqual({(j["endpoint"], j["band"]) for j in planned}, required)

    def test_two_visits_can_exchange_coverage_of_two_branches(self):
        devices = {uid: {"type": "2x1"} for uid in ("S", "T", "X", "Y")}
        ref = route("reference", "LOAD-2KA", ["S", "T"])
        first = route("antenna", "A-E", ["S", "T", "X"])
        second = route("antenna", "A-W", ["S", "T", "Y"])
        for job in (first, second):
            job["path"] = [
                pin.replace(":1", ":2") if pin in {"S:1", "T:1"} else pin
                for pin in job["path"]
            ]
        alternate_east = route("antenna", "A-E", ["Y"])
        alternate_west = route("antenna", "A-W", ["X"])
        original = [ref, first, second]
        candidates = [*original, alternate_east, alternate_west]
        required = {(j["endpoint"], j["band"]) for j in original}
        result = optimize_schedule(original, candidates, devices, required, set())
        self.assertEqual(result[0], ref)
        self.assertCountEqual(result[1:], [alternate_east, alternate_west])
        self.assertEqual(
            set.union(*(physical_devices(j) for j in original)),
            set.union(*(physical_devices(j) for j in result)),
        )

    def test_alternate_route_saves_switches_without_losing_grids_history_or_coverage(
        self,
    ):
        long_route = route(
            "antenna", "ANT", ["S", "T"], frequencies=self.antenna["frequencies"]
        )
        checkpoint = route("checkpoint", "T", ["S"])
        jobs = [self.ref, long_route, checkpoint]
        candidates = [*jobs, self.antenna]
        required = {(j["endpoint"], j["band"]) for j in jobs}

        def optimized(jobs, established=()):
            return optimize_schedule(
                jobs, candidates, self.devices, required, established
            )

        result = optimized(jobs)
        self.assertEqual(result[0], self.ref)
        self.assertIn(self.antenna, result)
        self.assertNotIn(long_route, result)
        self.assertIn(long_route, optimized(jobs, {("B20", tuple(long_route["path"]))}))
        # Without the checkpoint, the longer antenna path is the only coverage of T.
        self.assertIn(long_route, optimized(jobs[:2]))
        self.antenna["frequencies"] = [14100000]
        self.assertIn(long_route, optimized(jobs))

    def test_diagnostic_controls_with_equal_evidence_prefer_the_cheaper_switch(self):
        station = Mock()
        station.read.return_value = dict(f=14175000, SWR=1.1, R=50, X=0)
        other = route("load-route", "LOAD-2KA", ["U"])
        station.switching_cost.side_effect = lambda job, *, frequency: (
            (0, 0) if job is other else (4, 6)
        )
        result = isolate_route(
            station,
            self.ref,
            dict(f=14175000, SWR=2, repeat_swr=2),
            [self.control, other],
            {},
            1.5,
        )
        self.assertEqual(result["controls"][0]["path"], other["path"])

    def test_isolation_uses_switch_controls_only_at_14100_khz(self):
        control = route("checkpoint", "S", [], frequencies=[14_100_000])
        station = Mock()
        station.read.return_value = dict(f=14_100_000, SWR=1.05, R=50, X=0)
        for frequency, count in ((14_175_000, 0), (14_100_000, 1)):
            case = isolate_route(
                station,
                self.antenna,
                dict(f=frequency, SWR=2, repeat_swr=2),
                [control],
                {},
                1.5,
            )
            self.assertEqual(len(case["controls"]), count)

    def test_legacy_switch_candidates_follow_hardware_and_direction(self):
        switch_jobs = [route("screen", "S", [], b) for b in ("B160", "B20", "B10")]
        self.devices["T"]["type"] = "RXTX2x1"
        self.jobs[:] = switch_jobs + [
            route("screen", "T", []),
            route("checkpoint", "AB-B3-VNA", []),
        ]
        jobs = coverage_plan(self.manifest, candidate_routes(self.manifest))["jobs"]
        self.assertEqual(
            [(j["kind"], j["endpoint"], j["band"], j["frequencies"]) for j in jobs],
            [("checkpoint", "S:1", "B20", [14100000])],
        )

    @patch("daily.time.sleep")
    @patch("daily.DailyBus")
    @patch("daily.Station")
    def test_passed_band_does_not_cover_failed_band(self, factory, bus, pause):
        station = factory.return_value
        station.writes = 0
        self.jobs[:] = [
            self.antenna,
            route("antenna", "ANT", ["S"], "B10", [28001000, 29699000]),
        ]

        def read(job, f):
            if job["band"] == "B10":
                raise RuntimeError("analyzer timeout")
            return dict(f=f, SWR=1.1, R=50, X=0)

        station.read.side_effect = read
        args = SimpleNamespace(
            endpoint=None,
            order="staged",
            broker="",
            port=0,
            settle_ms=50,
            baseline=None,
            reference_limit=1.5,
            swr_delta=0.3,
            reflection_floor=0.05,
        )
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            self.assertTrue(execute(args, self.manifest, folder, run_name="partial"))
            meta = json.loads((folder / "partial/run.json").read_text())
            self.assertEqual(meta["unchecked"], [])
            self.assertCountEqual(
                meta["pending_measurements"], [["ANT:1", "B10"], ["LOAD-2KA:1", "B20"]]
            )
            self.assertEqual(meta["completeness"], "partial")

    @patch("daily.time.sleep")
    @patch("daily.DailyBus")
    @patch("daily.Station")
    def test_incomplete_sweep_is_unchecked_and_a_busy_device_is_never_switched(
        self, factory, bus, pause
    ):
        from daily import UnavailableDevice

        self.jobs[:] = [self.antenna]
        self.antenna["alternatives"] = [[SOURCE, "T:1", "T:A", "ANT:1"]]
        station = factory.return_value
        station.writes = 0

        def preflight(job):
            if "T:1" in job["path"]:
                raise UnavailableDevice("T in use by RTX-A1")

        station.preflight.side_effect = preflight
        switched = []

        def prepare(job):
            preflight(job)
            switched.append(job["path"])

        station.prepare.side_effect = prepare
        station.read.side_effect = [
            dict(f=14100000, SWR=1.1, R=50, X=0),
            RuntimeError("analyzer timeout"),
        ]
        args = SimpleNamespace(
            endpoint=None,
            order="staged",
            broker="",
            port=0,
            settle_ms=100,
            baseline=None,
            reference_limit=1.5,
            swr_delta=0.3,
            reflection_floor=0.05,
        )
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            self.assertTrue(execute(args, self.manifest, directory, run_name="partial"))
            m = json.loads((directory / "partial/run.json").read_text())
            self.assertEqual(m["covered"], [])
            self.assertEqual(m["unchecked"], ["ANT", "S", "T"])
            self.assertEqual(switched, [self.antenna["path"]])
            self.assertEqual(len(station.read.call_args_list), 2)
