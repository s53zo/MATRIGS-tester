import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests import isolate_station_lock as setUpModule
from daily import (
    DailyBus,
    ROUTED,
    Station,
    UnavailableDevice,
    a1_rx_range,
    available_alternative,
    execute,
    prepare_run_plan,
)
from daily_diagnosis import components, reflection_trigger, repeat_verdict, signatures
from daily_plan import cost, settings
from daily_report import make_report
from measure_v11 import Analyzer, band_frequencies


class RelayTests(unittest.TestCase):
    def setUp(self):
        self.bus = Mock()
        self.status = {
            "MODE": "TEST",
            "INTERNAL": {
                "1-A": {"selected": True, "band": "B20", "rxtx": "RX"},
                "2-A": {"selected": False},
                "status": "OK",
            },
        }
        self.bus.status_cache = {
            "AB-D": self.status,
            ROUTED: {},
            "VNA-RE": {"MODE": "NORMAL"},
            "A1-80": {"MODE": "TEST", "INTERNAL": {"1-SINK": {"selected": False}}},
        }

        def publish(topic, value):
            if "/d/VNA-RE/p:set/" in topic:
                self.bus.status_cache["VNA-RE"][topic.rsplit("/", 1)[-1]] = value

        self.bus.client.publish.side_effect = publish
        self.station = Station(self.bus, {"AB-D": {"type": "2x1"}})
        self.station.send = Mock()
        self.station.owned.add("A1-80")
        self.station.active_path = ["VNA-RE:A", "A1-80:1"]
        self.station.active_band = "B80"

    def confirm_tuning(self, freq, band):
        self.bus.status_cache["VNA-RE"].update(F=str(freq), BANDS=band)

    def test_change_only_band_or_pair(self):
        self.station.select("AB-D", "1-A", "B20")
        self.station.send.assert_not_called()
        self.station.select("AB-D", "2-A", "B20")
        self.assertTrue(self.station.send.call_args.args[2]["2-A"]["selected"])
        self.assertFalse(self.station.send.call_args.args[2]["1-A"]["selected"])
        self.station.select("AB-D", "1-A", "B80")
        self.assertEqual(self.station.send.call_args.args[2]["1-A"]["band"], "B80")
        self.assertEqual(cost({"AB-D": ("1-A", "B20")}, {"AB-D": ("2-A", "B20")}), 1)

    def test_virtual_and_occupied_devices(self):
        path = ["VNA-RE:A", "AB-B3-VNA:2", "AB-B3-VNA:A", "AB-D:1"]
        job = dict(kind="checkpoint", path=path, endpoint="AB-D:1", band="B20")
        self.station.devices["AB-B3-VNA"] = {"type": "2x1"}
        self.assertEqual(
            settings(job, self.station.devices),
            {"AB-B3-VNA": ("2-A", "B20"), "AB-D": (None, "B20")},
        )
        self.bus.status_cache[ROUTED] = {"AB-D": {"1-A": {"source": ["RTX-A1"]}}}
        with self.assertRaisesRegex(UnavailableDevice, "RTX-A1"):
            self.station.prepare(job)
        self.station.send.assert_not_called()
        with self.assertRaisesRegex(ValueError, "Only VNA"):
            self.station.read(dict(job, path=["RTX-A1:A", *path[1:]]), 14175000)

    def test_a1_refusal_stops_before_analyzer(self):
        job = dict(path=["VNA-RE:A", "A1-80:1"], endpoint="A1-80:1", band="B80")
        self.station.tune = Mock(side_effect=self.confirm_tuning)
        self.station.select = Mock(side_effect=[None, RuntimeError("INVALID")])
        self.station.analyzer = Mock()
        with patch("daily.time.sleep") as pause, self.assertRaisesRegex(
            RuntimeError, "INVALID"
        ):
            self.station.read(job, 3501000)
        self.station.tune.assert_called_once_with(3501000, "B80")
        self.assertEqual(
            [c.args[1] for c in self.station.select.call_args_list], [None, "1-SINK"]
        )
        pause.assert_not_called()
        self.station.analyzer.measure.assert_not_called()

    def test_a1_accepts_missing_source_reply_through_sweep_and_records_assumption(self):
        uid = "A1-80"
        audit = StringIO()
        station = Station(self.bus, {uid: {"type": "ANTENNA"}}, settle=0, audit=audit)
        station.owned.add(uid)
        station.active_path = ["VNA-RE:A", "A1-80:1"]
        station.active_band = "B80"
        station.tune = Mock(side_effect=self.confirm_tuning)
        station.analyzer.measure = Mock(
            side_effect=lambda f: dict(f=f, SWR=1.2, R=50, X=1)
        )
        state = self.bus.status_cache[uid] = {
            "MODE": "TEST",
            "INTERNAL": {"1-SINK": {"selected": False}, "status": "OK"},
        }
        missing_source = {"uid": uid, "msg": "no frequency for undefined"}

        def acknowledge(commands, timeout):
            internal = json.loads(commands[0][1])
            if internal["1-SINK"]["selected"]:
                internal.update(status="INVALID", statusmsg=[missing_source])
            else:
                internal["status"] = "OK"
            self.bus.device_reply = {uid: {"INTERNAL": internal}}
            state["INTERNAL"] = internal
            return True

        self.bus.send_commands_and_wait.side_effect = acknowledge
        self.bus.wait_status.side_effect = lambda name, matches, timeout: matches(
            self.bus.status_cache[name]
        )
        job = dict(path=["VNA-RE:A", "A1-80:1"], endpoint="A1-80:1", band="B80")
        for f in band_frequencies("B80", True, endpoint=job["endpoint"]):
            self.assertEqual(station.read(job, f)["f"], f)
        self.assertEqual(station.analyzer.measure.call_count, 36)
        entries = [json.loads(line) for line in audit.getvalue().splitlines()]
        selections = [e for e in entries if e["requested"]["1-SINK"]["selected"]]
        self.assertEqual(len(selections), 4)
        for entry in selections:
            self.assertTrue(entry["confirmed"])
            self.assertIn("assumed", entry["confirmation_basis"])
            self.assertEqual(entry["reply_state"]["INTERNAL"]["status"], "INVALID")

        for change in ({"selected": False}, {"band": "B40"}, {"rxtx": "TX"}):
            with self.subTest(change=change), patch.dict(
                state["INTERNAL"]["1-SINK"], change
            ):
                with self.assertRaisesRegex(RuntimeError, "changed state"):
                    station.verify(job)
        with patch.dict(
            state["INTERNAL"],
            statusmsg=[missing_source, {"uid": uid, "msg": "relay error"}],
        ):
            with self.assertRaisesRegex(RuntimeError, "changed state"):
                station.verify(job)

    def test_a1_band_boundaries_and_settled_reuse(self):
        for f, pattern in [
            (3500000, "001"),
            (3580000, "001"),
            (3660000, "010"),
            (3740000, "010"),
            (3740001, "100"),
            (3770000, "100"),
            (3770001, "000"),
            (3800000, "000"),
        ]:
            self.assertEqual(a1_rx_range(f), pattern)
        job = dict(path=["VNA-RE:A", "A1-80:1"], endpoint="A1-80:1", band="B80")
        self.station.tune = Mock(side_effect=self.confirm_tuning)
        self.station.select = Mock()
        self.station.analyzer.measure = Mock(
            side_effect=lambda f: dict(f=f, SWR=1, R=50, X=0)
        )
        with patch("daily.time.sleep"):
            for f in (3499999, 3580001, 3600000, 3659999, 3800001):
                with self.assertRaisesRegex(ValueError, "3500–3580 and 3660–3800"):
                    self.station.read(job, f)
            self.station.tune.assert_not_called()
            self.station.select.assert_not_called()
            self.station.analyzer.measure.assert_not_called()
            for f in [3501000, 3502000, 3660000]:
                self.station.read(job, f)
        self.assertEqual(
            [x.args[1] for x in self.station.select.call_args_list],
            [None, "1-SINK", None, "1-SINK"],
        )

    def test_old_sweep_and_single_frequency_plan(self):
        grid = band_frequencies("B80", True)
        a1 = dict(endpoint="A1-80:1", frequencies=grid)
        other = dict(endpoint="A2-80:1", frequencies=grid)
        load = dict(endpoint="LOAD-2KA:1", frequencies=band_frequencies("B80", False))
        jobs = prepare_run_plan(dict(jobs=[a1, other, load]), None)["jobs"]
        allowed = [f for f in grid if f <= 3580000 or f >= 3660000]
        self.assertEqual(len(allowed), 36)
        self.assertEqual([j["frequencies"] for j in jobs], [allowed, grid, [3650000]])
        self.assertEqual(len(a1["frequencies"]), 50)
        live_job = dict(a1, path=["VNA-RE:A", "A1-80:1"], kind="antenna", band="B80")
        live = dict(
            jobs=[live_job], devices={"A1-80": dict(type="ANTENNA", bands=["B80"])}
        )
        bad = dict(jobs=[dict(live_job, frequencies=[3650000])], purpose="diagnostic")
        with patch("daily.discover_catalog", return_value=(live, {})), patch(
            "daily.DailyBus"
        ) as bus, tempfile.TemporaryDirectory() as work:
            with self.assertRaisesRegex(ValueError, "3650000 Hz"):
                execute(
                    SimpleNamespace(endpoint=None, broker="", port=0, baseline=None),
                    bad,
                    Path(work),
                )
            bus.assert_not_called()
            self.assertEqual(list(Path(work).iterdir()), [])

    def test_frequency_uses_analyzer_device_topic(self):
        self.bus.status_cache["VNA-RE"] = {"BANDS": "B20", "MODE": "NORMAL"}
        with patch("daily.time.sleep"):
            self.station.tune(14175000, "B20")
        self.bus.client.publish.assert_called_once_with(
            "matrigs/0/dt/VNA/d/VNA-RE/p:set/F", "14175000"
        )

    @patch("daily.time.sleep")
    def test_sweep_on_settled_path_only_waits_for_confirmations(self, pause):
        fs = [21001000, 21009000, 21017000]
        job = dict(
            kind="antenna",
            endpoint="A1-15:1",
            path=["VNA-RE:A", "A1-15:1"],
            frequencies=fs,
            band="B15",
        )
        self.bus.status_cache["VNA-RE"] = {"MODE": "NORMAL", "BANDS": "B15"}
        self.bus.status_cache["A1-15"] = {"MODE": "NORMAL"}
        self.station.active_path = job["path"]
        self.station.active_band = job["band"]
        self.bus.wait_status.side_effect = [True, True, False, False]

        def measure(freq):
            self.assertNotIn(Analyzer.DATA_TOPIC, self.bus.status_cache)
            pause.assert_not_called()
            reading = dict(f=freq, SWR=1, R=50, X=0)
            self.bus.status_cache[Analyzer.DATA_TOPIC] = reading
            return reading

        self.station.analyzer.measure = Mock(side_effect=measure)
        with self.assertRaisesRegex(RuntimeError, "did not confirm"):
            for f in fs:
                self.station.read(job, f)
        self.assertEqual(
            [c.args[0] for c in self.station.analyzer.measure.call_args_list], fs[:2]
        )
        self.assertEqual(
            [c.args[1] for c in self.bus.client.publish.call_args_list],
            list(map(str, [*fs, fs[-1]])),
        )
        pause.assert_not_called()

    def station_with_relay_clock(self, devices):
        station = Station(self.bus, devices)
        self.now = 0.0
        self.commands = []

        def advance(seconds):
            self.now += seconds

        def acknowledge(commands, timeout):
            ((topic, payload, kind),) = commands
            uid, _, field = topic.split("/")[-3:]
            value = (
                dict(json.loads(payload), status="OK") if kind == "json" else payload
            )
            self.commands.append((uid, field, self.now))
            self.bus.device_reply = {uid: {field: value}}
            self.bus.status_cache.setdefault(uid, {})[field] = value
            return True

        self.bus.send_commands_and_wait.side_effect = acknowledge
        self.bus.wait_status.return_value = True
        clock = patch("daily.time.monotonic", side_effect=lambda: self.now)
        sleep = patch("daily.time.sleep", side_effect=advance)
        clock.start()
        self.addCleanup(clock.stop)
        self.pause = sleep.start()
        self.addCleanup(sleep.stop)
        station.analyzer.measure = Mock(
            side_effect=lambda f: dict(f=f, SWR=1, R=50, X=0)
        )
        return station

    def test_prepare_overlaps_independent_relays_and_keeps_shared_selection(self):
        station = self.station_with_relay_clock(
            {u: {"type": "2x1"} for u in ("S", "T", "A-ANT")}
        )
        for uid in ("S", "T", "A-ANT"):
            self.bus.status_cache[uid] = {
                "MODE": "NORMAL",
                "INTERNAL": {"1-A": {"selected": False}, "2-A": {"selected": False}},
            }
        job = dict(
            kind="antenna",
            endpoint="A-ANT:1",
            band="B20",
            path=["VNA-RE:A", "S:1", "S:A", "T:1", "T:A", "A-ANT:1"],
        )
        station.prepare(job)
        station.read(job, 14_100_000)
        self.assertEqual(
            self.commands,
            [
                ("S", "MODE", 0),
                ("T", "MODE", 0),
                ("S", "INTERNAL", 0.05),
                ("T", "INTERNAL", 0.05),
            ],
        )
        self.assertAlmostEqual(self.now, 0.10)
        other = dict(job, path=["VNA-RE:A", "S:1", "S:A", "T:2", "T:A", "A-ANT:1"])
        station.prepare(other)
        station.read(other, 14_100_000)
        self.assertEqual(self.commands[4:], [("T", "INTERNAL", 0.10)])
        self.assertAlmostEqual(self.now, 0.15)

    def test_independent_relays_settle_together_and_spots_return_immediately(self):
        station = self.station_with_relay_clock(
            {u: {"type": "2x1"} for u in ("S", "T")}
        )
        job = dict(
            kind="checkpoint", endpoint="S:1", path=["VNA-RE:A", "S:1"], band="B20"
        )
        for uid in ("S", "T"):
            station.send(uid, "MODE", "TEST", lambda s: s["MODE"] == "TEST")
        self.now += 0.020
        for uid in ("S", "T"):
            station.send(uid, "INTERNAL", {}, lambda s: s["INTERNAL"]["status"] == "OK")
        self.assertEqual([round(t * 1000) for _, _, t in self.commands], [0, 0, 50, 50])
        self.now += 0.020
        station.active_path = job["path"]
        station.active_band = job["band"]
        station.read(job, 14100000)
        station.read(job, 14100000)
        station.owned.update(("S", "T"))
        station.release(station.owned.copy())
        self.assertEqual(
            [round(c.args[0] * 1000) for c in self.pause.call_args_list], [30, 30]
        )
        self.assertEqual(
            [round(t * 1000) for _, _, t in self.commands[-2:]], [100, 100]
        )

    def test_a1_sweep_settles_only_after_actual_range_switching(self):
        station = self.station_with_relay_clock({"A1-80": {"type": "ANTENNA"}})
        self.bus.status_cache["A1-80"] = {
            "MODE": "TEST",
            "INTERNAL": {"1-SINK": {"selected": False}},
        }
        job = dict(
            kind="antenna", endpoint="A1-80:1", path=["VNA-RE:A", "A1-80:1"], band="B80"
        )
        station.owned.add("A1-80")
        station.active_path = job["path"]
        station.active_band = job["band"]
        for freq, delays in [
            (3501000, [50]),
            (3507000, []),
            (3661000, [50, 50]),
            (3667000, []),
        ]:
            self.pause.reset_mock()
            station.read(job, freq)
            self.assertEqual(
                [round(c.args[0] * 1000) for c in self.pause.call_args_list], delays
            )
        self.assertEqual([round(t * 1000) for _, _, t in self.commands], [0, 50, 100])

    def test_preparing_owned_a1_again_reuses_confirmed_range(self):
        station = self.station_with_relay_clock({"A1-80": {"type": "ANTENNA"}})
        self.bus.status_cache["A1-80"] = {
            "MODE": "NORMAL",
            "INTERNAL": {"1-SINK": {"selected": False}, "status": "OK"},
        }
        self.bus.status_cache["VNA-RE"] = {"MODE": "NORMAL"}
        job = dict(
            kind="antenna", endpoint="A1-80:1", path=["VNA-RE:A", "A1-80:1"], band="B80"
        )
        station.prepare(job)
        station.read(job, 3501000)
        before = list(self.commands)
        station.prepare(job)
        station.read(job, 3502000)
        self.assertEqual(self.commands, before)
        station.read(job, 3661000)
        self.assertEqual(len(self.commands), len(before) + 2)

    def test_fallback_is_distinct_and_checks_availability(self):
        job = dict(
            path=["VNA-RE:A", "A:1"],
            band="B20",
            endpoint="A:1",
            kind="antenna",
            alternatives=[
                ["VNA-RE:A", "X:1", "X:A", "A:1"],
                ["VNA-RE:A", "Y:1", "Y:A", "A:1"],
            ],
        )
        self.station.preflight = Mock(side_effect=[UnavailableDevice("X busy"), {}])
        alternate = available_alternative(job, self.station, [job])
        self.assertEqual(alternate["fallback_for"], job["path"])
        self.assertEqual(alternate["path"], job["alternatives"][1])
        self.assertNotIn("alternatives", alternate)

    def test_explicit_rejection_overrides_matching_cached_state(self):
        def reject(*args, **kwargs):
            self.bus.device_reply = {
                "AB-D": {"INTERNAL": {"status": "INVALID", "statusmsg": "busy"}}
            }
            return True

        self.bus.send_commands_and_wait.side_effect = reject
        self.bus.wait_status.return_value = True
        with self.assertRaisesRegex(RuntimeError, "busy"):
            Station.send(
                self.station,
                "AB-D",
                "INTERNAL",
                {},
                lambda s: s.get("INTERNAL", {}).get("status") == "OK",
            )
        self.bus.wait_status.assert_not_called()

    def test_incomplete_termination_state(self):
        del self.status["INTERNAL"]["2-A"]
        with self.assertRaisesRegex(RuntimeError, "both branch states"):
            self.station.select("AB-D", None, "B20")

    @patch("daily.time.sleep")
    def test_timeout_discards_cached_result_and_returns_without_delay(self, pause):
        self.bus.status_cache[Analyzer.DATA_TOPIC] = {"f": 14175000, "SWR": 1.01}
        self.station.tune = Mock(side_effect=self.confirm_tuning)
        self.station.analyzer = Mock()

        def missing(freq):
            self.assertNotIn(Analyzer.DATA_TOPIC, self.bus.status_cache)
            pause.assert_not_called()
            return None

        self.station.active_path = ["VNA-RE:A"]
        self.station.active_band = "B20"
        self.station.analyzer.measure.side_effect = missing
        with self.assertRaisesRegex(RuntimeError, "Fresh"):
            self.station.read(
                {"band": "B20", "path": ["VNA-RE:A"], "endpoint": "AB-D:1"}, 14175000
            )
        pause.assert_not_called()


