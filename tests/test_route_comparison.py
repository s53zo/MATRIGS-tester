"""Offline comparison of live-shaped routes, including acquisition and expiry."""

import fcntl
import json
import signal
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import networkx as nx
import manual_web as web
import route_comparison as compare
from tests.test_legacy_audit import OfflineBus


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.devices = {
            n: dict(type=t, bands=["*"])
            for n, t in (("VNA-RE", "VNA"), ("S", "2x1"), ("T", "2x1"), ("U", "2x1"))
        }
        self.jobs = [
            dict(
                kind="checkpoint",
                endpoint="S:1",
                band="B20",
                frequencies=[14100000],
                path=["VNA-RE:A", uid + ":1", uid + ":A", "S:1"],
            )
            for uid in ("U", "T")
        ]
        self.app = web.Measurements(
            dict(devices=self.devices, jobs=self.jobs), self.root, "offline", 0
        )
        self.ids = [web.route_id(j) for j in self.jobs]
        self.body = dict(
            id="a" * 32,
            route=self.ids[0],
            selected=self.ids,
            device="S:1",
            frequency=14100000,
        )

    def test_select_same_port_and_bypass_passthrough(self):
        plan = self.app.comparison_plan(self.ids[0], "U")
        self.assertEqual(self.ids, [r["id"] for r in plan["rows"]])
        self.assertIn("Around U", plan["rows"][1]["reason"])
        for change in (
            dict(frequency=14175000),
            dict(selected=[self.ids[1]] * 2),
            dict(device="S:2"),
            dict(selected=["retired"]),
        ):
            with self.assertRaises(ValueError):
                self.app.start_comparison(dict(self.body, **change))

    def test_tour_caps_at_five_and_splits_existing_suspects(self):
        extra = [
            dict(
                self.jobs[0],
                path=["VNA-RE:A", "U:1", "U:A", f"B{i}:1", f"B{i}:A", "S:1"],
            )
            for i in range(6)
        ]
        jobs = self.jobs + extra
        routes = {web.route_id(j): j for j in jobs}
        devices = dict(self.devices, **{f"B{i}": {"type": "2x1"} for i in range(6)})
        suspects = {"Contact U:1 → U:A", "Cable U:A → S:1"}
        rows = compare.alternatives(routes, self.ids[0], "S:1", devices, suspects)
        self.assertEqual(len({r["id"] for r in rows}), 5)
        self.assertIn("1 of 2 suspect", rows[1]["reason"])

    def test_worker_validates_paths_restores_relays_and_keeps_archives_empty(self):
        graph = nx.DiGraph()
        for job in self.jobs:
            nx.add_path(graph, job["path"])
        bus = OfflineBus()
        for uid in ("S", "T", "U"):
            bus.device_types[uid] = "2x1"
            bus.status_cache[uid] = dict(
                MODE="NORMAL",
                bands="*",
                INTERNAL={
                    "1-A": {"selected": False},
                    "2-A": {"selected": False},
                    "status": "OK",
                },
            )
        calls = []
        with patch.object(
            compare,
            "discover_catalog",
            return_value=({"devices": self.devices}, {"B20": graph}),
        ), patch.object(compare, "DailyBus", return_value=bus), patch(
            "daily.time.sleep"
        ):
            compare.acquire(
                dict(frequency=14100000, jobs=self.jobs), "offline", 0, calls.append
            )
            graph.remove_edge("T:A", "S:1")
            compare.acquire(
                dict(frequency=14100000, jobs=self.jobs), "offline", 0, calls.append
            )
        self.assertEqual(bus.analyzer_requests, [14100000] * 3)
        self.assertEqual(
            [r["reading"]["SWR"] for r in calls if "reading" in r], [1.1] * 3
        )
        self.assertIn("unavailable", calls[-1]["error"])
        self.assertTrue(
            all(bus.status_cache[u]["MODE"] == "NORMAL" for u in ("S", "T", "U"))
        )
        self.assertFalse(list(self.root.rglob("*.json*")))

    def test_shutdown_during_final_normal_command_finishes_restoration(self):
        job = dict(self.jobs[0], path=["VNA-RE:A", "S:1"])
        graph = nx.DiGraph()
        nx.add_path(graph, job["path"])
        bus = OfflineBus()
        send = bus.send_commands_and_wait
        interrupted = []

        def send_at_shutdown(commands, timeout):
            if any(payload == "NORMAL" for _, payload, _ in commands):
                interrupted.append(bus.status_cache["S"]["MODE"])
                signal.raise_signal(signal.SIGTERM)
            return send(commands, timeout)

        with patch.object(
            compare,
            "discover_catalog",
            return_value=({"devices": self.devices}, {"B20": graph}),
        ), patch.object(compare, "DailyBus", return_value=bus), patch.object(
            bus, "send_commands_and_wait", side_effect=send_at_shutdown
        ), patch(
            "daily.time.sleep"
        ), self.assertRaises(
            KeyboardInterrupt
        ):
            compare.acquire_until_stopped(
                dict(frequency=14100000, jobs=[job]), "offline", 0, lambda event: None
            )
        self.assertEqual(interrupted, ["TEST"])
        self.assertEqual(bus.status_cache["S"]["MODE"], "NORMAL")
        bus.client.disconnect.assert_called_once()
        bus.client.loop_stop.assert_called_once()

    def test_session_handoff_lock_idempotence_and_expiry(self):
        # The stand-in child uses the actual inherited lock FD and pipes.
        import subprocess
        import sys

        real_popen = subprocess.Popen

        def spawn(argv, **kwargs):
            script = """import sys,json,time,fcntl
fcntl.flock(int(sys.argv[1]),fcntl.LOCK_EX|fcntl.LOCK_NB)
p=json.load(sys.stdin)
for i,j in enumerate(p['jobs']):
 print(json.dumps(dict(index=i,reading=dict(f=p['frequency'],SWR=1+i,R=50,X=0))),flush=True)
"""
            return real_popen([sys.executable, "-c", script, argv[-1]], **kwargs)

        lockpath = self.root / "lock"
        with patch.object(compare, "STATION_LOCK", lockpath), patch.object(
            compare.subprocess, "Popen", side_effect=spawn
        ) as launch:
            with lockpath.open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                with self.assertRaises(BlockingIOError):
                    self.app.start_comparison(self.body)
            token = self.app.start_comparison(self.body)
            self.assertEqual(token, self.app.start_comparison(self.body))
            self.assertEqual(launch.call_count, 1)
            for _ in range(100):
                state = self.app.comparisons.status(token)
                if state["state"] != "running":
                    break
                time.sleep(0.01)
            self.assertEqual(state["state"], "complete")
            self.assertIn("2", state["interpretation"])
            self.assertEqual(len(state["rows"]), 2)
            self.app.comparisons.expire(token)
            with self.assertRaises(KeyError):
                self.app.comparisons.status(token)
        self.assertFalse(list(self.root.rglob("*.json*")))
