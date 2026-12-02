"""Plan, run, and report a daily MATRIGS station check."""

import argparse
import fcntl
import json
import math
import os
import signal
import time
from pathlib import Path
from uuid import uuid4

from daily_plan import HF, SOURCE, VIRTUAL, cost, plan, settings
from measure_v11 import BANDS, Analyzer, MqttBus, SwitchController, utc_now
from daily_report import make_report


def save(path, data):
    tmp = path.with_name(f".{path.name}.{uuid4().hex}")
    tmp.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")
    os.replace(tmp, path)


class DailyBus(MqttBus):
    def _on_message(self, client, userdata, msg):
        if msg.topic == Analyzer.DATA_TOPIC and msg.retain:
            return
        super()._on_message(client, userdata, msg)


class Station:
    def __init__(self, bus, devices, settle, audit=None):
        self.bus = bus
        self.devices = devices
        self.switch = SwitchController(bus)
        self.analyzer = Analyzer(bus)
        self.owned = set()
        self.confirmations = {}
        self.settle = settle
        self.audit = audit
        self.writes = 0
        self.source_band = None

    def send(self, uid, field, value, predicate):
        topic = f"matrigs/0/dt/{self.devices[uid]['type']}/d/{uid}/p:set/{field}"
        payload, kind = (
            (value, "text") if isinstance(value, str) else (json.dumps(value), "json")
        )
        replied = self.bus.send_commands_and_wait([(topic, payload, kind)], timeout=2)
        confirmed = replied and self.bus.wait_status(uid, predicate, timeout=2)
        observed = self.bus.status_cache.get(uid, {}).get(field)
        if self.audit:
            print(
                json.dumps(
                    dict(
                        ts=utc_now(),
                        uid=uid,
                        field=field,
                        requested=value,
                        reply=replied,
                        confirmed=confirmed,
                        observed=observed,
                    )
                ),
                file=self.audit,
            )
        if not confirmed:
            raise RuntimeError(f"{uid} did not confirm {field}: {observed}")
        self.writes += 1

    def release(self, uids):
        errors = []
        for uid in sorted(uids):
            try:
                self.send(uid, "MODE", "NORMAL", lambda s: s.get("MODE") == "NORMAL")
                self.owned.remove(uid)
                self.confirmations.pop(uid, None)
            except RuntimeError as err:
                errors.append(str(err))
        if errors:
            raise RuntimeError("Restore failed: " + ", ".join(errors))

    def select(self, uid, pair, band):
        status = self.bus.status_cache.get(uid, {})
        internal = status.get("INTERNAL") or {}
        keys = [
            k for k, v in internal.items() if isinstance(v, dict) and "selected" in v
        ]
        if self.devices[uid]["type"] == "ANTENNA" and not keys:
            keys = ["1-SINK"]
        if pair is None and self.devices[uid]["type"] in ("2x1", "RXTX2x1"):
            expected = (
                {"1-A", "2-A"}
                if self.devices[uid]["type"] == "2x1"
                else {"RX-A", "TX-A"}
            )
            if not expected.issubset(keys):
                raise RuntimeError(f"{uid} did not report both branch states: {keys}")
        if not keys or (pair is not None and pair not in keys):
            raise RuntimeError(
                f"{uid} does not advertise requested connection {pair}: {keys}"
            )

        def matches(state):
            ports = state.get("INTERNAL") or {}
            return (
                state.get("MODE") == "TEST"
                and ports.get("status", "OK") == "OK"
                and all(
                    isinstance(ports.get(k), dict)
                    and ports[k].get("selected") is (k == pair)
                    and (
                        k != pair
                        or (
                            ports[k].get("band") == band
                            and ports[k].get("rxtx") == "RX"
                        )
                    )
                    for k in keys
                )
            )

        if not matches(status):
            body = {k: dict(selected=k == pair, rxtx="RX", band=band) for k in keys}
            self.send(uid, "INTERNAL", body, matches)
        self.confirmations[uid] = matches

    def prepare(self, job):
        wanted = settings(job, self.devices)
        for token in job["path"]:
            uid = token.split(":")[0]
            status = self.bus.status_cache.get(uid, {})
            mode = status.get("MODE")
            if (
                uid in wanted
                and uid not in self.owned
                and any(
                    isinstance(v, dict) and v.get("selected")
                    for v in (status.get("INTERNAL") or {}).values()
                )
            ):
                raise RuntimeError(f"{uid} already has an active connection")
            if mode != ("TEST" if uid in self.owned else "NORMAL"):
                raise RuntimeError(f"{uid} reported MODE {mode}")
        self.release(self.owned - wanted.keys())
        for uid, (pair, band) in wanted.items():
            if uid not in self.owned:
                self.owned.add(uid)
                self.send(uid, "MODE", "TEST", lambda s: s.get("MODE") == "TEST")
                time.sleep(0.1)
            self.select(uid, None if uid == "A1-80" else pair, band)
        time.sleep(0.025)

    def read(self, job, freq):
        band = job["band"]
        source = job["path"][0].split(":")[0]
        state = self.bus.status_cache.get(source, {})
        set_band = self.source_band != (source, band) or state.get("BANDS") != band
        self.switch.set_rtx_frequency(source, band, freq, set_band=set_band)
        if not self.bus.wait_status(
            source,
            lambda s: s.get("BANDS") == band and str(s.get("F")) == str(freq),
            timeout=1,
        ):
            raise RuntimeError(f"{source} did not confirm {band} at {freq} Hz")
        self.source_band = (source, band)
        if job["endpoint"].split(":")[0] == "A1-80":
            time.sleep(0.02)
            self.select("A1-80", None, band)
            time.sleep(0.02)
            self.select("A1-80", "1-SINK", band)
            time.sleep(0.02)
        time.sleep(self.settle)
        for uid, matches in self.confirmations.items():
            if not matches(self.bus.status_cache.get(uid, {})):
                raise RuntimeError(f"{uid} changed state during measurement")
        self.bus.status_cache.pop(Analyzer.DATA_TOPIC, None)
        try:
            reading = self.analyzer.measure(freq)
            if not reading or reading.get("f") != freq:
                raise RuntimeError("Fresh analyzer reply timed out")
            if (
                not all(
                    isinstance(reading.get(k), (int, float))
                    and math.isfinite(reading[k])
                    for k in ("SWR", "R", "X")
                )
                or reading["SWR"] < 1
            ):
                raise RuntimeError("Invalid analyzer reading")
            return dict(reading)
        finally:
            time.sleep(self.settle)