class ReplyTimingTests(unittest.TestCase):
    def test_same_frequency_requires_new_analyzer_data_for_each_input(self):
        with patch("measure_v11.mqtt.Client"), patch(
            "measure_v11.time.time", side_effect=[0, 2]
        ):
            bus = DailyBus("", 0)
        analyzer = Analyzer(bus)
        first = dict(f=14_100_000, SWR=1.05)

        def publish(topic, frequency):
            bus.store_status(Analyzer.DATA_TOPIC, first)

        bus.client.publish.side_effect = publish
        self.assertEqual(analyzer.measure(14_100_000), first)
        bus.client.publish.side_effect = None
        with patch("measure_v11.ANALYZER_TIMEOUT", 0):
            self.assertIsNone(analyzer.measure(14_100_000))

    def test_command_batch_wakes_only_after_all_replies_and_cleans_up_on_timeout(self):
        with patch("measure_v11.mqtt.Client"), patch(
            "measure_v11.time.time", side_effect=[0, 2]
        ):
            bus = DailyBus("", 0)
        commands = [("one", "TEST", "text"), ("two", "TEST", "text")]
        topics = []
        published = Event()

        def publish(topic, payload, properties):
            topics.append(properties.ResponseTopic)
            if len(topics) == len(commands):
                published.set()

        bus.client.publish.side_effect = publish
        with ThreadPoolExecutor(1) as pool, patch(
            "measure_v11.time.sleep", side_effect=AssertionError("polled")
        ):
            future = pool.submit(bus.send_commands_and_wait, commands, 2)
            self.assertTrue(published.wait(1))
            bus.rr_waiters[topics[1]](None)
            self.assertFalse(future.done())
            bus.rr_waiters[topics[0]](None)
            self.assertTrue(future.result(timeout=1))
            self.assertFalse(bus.send_commands_and_wait(commands, timeout=0))
        self.assertEqual(bus.rr_waiters, {})
        self.assertEqual(bus.client.unsubscribe.call_count, 4)

    def test_waiter_wakes_on_matching_fresh_mqtt_data(self):
        with patch("measure_v11.mqtt.Client"), patch(
            "measure_v11.time.time", side_effect=[0, 2]
        ):
            bus = DailyBus("", 0)
        frequency = 21001000
        waiting, saw_wrong = Event(), Event()

        def receive(freq, retained=False):
            message = SimpleNamespace(
                topic=Analyzer.DATA_TOPIC,
                retain=retained,
                payload=json.dumps({"f": freq}).encode(),
            )
            bus._on_message(None, None, message)

        def matches(row):
            waiting.set()
            if row.get("f") == frequency - 1000:
                saw_wrong.set()
            return row.get("f") == frequency

        with ThreadPoolExecutor(1) as pool, patch(
            "measure_v11.time.sleep", side_effect=AssertionError("polled")
        ):
            receive(frequency, retained=True)
            future = pool.submit(bus.wait_status, Analyzer.DATA_TOPIC, matches, 2)
            self.assertTrue(waiting.wait(1))
            receive(frequency - 1000)
            self.assertTrue(saw_wrong.wait(1))
            self.assertFalse(future.done())
            receive(frequency)
            self.assertTrue(future.result(timeout=1))
            self.assertTrue(bus.wait_status(Analyzer.DATA_TOPIC, matches, 0))


