"""Counterbalance explicit versus cached inactive state on a VNA checkpoint."""

import argparse
import fcntl
import json
import signal
import time
from pathlib import Path

from daily import DailyBus, STATION_LOCK, Station, stop_on_termination
from daily_plan import DEFAULT_DIAGRAM, SOURCE, discover_catalog
from measure_v11 import CHECKPOINT_BAND, CHECKPOINT_HZ, utc_now
from station_errors import AcquisitionError


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, default=Path("data/daily-plan.json"))
    parser.add_argument("--endpoint", default="AB-AMP-A:1")
    parser.add_argument("--band", choices=[CHECKPOINT_BAND], default=CHECKPOINT_BAND)
    parser.add_argument("--broker", default="10.0.10.9")
    parser.add_argument("--port", type=int, default=4883)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--first",
        choices=("cached", "explicit"),
        default="cached",
        help="Choose the starting condition for the four counterbalanced trials",
    )
    args = parser.parse_args()
    args.output.parent.mkdir(exist_ok=True, parents=True)
    signal.signal(signal.SIGTERM, stop_on_termination)
    with STATION_LOCK.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        diagram = (
            json.loads(args.plan.read_text()).get("diagram")
            if args.plan.exists()
            else None
        )
        plan, _ = discover_catalog(args.broker, args.port, diagram or DEFAULT_DIAGRAM)
        job = next(
            (
                j
                for j in plan["jobs"]
                if j["kind"] == "checkpoint"
                and j["endpoint"] == args.endpoint
                and j["band"] == args.band
                and j["path"][0] == SOURCE
            ),
            None,
        )
        if not job or job["frequencies"] != [CHECKPOINT_HZ]:
            parser.error("Choose a planned single-frequency VNA checkpoint")
        with args.output.open("x", buffering=1) as out:
            bus = DailyBus(args.broker, args.port, False)
            station = Station(bus, plan["devices"])
            failed = False
            try:
                time.sleep(1)
                first = args.first == "explicit"
                for i, force in enumerate((first, not first, not first, first), 1):
                    base = dict(
                        trial=i,
                        explicit_off=force,
                        endpoint=args.endpoint,
                        band=args.band,
                        path=job["path"],
                    )
                    try:
                        station.prepare(job, initialize_checkpoint=force)
                        time.sleep(0.5)
                        for sample in range(1, 5):
                            point = station.read(job, job["frequencies"][0])
                            print(
                                json.dumps(
                                    {**base, **point, "sample": sample, "ts": utc_now()}
                                ),
                                file=out,
                            )
                    except RuntimeError as err:
                        failed = True
                        print(
                            json.dumps({**base, "error": str(err), "ts": utc_now()}),
                            file=out,
                        )
                        if isinstance(err, AcquisitionError):
                            break
                    try:
                        station.release(station.owned.copy())
                    except RuntimeError as err:
                        failed = True
                        print(
                            json.dumps(
                                {
                                    **base,
                                    "event": "release_failed",
                                    "error": str(err),
                                    "remaining": sorted(station.owned),
                                    "ts": utc_now(),
                                }
                            ),
                            file=out,
                        )
                        break
                    time.sleep(0.5)
            finally:
                cleanup = dict(event="final_restore", requested=sorted(station.owned))
                try:
                    station.restore_owned()
                except RuntimeError as err:
                    cleanup["error"] = str(err)
                    failed = True
                finally:
                    try:
                        station.wait_for_relays()
                        cleanup.update(
                            restored=not station.owned,
                            remaining=sorted(station.owned),
                            ts=utc_now(),
                        )
                        print(json.dumps(cleanup), file=out, flush=True)
                    finally:
                        bus.client.disconnect()
                        bus.client.loop_stop()
            return int(failed) * 2


if __name__ == "__main__":
    raise SystemExit(main())
