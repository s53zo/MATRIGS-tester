"""Plan same-endpoint spot comparisons and acquire them without a measurement archive."""

import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import redirect_stdout

from daily import DailyBus, Station, STATION_LOCK, diagnostic_path
from daily_diagnosis import components, signatures
from daily_plan import (
    DEFAULT_DIAGRAM,
    discover_catalog,
    physical_devices,
    settings,
    relay_cost,
    uses_bypass,
)
from station_errors import AcquisitionError

TTL_SECONDS = 3600


def alternatives(routes, original, device, devices, suspects):
    base = routes[original]
    endpoint = base["endpoint"]
    through = device not in {endpoint, endpoint.partition(":")[0]}
    if through and device not in physical_devices(base):
        raise ValueError("Choose a route through the selected device.")
    options = {
        rid: j
        for rid, j in routes.items()
        if j["endpoint"] == endpoint and j["band"] == base["band"]
    }
    sections = {rid: components(j) for rid, j in options.items()}
    target = sections[original] & set(suspects)
    selected = [original]
    available = set(options) - {original}
    following = {rid: settings(j, devices) for rid, j in options.items()}
    rows = []

    def add(rid, reason):
        job = options[rid]
        rows.append(
            dict(
                id=rid,
                path=job["path"],
                reason=reason,
                crosses=device in physical_devices(job),
            )
        )

    add(
        original,
        (
            f"Original route through {device}"
            if through
            else "Original route · fresh reference reading"
        ),
    )
    while available and len(selected) < 5:
        groups = signatures(
            [options[k] for k in selected], target or sections[original]
        )
        groups = [set(group) for group in groups]

        def score(rid):
            section = sections[rid]
            gain = sum(len(g & section) * len(g - section) for g in groups)
            diversity = min(
                len(section ^ sections[k]) / len(section | sections[k])
                for k in selected
            )
            around = (
                through
                and all(device in physical_devices(options[k]) for k in selected)
                and device not in physical_devices(options[rid])
            )
            # With no narrowed suspects, make the first alternate an independent approach.
            split = gain if target or len(selected) > 1 else 0
            return (
                -int(around),
                -split,
                -diversity,
                not uses_bypass(options[rid]["path"]),
                relay_cost(following[selected[-1]], following[rid], devices),
                rid,
            )

        rid = min(available, key=score)
        available.remove(rid)
        if any(sections[rid] == sections[k] for k in selected):
            continue
        if through:
            reason = (
                "Through " if device in physical_devices(options[rid]) else "Around "
            ) + device
        elif target and 0 < len(target & sections[rid]) < len(target):
            reason = f"Crosses {len(target & sections[rid])} of {len(target)} suspect components"
        else:
            reason = "Different approach" if len(selected) == 1 else "Alternate branch"
        added = [pin for pin in options[rid]["path"] if pin not in base["path"]]
        if added:
            upstream = {pin.partition(":")[0] for pin in base["path"]}
            via = next(
                (
                    pin.partition(":")[0]
                    for pin in added
                    if pin.partition(":")[0] not in upstream
                ),
                added[0],
            )
            reason += " via " + via
        add(rid, reason)
        selected.append(rid)
    return rows


def interpret(rows, antenna, limit):
    completed = [r for r in rows if "reading" in r]
    if len(completed) < 2:
        return "At least two successful routes are needed for a comparison."
    swrs = [r["reading"]["SWR"] for r in completed]
    if antenna:
        return f"Antenna SWR ranged from {min(swrs):.3f} to {max(swrs):.3f} at the same frequency. Compare the approaches before attributing a change to the antenna."
    high = [r for r in completed if r["reading"]["SWR"] > limit]
    passing = [r for r in completed if r["reading"]["SWR"] <= limit]
    if not high:
        return f"All measured routes were within the {limit:g} SWR limit."
    if len(high) == len(completed):
        return "Every measured route was high. Inspect what those paths share, including the termination and its feed."

    # Name hardware present on every high path and absent on every passing path.
    def units(row):
        return {pin.partition(":")[0] for pin in row["path"]}

    different = set.intersection(*(units(r) for r in high)) - set.union(
        *(units(r) for r in passing)
    )
    # Preserve path order so the operator can follow the differing section.
    names = list(
        dict.fromkeys(
            pin.partition(":")[0]
            for pin in high[0]["path"]
            if pin.partition(":")[0] in different
        )
    )
    label = (
        "High SWR on "
        + ("route " if len(high) == 1 else "routes ")
        + ", ".join(str(r["number"]) for r in high)
        + "."
    )
    if 0 < len(names) <= 4:
        return (
            label
            + " Only the high paths crossed "
            + " → ".join(names)
            + ". Check this section and its connections."
        )
    return label + " Compare the differing contacts and cables with the passing routes."