class DiagnosticTests(unittest.TestCase):
    def test_equal_swr_impedance_shift_and_repeat_direction(self):
        reference = dict(R=40, X=0, SWR=1.25)
        change = dict(R=62.5, X=0, SWR=1.25)
        self.assertIsNone(reflection_trigger(change, [reference] * 2))
        trigger = reflection_trigger(change, [reference] * 3)
        self.assertEqual(repeat_verdict(trigger, change), "confirmed")
        self.assertEqual(repeat_verdict(trigger, reference), "cleared")
        self.assertEqual(repeat_verdict(trigger, None), "inconclusive")
        swr = dict(metric="swr_change", original=2.2, healthy=1.6, threshold=0.3)
        self.assertEqual(repeat_verdict(swr, {"SWR": 1.1}), "inconclusive")

    def test_termination_and_through_contact_have_distinct_evidence(self):
        path = ["VNA-RE:A", "AB-B3-VNA:2", "AB-B3-VNA:A", "D:1"]
        checkpoint = dict(path=path, endpoint="D:1", kind="checkpoint")
        through = dict(path=path + ["D:A", "A:1"], endpoint="A:1", kind="antenna")
        self.assertEqual(
            components(checkpoint),
            {"Route segment VNA-RE:A → D:1 via AB-B3-VNA", "Termination D:1"},
        )
        groups = signatures([checkpoint, through], components(through))
        self.assertIn(["Route segment VNA-RE:A → D:1 via AB-B3-VNA"], groups)
        self.assertTrue(
            any("Contact D:1 → D:A" in g and "Endpoint A:1" in g for g in groups)
        )


