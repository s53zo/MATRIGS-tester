import fcntl
import json
import sys
import unittest
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Condition
from unittest.mock import Mock, patch

import commission_checkpoint
import daily
import measure_v11


class OfflineBus:
    def __init__(self):
        self.device_types = {"VNA-RE": "VNA", "A1-80": "ANTENNA", "S": "2x1"}
        self.status_cache = {
            daily.ROUTED: {},
            "VNA-RE": {"MODE": "NORMAL", "bands": "*"},
            "A1-80": {"MODE": "NORMAL", "bands": "B80"},
            "S": {
                "MODE": "NORMAL",
                "bands": "*",
                "INTERNAL": {
                    "1-A": {"selected": False},
                    "2-A": {"selected": False},
                    "status": "OK",
                },
            },
            "unrelated": {"MODE": "TEST", "bands": "*"},
        }
        self.status_changed = Condition()
        self.device_reply = None
        self.commands = []
        self.analyzer_requests = []
        self.restore_failures = 0
        self.client = Mock()
        self.client.publish.side_effect = self.publish

    def publish(self, topic, value):
        if topic == measure_v11.Analyzer.CMD_TOPIC:
            self.analyzer_requests.append(int(value))
            self.status_cache[measure_v11.Analyzer.DATA_TOPIC] = dict(
                f=int(value), SWR=1.1, R=50, X=0
            )
        else:
            assert topic.startswith("matrigs/0/dt/VNA/d/VNA-RE/p:set/")
            self.status_cache["VNA-RE"][topic.rsplit("/", 1)[-1]] = value

    def wait_status(self, uid, predicate, timeout):
        return predicate(self.status_cache.get(uid, {}))

    def send_commands_and_wait(self, commands, timeout):
        for topic, payload, kind in commands:
            uid, _, field = topic.split("/d/")[1].split("/")
            value = json.loads(payload) if kind == "json" else payload
            self.commands.append((uid, field, deepcopy(value)))
            if value == "NORMAL" and self.restore_failures:
                self.restore_failures -= 1
                return False
            if field == "INTERNAL":
                value = dict(value, status="OK")
            elif field == "MODE" and value == "NORMAL":
                for state in self.status_cache[uid].get("INTERNAL", {}).values():
                    if isinstance(state, dict):
                        state["selected"] = False
            self.status_cache[uid][field] = value
            self.device_reply = {uid: {field: value}}
        return True


class LegacyAuditTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(TemporaryDirectory()))
        self.lock = self.root / "station.lock"
        self.path = self.root / "input.csv"
        self.bus = OfflineBus()
        self.factory = stack.enter_context(
            patch.object(daily, "DailyBus", return_value=self.bus)
        )
        stack.enter_context(patch.object(daily, "STATION_LOCK", self.lock))
        stack.enter_context(patch("daily.time.sleep"))

    def write(self, dest="A1-80", terminal="A1-80:1", source="VNA-RE:A", port="1"):
        self.path.write_text(
            f"Destination,DESTPORT,Path\n{dest},{port},{source} -> {terminal}\n"
        )

    def run_csv(self, freq=None):
        measure_v11.run(self.path, "offline", 0, self.root / "out", False, False, freq)

    def test_station_lock_and_empty_input_stop_before_mqtt(self):
        self.write()
        with self.lock.open("a") as owner:
            fcntl.flock(owner, fcntl.LOCK_EX)
            with self.assertRaisesRegex(RuntimeError, "already in use"):
                self.run_csv()
        self.path.write_text("Antenna,Path\n")
        with self.assertRaisesRegex(ValueError, "No eligible"):
            self.run_csv()
        self.factory.assert_not_called()

    def test_import_validates_destination_terminal_and_source(self):
        for dest, terminal, port in [
            ("A1-80:2", "A1-80:1", "1"),
            ("A1-80", "S:1", "1"),
            ("A1-80", "A1-80:2", "2"),
            ("A1-80", "A1-80:1", "2"),
        ]:
            with self.subTest(dest=dest, terminal=terminal, port=port):
                self.write(dest, terminal, port=port)
                with self.assertRaises(ValueError):
                    self.run_csv()
        self.write(source="RTX-A1:A")
        with self.assertRaisesRegex(ValueError, "No eligible"):
            self.run_csv()
        self.factory.assert_not_called()

    def test_both_a1_spellings_use_the_supported_grid_and_relay_sequence(self):
        expected = measure_v11.band_frequencies("B80", True, endpoint="A1-80")
        self.assertEqual(len(expected), 36)
        for dest in ("A1-80", "A1-80:1"):
            with self.subTest(dest=dest):
                self.write(dest)
                self.bus.commands.clear()
                self.bus.analyzer_requests.clear()
                self.run_csv()
                self.assertEqual(self.bus.analyzer_requests, expected)
                selected = [
                    value["1-SINK"]["selected"]
                    for uid, field, value in self.bus.commands
                    if uid == "A1-80" and field == "INTERNAL"
                ]
                self.assertIn(
                    selected,
                    ([False, True] * 4, [True, False, True, False, True, False, True]),
                )
                self.assertEqual(self.bus.commands[-1], ("A1-80", "MODE", "NORMAL"))
                self.assertFalse(
                    any(uid == "unrelated" for uid, _, _ in self.bus.commands)
                )
                self.assertEqual(self.bus.status_cache["unrelated"]["MODE"], "TEST")
                self.bus.analyzer_requests.clear()
                self.run_csv(3_660_000)
                self.assertEqual(self.bus.analyzer_requests, [3_660_000])
                before = self.factory.call_count
                with self.assertRaisesRegex(ValueError, "No eligible"):
                    self.run_csv(3_650_000)
                self.assertEqual(self.factory.call_count, before)

    def test_busy_member_and_empty_grid_issue_no_commands(self):
        self.write()
        self.bus.status_cache["A1-80"]["MODE"] = "TEST"
        with self.assertRaisesRegex(RuntimeError, "1 measurement route"):
            self.run_csv()
        self.assertEqual(self.bus.commands, [])
        self.bus.status_cache["A1-80"]["MODE"] = "NORMAL"
        with patch.object(
            measure_v11, "band_frequencies", return_value=[]
        ), self.assertRaisesRegex(ValueError, "Empty measurement frequency grid"):
            self.run_csv()
        self.assertEqual(self.bus.commands, [])
        self.assertEqual(self.bus.analyzer_requests, [])

    def test_checkpoint_capability_and_frequency(self):
        self.write("S", "S:1")
        with self.assertRaisesRegex(ValueError, "No eligible"):
            self.run_csv(14_175_000)
        self.assertEqual(self.bus.commands, [])
        self.run_csv()
        self.assertEqual(self.bus.analyzer_requests, [14_100_000])
        self.assertIn(("S", "MODE", "TEST"), self.bus.commands)
        self.assertIn(("S", "MODE", "NORMAL"), self.bus.commands)

    def test_commission_persists_transient_and_unresolved_cleanup(self):
        plan = dict(
            devices={"S": {"type": "2x1"}},
            jobs=[
                dict(
                    kind="checkpoint",
                    endpoint="S:1",
                    band="B20",
                    frequencies=[14_100_000],
                    path=["VNA-RE:A", "S:1"],
                )
            ],
        )
        for failures, remaining in [(1, []), (3, ["S"])]:
            with self.subTest(failures=failures), ExitStack() as stack:
                bus = OfflineBus()
                bus.restore_failures = failures
                output = self.root / f"{failures}.jsonl"
                receipts_at_disconnect = []
                bus.client.disconnect.side_effect = (
                    lambda: receipts_at_disconnect.extend(
                        json.loads(line) for line in output.read_text().splitlines()
                    )
                )
                stack.enter_context(
                    patch.object(commission_checkpoint, "STATION_LOCK", self.lock)
                )
                stack.enter_context(
                    patch.object(commission_checkpoint, "DailyBus", return_value=bus)
                )
                stack.enter_context(
                    patch.object(
                        commission_checkpoint,
                        "discover_catalog",
                        return_value=(plan, {}),
                    )
                )
                stack.enter_context(
                    patch.object(commission_checkpoint.signal, "signal")
                )
                stack.enter_context(
                    patch.object(
                        sys,
                        "argv",
                        [
                            "commission",
                            "--endpoint",
                            "S:1",
                            "--output",
                            str(output),
                            "--plan",
                            str(self.root / "absent"),
                        ],
                    )
                )
                self.assertEqual(commission_checkpoint.main(), 2)
                self.assertEqual(len(bus.analyzer_requests), 4)
                self.assertEqual(receipts_at_disconnect[-2]["event"], "release_failed")
                final = receipts_at_disconnect[-1]
                self.assertEqual(
                    (final["event"], final["requested"]), ("final_restore", ["S"])
                )
                self.assertEqual(
                    (final["restored"], final["remaining"]), (not remaining, remaining)
                )
                self.assertEqual(
                    bus.commands.count(("S", "MODE", "NORMAL")), 1 + min(failures, 2)
                )