def acquire(plan, broker, port, emit, check_stop=lambda: None):
    catalog, graphs = discover_catalog(
        broker, port, plan.get("diagram") or DEFAULT_DIAGRAM
    )
    check_stop()
    bus = DailyBus(broker, port, False)
    try:
        station = Station(bus, catalog["devices"])
        try:
            time.sleep(1)
            for index, job in enumerate(plan["jobs"]):
                check_stop()
                if not diagnostic_path(job, catalog["devices"], graphs):
                    emit(
                        dict(
                            index=index,
                            error="Route unavailable in the current topology.",
                        )
                    )
                    continue
                try:
                    station.prepare(job)
                    check_stop()
                    reading = station.read(job, plan["frequency"])
                except AcquisitionError:
                    raise
                except RuntimeError as err:
                    emit(dict(index=index, error=str(err)))
                    station.restore_owned()
                else:
                    emit(
                        dict(
                            index=index,
                            reading={k: reading[k] for k in ("f", "SWR", "R", "X")},
                        )
                    )
        finally:
            try:
                station.restore_owned()
            finally:
                station.wait_for_relays()
    finally:
        bus.client.disconnect()
        bus.client.loop_stop()


def acquire_until_stopped(plan, broker, port, emit):
    # Signals must never unwind an in-flight relay command or interrupt restoration.
    stopped = False

    def request_stop(signum, frame):
        nonlocal stopped
        stopped = True

    def check_stop():
        if stopped:
            raise KeyboardInterrupt("Measurement interrupted.")

    previous = {
        sig: signal.signal(sig, request_stop) for sig in (signal.SIGTERM, signal.SIGINT)
    }
    try:
        acquire(plan, broker, port, emit, check_stop)
        check_stop()
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


class Sessions:
    """The HTTP server holds results in RAM. The independent worker owns the station lock."""

    def __init__(self):
        self.guard = threading.Lock()
        self.entries = {}

    def existing(self, token, body):
        with self.guard:
            entry = self.entries.get(token)
            if entry and entry["request"] != body:
                raise ValueError("This request ID belongs to another comparison.")
            return entry is not None

    def start(self, token, body, plan, broker, port):
        with self.guard:
            if token in self.entries:
                if self.entries[token]["request"] != body:
                    raise ValueError("This request ID belongs to another comparison.")
                return token
            with STATION_LOCK.open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                child = subprocess.Popen(
                    [
                        sys.executable,
                        "-B",
                        __file__,
                        broker,
                        str(port),
                        str(lock.fileno()),
                    ],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    text=True,
                    pass_fds=(lock.fileno(),),
                )
            entry = dict(
                request=body,
                state="running",
                error=None,
                rows=plan["rows"],
                endpoint=plan["jobs"][0]["endpoint"],
                frequency=plan["frequency"],
                interpretation="",
            )
            self.entries[token] = entry
            threading.Thread(
                target=self.collect, args=(child, token, plan), daemon=True
            ).start()
        return token

    def collect(self, child, token, plan):
        error = None
        try:
            with child.stdin:
                json.dump(plan, child.stdin)
            with child.stdout:
                for line in child.stdout:
                    event = json.loads(line)
                    if "fatal" in event:
                        error = event["fatal"]
                    else:
                        index = event.pop("index")
                        with self.guard:
                            self.entries[token]["rows"][index].update(event)
        except (OSError, ValueError, KeyError, IndexError) as err:
            error = str(err)
        finally:
            status = child.wait()
            with self.guard:
                entry = self.entries[token]
                entry["error"] = error or (
                    "Comparison worker stopped." if status else None
                )
                for row in entry["rows"]:
                    if "reading" not in row and "error" not in row:
                        row["error"] = "No reading before the worker stopped."
                entry["state"] = "failed" if entry["error"] else "complete"
                entry["interpretation"] = interpret(
                    entry["rows"], plan["jobs"][0]["kind"] == "antenna", plan["limit"]
                )
            timer = threading.Timer(TTL_SECONDS, self.expire, args=(token,))
            timer.daemon = True
            timer.start()

    def expire(self, token):
        with self.guard:
            self.entries.pop(token, None)

    def status(self, token):
        with self.guard:
            if token not in self.entries:
                raise KeyError(token)
            return {
                k: ([dict(r) for r in v] if k == "rows" else v)
                for k, v in self.entries[token].items()
                if k != "request"
            }


if __name__ == "__main__":

    def emit(event):
        print(json.dumps(event, allow_nan=False), file=sys.__stdout__, flush=True)

    try:
        with os.fdopen(int(sys.argv[3]), "rb") as lock:
            if not os.path.samestat(os.fstat(lock.fileno()), STATION_LOCK.stat()):
                raise ValueError("Wrong station lock.")
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with redirect_stdout(sys.stderr):
                acquire_until_stopped(
                    json.load(sys.stdin), sys.argv[1], int(sys.argv[2]), emit
                )
    except (Exception, KeyboardInterrupt) as err:
        emit(dict(fatal=str(err) or "Measurement interrupted."))
        sys.exit(1)