class RunnerTests(unittest.TestCase):
    @patch("daily.time.sleep")
    @patch("daily.DailyBus")
    @patch("daily.Station")
    def test_available_detour_does_not_complete_failed_primary(
        self, factory, bus, pause
    ):
        path = ["VNA-RE:A", "T:1", "T:A", "LOAD-2KA:1"]
        alternate = ["VNA-RE:A", "S:1", "S:A", "LOAD-2KA:1"]
        job = dict(
            path=path,
            endpoint=path[-1],
            kind="reference",
            band="B20",
            frequencies=[14175000],
            alternatives=[alternate],
        )
        manifest = dict(
            jobs=[job],
            devices={k: {"type": "2x1"} for k in ("T", "S")},
            planned_connections=[],
            gaps=[],
            unqualified=[],
            uncovered=[],
        )
        args = SimpleNamespace(
            endpoint=["LOAD-2KA:1"],
            order="staged",
            allow_fallback=True,
            broker="",
            port=0,
            settle_ms=100,
            baseline=None,
            swr_delta=0.3,
            reference_limit=1.5,
            reflection_floor=0.05,
        )
        station = factory.return_value
        station.prepare.side_effect = [UnavailableDevice("T offline"), None]
        station.read.return_value = dict(f=14175000, R=50, X=0, SWR=1)
        station.writes = 3
        with patch(
            "daily.discover_catalog", return_value=(manifest, {})
        ), tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            self.assertTrue(execute(args, manifest, folder))
            run = next(folder.iterdir())
            meta = json.loads((run / "run.json").read_text())
            self.assertEqual(
                (meta["completed"], meta["failed"], meta["fallback_completed"]),
                (0, 1, 1),
            )
            self.assertEqual(meta["completeness"], "failed")
            self.assertEqual(
                len(json.loads((run / "plan.json").read_text())["jobs"]), 2
            )
            self.assertIn("availability fallback", (run / "report.html").read_text())
            self.assertEqual(meta["rf_review"]["rf_alert_tests"], 0)
            self.assertEqual(len(manifest["jobs"]), 1)


