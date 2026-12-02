import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from daily import Station
from daily_plan import cost
from daily_report import make_report
from measure_v11 import Analyzer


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
        self.bus.status_cache = {"AB-D": self.status}
        self.station = Station(self.bus, {"AB-D": {"type": "2x1"}}, 0.1)
        self.station.send = Mock()

    def test_change_only_band_or_pair(self):
        self.station.select("AB-D", "1-A", "B20")
        self.station.send.assert_not_called()
        self.station.select("AB-D", "2-A", "B20")
        self.assertTrue(self.station.send.call_args.args[2]["2-A"]["selected"])
        self.assertFalse(self.station.send.call_args.args[2]["1-A"]["selected"])
        self.station.select("AB-D", "1-A", "B80")
        self.assertEqual(self.station.send.call_args.args[2]["1-A"]["band"], "B80")
        self.assertEqual(cost({"AB-D": ("1-A", "B20")}, {"AB-D": ("2-A", "B20")}), 1)

    def test_incomplete_termination_state(self):
        del self.status["INTERNAL"]["2-A"]
        with self.assertRaisesRegex(RuntimeError, "both branch states"):
            self.station.select("AB-D", None, "B20")

    @patch("daily.time.sleep")
    def test_freshness_and_settling_even_on_timeout(self, pause):
        self.bus.status_cache[Analyzer.DATA_TOPIC] = {"f": 14175000, "SWR": 1.01}
        self.station.switch = Mock()
        self.station.analyzer = Mock()

        def missing(freq):
            self.assertNotIn(Analyzer.DATA_TOPIC, self.bus.status_cache)
            self.assertEqual(pause.call_args.args, (0.1,))
            return None

        self.station.analyzer.measure.side_effect = missing
        with self.assertRaisesRegex(RuntimeError, "Fresh"):
            self.station.read(
                {"band": "B20", "path": ["VNA-RE:A"], "endpoint": "AB-D:1"}, 14175000
            )
        self.assertEqual(pause.call_count, 2)


class DailyHistoryTests(unittest.TestCase):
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