def execute(args, manifest, directory):
    folder = directory / (time.strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:6])
    folder.mkdir(parents=True)
    save(folder / "plan.json", manifest)
    meta = dict(
        start=utc_now(),
        state="running",
        errors=[],
        writes=0,
        endpoints=args.endpoint,
        settle_ms=args.settle_ms,
    )
    save(folder / "run.json", meta)
    bus = station = None
    audit = (folder / "commands.jsonl").open("x", buffering=1)
    try:
        bus = DailyBus(args.broker, args.port, False)
        station = Station(bus, manifest["devices"], args.settle_ms / 1000, audit)
        time.sleep(1)
        previous = {}
        with (folder / "measure.jsonl").open("a", buffering=1) as out:
            for stage in ("reference", "antenna", "checkpoint", "screen", "load-route"):
                pending = [
                    j
                    for j in manifest["jobs"]
                    if j["kind"] == stage
                    and (not args.endpoint or j["endpoint"] in args.endpoint)
                ]
                while pending:
                    job = min(
                        pending,
                        key=lambda j: cost(previous, settings(j, manifest["devices"])),
                    )
                    pending.remove(job)
                    base = dict(
                        kind=stage,
                        path=" -> ".join(job["path"]),
                        destination=job["endpoint"].split(":")[0],
                        endpoint=job["endpoint"],
                        band=job["band"],
                        source=job["path"][0],
                    )
                    f = None
                    try:
                        station.prepare(job)
                        for f in job["frequencies"]:
                            point = station.read(job, f)
                            print(
                                json.dumps({**point, **base, "ts": utc_now()}), file=out
                            )
                        previous = settings(job, manifest["devices"])
                    except RuntimeError as err:
                        print(
                            json.dumps(
                                {**base, "ts": utc_now(), "f": f, "error": str(err)}
                            ),
                            file=out,
                        )
                        station.release(station.owned.copy())
                        previous = {}
        meta["state"] = "finished"
    except BaseException as err:
        meta["state"] = "interrupted"
        meta["errors"].append(str(err) or type(err).__name__)
        raise
    finally:
        try:
            if station:
                station.release(station.owned.copy())
        except RuntimeError as err:
            meta["errors"].append(str(err))
            meta["state"] = "restore failed"
            raise
        finally:
            audit.close()
            if bus:
                bus.client.disconnect()
                bus.client.loop_stop()
            meta.update(end=utc_now(), writes=station.writes if station else 0)
            save(folder / "run.json", meta)
            make_report(folder, args.baseline, args.swr_delta, args.reference_limit)
            print(folder / "report.html", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="action", required=True)
    build = subs.add_parser("plan")
    build.add_argument("--diagram", default="http://10.0.10.9/diagram.xml")
    build.add_argument("--output", type=Path, required=True)
    build.add_argument(
        "--qualified", action="append", default=["AB-AMP-A:1", "AB-AMP-A:2"]
    )
    run = subs.add_parser("run")
    run.add_argument("--plan", type=Path, required=True)
    run.add_argument("--output-dir", type=Path, default=Path("data/daily"))
    run.add_argument(
        "--endpoint", action="append", help="Limit commissioning run to this UID:port"
    )
    run.add_argument(
        "--settle-ms",
        type=int,
        default=100,
        help="Additional wait before and after each reading",
    )
    report = subs.add_parser("report")
    report.add_argument("folder", type=Path)
    for sub in (build, run):
        sub.add_argument("--broker", default="10.0.10.9")
        sub.add_argument("--port", type=int, default=4883)
    for sub in (run, report):
        sub.add_argument(
            "--baseline", type=Path, help="Accepted healthy daily run directory"
        )
        sub.add_argument("--swr-delta", type=float, default=0.30)
        sub.add_argument("--reference-limit", type=float, default=1.5)
    args = parser.parse_args()
    if args.action == "plan":
        manifest = plan(args.broker, args.port, args.diagram, set(args.qualified))
        args.output.parent.mkdir(parents=True, exist_ok=True)
        save(args.output, manifest)
        print(f"{len(manifest['jobs'])} tests, {len(manifest['gaps'])} routing gaps")
        return
    if not all(
        math.isfinite(x) and x > 0 for x in (args.swr_delta, args.reference_limit)
    ):
        parser.error("Thresholds must be positive finite numbers")
    if args.action == "report":
        make_report(args.folder, args.baseline, args.swr_delta, args.reference_limit)
        return
    manifest = json.loads(args.plan.read_text())
    for job in manifest["jobs"]:
        endpoint = job["endpoint"].split(":")[0]
        if (
            job["kind"]
            not in {"reference", "antenna", "checkpoint", "screen", "load-route"}
            or endpoint in VIRTUAL
            or job["band"] not in HF
            or job["path"][0] != SOURCE
            or job["path"][-1] != job["endpoint"]
        ):
            parser.error(f"Invalid test in plan: {job['endpoint']} {job['band']}")
        lo, hi = BANDS[job["band"]]
        if not job["frequencies"] or any(
            not isinstance(f, int) or not lo <= f <= hi for f in job["frequencies"]
        ):
            parser.error(f"Invalid frequency for {job['band']}")
    if args.baseline:
        baseline_meta = json.loads((args.baseline / "run.json").read_text())
        if baseline_meta["state"] != "finished" or baseline_meta["start"] >= utc_now():
            parser.error("Choose an earlier finished run as baseline")
    if args.settle_ms < 0 or set(args.endpoint or []) - {
        j["endpoint"] for j in manifest["jobs"]
    }:
        parser.error("Invalid settling time or endpoint outside plan")

    def stop(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    with Path("/tmp/matrigs-daily.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        execute(args, manifest, args.output_dir)


if __name__ == "__main__":
    main()