class DailyHistoryTests(unittest.TestCase):
    def test_a1_history_plot_and_diagnostic_controls_respect_windows(self):
        a1 = dict(
            kind="antenna", endpoint="A1-80:1", frequencies=[3580000, 3650000, 3660000]
        )
        load = dict(kind="reference", endpoint="LOAD-2KA:1", frequencies=[3650000])
        jobs = [
            dict(j, band="B80", path=["VNA-RE:A", "X:1", "X:A", j["endpoint"]])
            for j in (a1, load)
        ]
        with tempfile.TemporaryDirectory() as work:
            folders = []
            for day in ("2026-01-01", "2026-01-02"):
                folder = Path(work) / day
                folder.mkdir()
                folders.append(folder)
                manifest = dict(
                    jobs=jobs,
                    planned_connections=[],
                    gaps=[],
                    unqualified=[],
                    uncovered=[],
                )
                (folder / "plan.json").write_text(json.dumps(manifest))
                (folder / "run.json").write_text(
                    json.dumps(dict(start=day, state="finished", errors=[], writes=0))
                )
                rows = [
                    dict(
                        endpoint=j["endpoint"],
                        band="B80",
                        path=" -> ".join(j["path"]),
                        ts=day,
                        f=f,
                        R=50,
                        X=0,
                        SWR=12 if len(folders) == 2 and f == 3650000 else 1.1,
                    )
                    for j in jobs
                    for f in j["frequencies"]
                ]
                (folder / "measure.jsonl").write_text(
                    "".join(json.dumps(r) + "\n" for r in rows)
                )
            summary = make_report(folders[1], folders[0])
            self.assertEqual(summary["rf_alert_tests"], 1)
            report = (folders[1] / "report.html").read_text()
            detail = report.split("<strong>A1-80:1 · 80 m</strong>")[1].split(
                "Measurement points"
            )[0]
            self.assertIn("2/2 points", detail)
            self.assertIn("0.00 SWR", detail)
            self.assertIn("3500–3580 and 3660–3800 kHz", detail)
            sweep = detail.split("</figure>", 1)[0]
            self.assertEqual(sweep.count("<polyline"), 4)
            self.assertEqual(sweep.count("<circle"), 4)
            repeats = json.loads((folders[1] / "followup-plan.json").read_text())[
                "jobs"
            ]
            self.assertEqual(
                [(j["endpoint"], j["frequencies"]) for j in repeats],
                [("LOAD-2KA:1", [3650000])],
            )

    def test_same_load_same_frequency_control_is_repeated(self):
        def job(kind, intermediate):
            return dict(
                kind=kind,
                endpoint="LOAD-2KA:1",
                band="B80",
                frequencies=[3650000],
                path=[
                    "VNA-RE:A",
                    intermediate + ":1",
                    intermediate + ":A",
                    "LOAD-2KA:1",
                ],
            )

        jobs = [job("reference", "X"), job("load-route", "Y")]
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work) / "run"
            folder.mkdir()
            (folder / "plan.json").write_text(
                json.dumps(
                    dict(
                        jobs=jobs,
                        planned_connections=[],
                        gaps=[],
                        unqualified=[],
                        uncovered=[],
                    )
                )
            )
            (folder / "run.json").write_text(
                json.dumps(
                    dict(
                        start="2026-01-01T10:00:00Z",
                        state="finished",
                        errors=[],
                        writes=0,
                    )
                )
            )
            rows = [
                dict(
                    endpoint=j["endpoint"],
                    band="B80",
                    path=" -> ".join(j["path"]),
                    f=3650000,
                    SWR=v,
                    R=50,
                    X=0,
                    ts="2026-01-01",
                )
                for j, v in zip(jobs, [35, 1.1])
            ]
            (folder / "measure.jsonl").write_text(
                "".join(json.dumps(r) + "\n" for r in rows)
            )
            result = make_report(folder)
            self.assertEqual(result["high_reference_bands"], ["B80"])
            diag = json.loads((folder / "followup-plan.json").read_text())
            self.assertEqual(
                [j["path"] for j in diag["jobs"]], [j["path"] for j in jobs]
            )
            control = diag["jobs"][0]["cases"][0]["controls"][0]
            self.assertEqual(control["path"], jobs[1]["path"])
            self.assertIsNone(control["healthy"])

    def test_comparison_and_route_change(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            job = dict(
                kind="antenna",
                endpoint="A1:1",
                band="B20",
                path=["VNA-RE:A", "A1:1"],
                frequencies=[14100000, 14200000],
            )

            def write(day, values, path):
                folder = root / day
                folder.mkdir()
                test = dict(job, path=path)
                manifest = dict(
                    jobs=[test],
                    planned_connections=[],
                    gaps=[],
                    uncovered=[],
                    unqualified=[],
                )
                (folder / "plan.json").write_text(json.dumps(manifest))
                (folder / "run.json").write_text(
                    json.dumps(
                        dict(
                            start=day + "T08:00:00Z",
                            state="finished",
                            errors=[],
                            writes=0,
                        )
                    )
                )
                rows = [
                    dict(
                        endpoint=test["endpoint"],
                        band=test["band"],
                        path=" -> ".join(path),
                        ts=day,
                        f=f,
                        SWR=swr,
                        R=50,
                        X=0,
                    )
                    for f, swr in zip(job["frequencies"], values)
                ]
                (folder / "measure.jsonl").write_text(
                    "".join(json.dumps(r) + "\n" for r in rows)
                )
                return folder

            first = write("2026-01-01", [1.1, 1.2], job["path"])
            write("2026-01-02", [1.15, 1.21], job["path"])
            write("2026-01-03", [1.19, 1.23], job["path"])
            today = write("2026-01-04", [1.15, 1.8], job["path"])
            make_report(today, first)
            html = (today / "report.html").read_text()
            self.assertIn("+0.60 SWR vs accepted", html)
            self.assertIn("+0.59 SWR vs recent", html)
            repeat = json.loads((today / "followup-plan.json").read_text())
            self.assertEqual(repeat["jobs"][0]["frequencies"], [14200000])
            for day, swrs, verdict in [
                ("2026-01-07", [1.85], "confirmed"),
                ("2026-01-08", [1.2], "cleared"),
                ("2026-01-09", [], "inconclusive"),
            ]:
                folder = root / day
                folder.mkdir()
                (folder / "plan.json").write_text(json.dumps(repeat))
                (folder / "run.json").write_text(
                    json.dumps(
                        dict(
                            start=day + "T08:00:00Z",
                            state="finished",
                            errors=[],
                            writes=0,
                        )
                    )
                )
                rows = [
                    dict(
                        endpoint=job["endpoint"],
                        band="B20",
                        path=" -> ".join(job["path"]),
                        f=14200000,
                        SWR=v,
                        R=50,
                        X=0,
                        ts=day,
                    )
                    for v in swrs
                ]
                (folder / "measure.jsonl").write_text(
                    "".join(json.dumps(r) + "\n" for r in rows)
                )
                result = make_report(folder)
                self.assertEqual(result["repeats"], {verdict: 2})
                self.assertEqual(result["rf_alert_tests"], int(verdict == "confirmed"))
                self.assertFalse((folder / "followup-plan.json").exists())
            changed = write(
                "2026-01-05", [1.1, 1.8], ["VNA-RE:A", "X:1", "X:A", "A1:1"]
            )
            make_report(changed, first)
            self.assertFalse((changed / "followup-plan.json").exists())
            self.assertIn(
                "1 measured antenna sweeps await", (changed / "report.html").read_text()
            )
            partial = write("2026-01-06", [1.1], job["path"])
            make_report(partial, first)
            self.assertIn("1 incomplete", (partial / "report.html").read_text())
