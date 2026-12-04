"""Plan, run, and report a daily MATRIGS station check."""

import argparse
import fcntl
import json
import math
import os
import signal
import time
from collections import Counter
from contextlib import nullcontext
from pathlib import Path
from statistics import median as sample_median
from uuid import uuid4

from daily_diagnosis import (
    isolate_route,
    reconcile_cases,
    reflection_trigger,
    repeat_verdict,
)
from station_errors import AcquisitionError
from relay_switching import RelayModel, a1_rx_pattern
from daily_plan import (
    DEFAULT_DIAGRAM,
    SOURCE,
    VIRTUAL,
    candidate_routes,
    connection_coverage,
    coverage_plan,
    discover_catalog,
    order_visits,
    terminated_input,
    excluded_selector,
    physical_devices,
    plan,
    settings,
    switching_distances,
    transitions,
    uses_bypass,
    physical_path,
    recovery_path,
)
from measure_v11 import (
    A1_80_COVERAGE,
    BANDS,
    CHECKPOINT_BAND,
    CHECKPOINT_HZ,
    CHECKPOINT_KINDS,
    Analyzer,
    MqttBus,
    band_frequencies,
    measurement_frequency_supported,
    utc_now,
)
from daily_report import (
    complete,
    key,
    make_report,
    records,
    station_history,
    weekly_medians,
    accepted_baseline,
)


def save(path, data):
    tmp = path.with_name(f".{path.name}.{uuid4().hex}")
    tmp.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")
    os.replace(tmp, path)


def save_catalog(path, snapshot):
    if path.is_file():
        prior = json.loads(path.read_text())
        expected = {
            tuple(p)
            for field in ("required_measurements", "lost_measurements")
            for p in prior.get(field, ())
            if not excluded_selector(p[0])
        }
        current = set(map(tuple, snapshot["required_measurements"]))
        snapshot["lost_measurements"] = [list(p) for p in sorted(expected - current)]
    save(path, snapshot)


ROUTED = "matrigs/0/internals"
STATION_LOCK = Path("/tmp/matrigs-daily.lock")
DEFAULT_SETTLE_MS = 50


class UnsupportedFrequency(ValueError):
    pass


def a1_rx_range(frequency):
    if not measurement_frequency_supported("A1-80", frequency):
        raise UnsupportedFrequency(
            f"A1-80 cannot be measured at {frequency} Hz. Use {A1_80_COVERAGE}."
        )
    return a1_rx_pattern(frequency)


def assumed_a1_selection(uid, internal):
    """The VNA test can use A1-80's selected sink despite its missing-source error."""
    if uid != "A1-80" or not isinstance(internal, dict):
        return False
    sink = internal.get("1-SINK")
    return (
        internal.get("status") == "INVALID"
        and internal.get("statusmsg")
        == [{"uid": "A1-80", "msg": "no frequency for undefined"}]
        and isinstance(sink, dict)
        and sink.get("selected") is True
        and sink.get("band") == "B80"
        and sink.get("rxtx") == "RX"
    )


class UnavailableDevice(RuntimeError):
    pass


class RejectedSetting(RuntimeError):
    def __init__(self, uid, field, detail):
        super().__init__(f"{uid} did not confirm {field}: {detail}")
        self.uid = uid
        self.field = field


class DailyBus(MqttBus):
    def __init__(self, host, port, debug=False):
        self.device_reply = None
        super().__init__(host, port, debug)
        self.client.subscribe(ROUTED)

    def _on_message(self, client, userdata, msg):
        if msg.topic in self.rr_waiters:
            try:
                self.device_reply = json.loads(msg.payload)
            except ValueError:
                self.device_reply = None
        if msg.topic == ROUTED:
            try:
                value = json.loads(msg.payload)
            except ValueError:
                value = None
            self.store_status(ROUTED, value if isinstance(value, dict) else None)
            return
        if msg.topic == Analyzer.DATA_TOPIC and msg.retain:
            return
        super()._on_message(client, userdata, msg)


class Station:
    def __init__(self, bus, devices, settle=DEFAULT_SETTLE_MS / 1000, audit=None):
        self.bus = bus
        self.devices = devices
        self.analyzer = Analyzer(bus)
        self.relay_model = RelayModel(devices)
        self.owned = set()
        self.pending_acquisitions = set()
        self.confirmations = {}
        self.settle = settle
        self.audit = audit
        self.writes = 0
        self.a1_range = None
        self.relay_ready_at = {}
        self.active_path = []
        self.active_band = None
        self.requested_tuning = None

    def wait_for_relays(self, uid=None):
        # Independent devices can settle in parallel. RF acquisition waits for
        # the last switch, including one released from the previous path.
        if uid is None:
            ready = max(self.relay_ready_at.values(), default=0)
        else:
            ready = self.relay_ready_at.get(uid, 0)
        remaining = ready - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)

    def send(self, uid, field, value, predicate):
        topic = f"matrigs/0/dt/{self.devices[uid]['type']}/d/{uid}/p:set/{field}"
        payload, kind = (
            (value, "text") if isinstance(value, str) else (json.dumps(value), "json")
        )
        self.wait_for_relays(uid)
        restoring = field == "MODE" and value == "NORMAL"
        if restoring:
            self.check_route_available([uid])
            mode = self.bus.status_cache.get(uid, {}).get("MODE")
            if uid not in self.owned or (
                mode != "TEST"
                and not (mode == "NORMAL" and uid in self.pending_acquisitions)
            ):
                raise UnavailableDevice(f"{uid} is no longer owned in TEST")
        else:
            self.check_modes(self.active_path)
            if self.requested_tuning is not None:
                self.check_tuning(*self.requested_tuning)
            if field == "MODE" and value == "TEST":
                internal = self.bus.status_cache.get(uid, {}).get("INTERNAL") or {}
                if any(
                    isinstance(v, dict) and v.get("selected") for v in internal.values()
                ):
                    raise UnavailableDevice(f"{uid} already has an active connection")
                # Track even an unacknowledged acquisition, but only once it can be sent.
                self.owned.add(uid)
                self.pending_acquisitions.add(uid)
        self.bus.device_reply = None
        try:
            replied = self.bus.send_commands_and_wait(
                [(topic, payload, kind)], timeout=2
            )
            reply = self.bus.device_reply
            changes = reply.get(uid) if isinstance(reply, dict) else None
            state = self.bus.status_cache.get(uid, {})
            internal = changes.get("INTERNAL") if isinstance(changes, dict) else None
            assumed = field == "INTERNAL" and assumed_a1_selection(uid, internal)
            confirmed = bool(
                replied
                and isinstance(changes, dict)
                and field in changes
                and (
                    field != "INTERNAL"
                    or (isinstance(internal, dict) and internal.get("status") == "OK")
                    or assumed
                )
                and predicate({**state, **changes})
                and self.bus.wait_status(uid, predicate, timeout=2)
            )
        finally:
            # A missing acknowledgement can also follow a physical switch.
            if uid not in VIRTUAL:
                self.relay_ready_at[uid] = time.monotonic() + self.settle
        observed = self.bus.status_cache.get(uid, {}).get(field)
        if self.audit:
            entry = dict(
                ts=utc_now(),
                uid=uid,
                field=field,
                requested=value,
                reply=replied,
                reply_state=changes,
                confirmed=confirmed,
                observed=observed,
            )
            if assumed and confirmed:
                entry["confirmation_basis"] = "assumed from A1-80 sink selection"
            print(json.dumps(entry), file=self.audit)
        if not confirmed:
            detail = (
                changes.get(field)
                if isinstance(changes, dict) and field in changes
                else observed
            )
            raise RejectedSetting(uid, field, detail)
        self.writes += 1
        if field == "MODE":
            self.pending_acquisitions.discard(uid)

    def release(self, uids):
        if uids:
            self.active_band = None
        errors = []
        for uid in sorted(uids):
            try:
                mode = self.bus.status_cache.get(uid, {}).get("MODE")
                if mode == "TEST" or (
                    mode == "NORMAL" and uid in self.pending_acquisitions
                ):
                    self.send(
                        uid, "MODE", "NORMAL", lambda s: s.get("MODE") == "NORMAL"
                    )
                elif mode != "NORMAL":
                    raise RuntimeError(f"{uid} left TEST with mode {mode}")
                self.owned.remove(uid)
                self.confirmations.pop(uid, None)
                if uid == "A1-80":
                    self.a1_range = None
            except RuntimeError as err:
                errors.append(str(err))
        if errors:
            raise RuntimeError("Restore failed: " + ", ".join(errors))

    def restore_owned(self):
        for attempt in range(2):
            try:
                self.release(self.owned.copy())
                return
            except RuntimeError:
                if attempt:
                    raise

    def select(self, uid, pair, band, *, force=False):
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
                and (
                    ports.get("status", "OK") == "OK"
                    or assumed_a1_selection(uid, ports)
                )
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

        if force or not matches(status):
            body = {k: dict(selected=k == pair, rxtx="RX", band=band) for k in keys}
            self.send(uid, "INTERNAL", body, matches)
        self.confirmations[uid] = matches

    def check_route_available(self, path):
        routed = self.bus.status_cache.get(ROUTED)
        if routed is None:
            raise AcquisitionError("Missing station route occupancy")
        for uid in {token.split(":")[0] for token in path}:
            for connection in routed.get(uid, {}).values():
                sources = connection.get("source", [])
                if sources:
                    if uid == "VNA-RE":
                        raise AcquisitionError(f"VNA-RE in use by {', '.join(sources)}")
                    raise UnavailableDevice(f"{uid} in use by {', '.join(sources)}")

    def check_modes(self, path):
        self.check_route_available(path)
        for uid in dict.fromkeys(pin.split(":")[0] for pin in path):
            mode = self.bus.status_cache.get(uid, {}).get("MODE")
            if mode != ("TEST" if uid in self.owned else "NORMAL"):
                error = AcquisitionError if uid == "VNA-RE" else UnavailableDevice
                raise error(f"{uid} reported MODE {mode}")

    def preflight(self, job):
        if job["path"][0] != SOURCE:
            raise ValueError("Only VNA-RE can make measurements")
        if any(
            self.devices.get(pin.split(":")[0], {}).get("type") == "RTX"
            for pin in job["path"]
        ):
            raise ValueError("A measurement path cannot contain a QSO transceiver")
        self.check_modes(job["path"])
        wanted = settings(job, self.devices)
        for token in job["path"]:
            uid = token.split(":")[0]
            status = self.bus.status_cache.get(uid, {})
            if (
                uid in wanted
                and uid not in self.owned
                and any(
                    isinstance(v, dict) and v.get("selected")
                    for v in (status.get("INTERNAL") or {}).values()
                )
            ):
                raise UnavailableDevice(f"{uid} already has an active connection")
        return wanted

    def current_settings(self):
        current = {}
        for uid in self.owned:
            ports = self.bus.status_cache.get(uid, {}).get("INTERNAL") or {}
            current[uid] = next(
                (
                    (pair, state.get("band"))
                    for pair, state in ports.items()
                    if isinstance(state, dict) and state.get("selected")
                ),
                (None, None),
            )
        return current

    def switching_cost(self, job, *, frequency=None):
        previous = self.relay_model.state(
            self.current_settings(),
            current_a1=int(self.a1_range, 2) if self.a1_range else None,
        )
        target = self.relay_model.state(
            settings(job, self.devices),
            job["frequencies"] if frequency is None else [frequency],
        )
        return self.relay_model.transition(previous, target)

    def prepare(self, job, *, initialize_checkpoint=False):
        self.active_band = None
        wanted = self.preflight(job)
        self.active_path = job["path"]
        self.release(self.owned - wanted.keys())
        entering = wanted.keys() - self.owned
        # Reserve independent devices first so their MODE changes settle together.
        for uid in wanted:
            if uid in entering:
                self.send(uid, "MODE", "TEST", lambda s: s.get("MODE") == "TEST")
        for uid in sorted(wanted, key=lambda uid: uid in entering):
            pair, band = wanted[uid]
            if (
                uid == "A1-80"
                and uid not in entering
                and self.a1_range is not None
                and self.confirmations[uid](self.bus.status_cache.get(uid, {}))
            ):
                # The antenna and its settled range stay selected across upstream detours.
                continue
            self.select(
                uid,
                None if uid == "A1-80" else pair,
                band,
                force=uid in entering and initialize_checkpoint and pair is None,
            )
            if uid == "A1-80":
                self.a1_range = None
        self.active_band = job["band"]

    def tune(self, freq, band):
        source = "VNA-RE"
        base = "matrigs/0/dt/VNA/d/VNA-RE/p:set/"
        if self.bus.status_cache.get(source, {}).get("BANDS") != band:
            self.check_modes(self.active_path)
            self.bus.client.publish(base + "BANDS", band)
        self.check_modes(self.active_path)
        self.bus.client.publish(base + "F", str(freq))
        if not self.bus.wait_status(
            source,
            lambda s: str(s.get("F")) == str(freq) and s.get("BANDS") == band,
            timeout=1,
        ):
            raise AcquisitionError(f"VNA-RE did not confirm {freq} Hz on {band}")

    def read(self, job, freq):
        if job["path"][0] != SOURCE:
            raise ValueError("Only VNA-RE can make measurements")
        if job.get("kind") in CHECKPOINT_KINDS and (
            job["band"] != CHECKPOINT_BAND or freq != CHECKPOINT_HZ
        ):
            raise UnsupportedFrequency(
                f"Terminated 2x1 inputs require {CHECKPOINT_HZ // 1000} kHz."
            )
        relay_range = a1_rx_range(freq) if job["endpoint"] == "A1-80:1" else None
        if self.active_path != job["path"] or self.active_band != job["band"]:
            raise UnavailableDevice("This measurement route has not been prepared")
        for attempt in range(2):
            self.verify(job)
            try:
                return self.acquire(job, freq, relay_range)
            except AcquisitionError:
                if attempt:
                    raise
            finally:
                self.requested_tuning = None

    def acquire(self, job, freq, relay_range):
        self.tune(freq, job["band"])
        self.requested_tuning = (freq, job["band"])
        self.verify(job, freq)
        if relay_range is not None and self.a1_range != relay_range:
            self.select("A1-80", None, job["band"])
            self.select("A1-80", "1-SINK", job["band"])
            self.a1_range = relay_range
        self.wait_for_relays()
        self.verify(job, freq)
        self.bus.status_cache.pop(Analyzer.DATA_TOPIC, None)
        reading = self.analyzer.measure(freq)
        if not reading or reading.get("f") != freq:
            raise AcquisitionError("Fresh analyzer reply timed out")
        if (
            not all(
                isinstance(reading.get(k), (int, float)) and math.isfinite(reading[k])
                for k in ("SWR", "R", "X")
            )
            or reading["SWR"] < 1
        ):
            raise AcquisitionError("Invalid analyzer reading")
        self.verify(job, freq)
        result = dict(reading)
        if relay_range is not None:
            internal = self.bus.status_cache["A1-80"].get("INTERNAL")
            result["confirmation_basis"] = (
                "assumed from A1-80 sink selection"
                if assumed_a1_selection("A1-80", internal)
                else "controller confirmation"
            )
        return result

    def verify(self, job, freq=None):
        self.check_modes(job["path"])
        if freq is not None:
            self.check_tuning(freq, job["band"])
        for uid, matches in self.confirmations.items():
            if not matches(self.bus.status_cache.get(uid, {})):
                raise RuntimeError(f"{uid} changed state during measurement")

    def check_tuning(self, freq, band):
        source = self.bus.status_cache.get("VNA-RE", {})
        if str(source.get("F")) != str(freq) or source.get("BANDS") != band:
            raise AcquisitionError(
                f"VNA-RE tuning changed during measurement at {freq} Hz"
            )


def available_alternative(job, station, jobs):
    used = {(j["band"], tuple(j["path"])) for j in jobs}
    for path in sorted(job.get("alternatives", []), key=lambda p: not uses_bypass(p)):
        if (
            (job["band"], tuple(path)) in used
            or path[0] != SOURCE
            or path[-1] != job["endpoint"]
        ):
            continue
        alternate = dict(job, path=path, fallback_for=job["path"])
        alternate.pop("alternatives")
        try:
            station.preflight(alternate)
        except UnavailableDevice:
            continue
        return alternate
    return None


def prepare_run_plan(manifest, endpoints):
    def eligible_jobs(source):
        jobs = []
        for job in source:
            if job.get("fallback_for"):
                continue
            if job.get("kind") in {"screen", "checkpoint"}:
                if not terminated_input(manifest.get("devices", {}), job["endpoint"]):
                    if endpoints and job["endpoint"] in endpoints:
                        raise ValueError(
                            f"{job['endpoint']} is not a terminated physical 2x1 input"
                        )
                    continue
                job = dict(job, kind="checkpoint")
            if job["endpoint"] == "A1-80:1":
                # Preserve the sample frequencies shared with the original daily sweep.
                if manifest.get("purpose") != "diagnostic" and job[
                    "frequencies"
                ] == band_frequencies("B80", True):
                    job = dict(
                        job,
                        frequencies=band_frequencies(
                            "B80", True, endpoint=job["endpoint"]
                        ),
                    )
                elif not endpoints or job["endpoint"] in endpoints:
                    for f in job["frequencies"]:
                        a1_rx_range(f)
            jobs.append(job)
        return jobs

    result = dict(manifest, jobs=eligible_jobs(manifest["jobs"]))
    if "route_catalog" in manifest and not endpoints:
        result["route_catalog"] = eligible_jobs(manifest["route_catalog"])
    return result


def check_weekly_reading(station, job, point, reference):
    if reference is None:
        return
    low, high = reference * 0.8, reference * 1.2
    comparison = point["weekly"] = {"median": reference, "status": "within range"}
    if low <= point["SWR"] <= high:
        return
    comparison["status"] = "repeat incomplete"
    repeat = station.read(job, point["f"])
    comparison["repeat"] = {**repeat, "ts": utc_now()}
    if low <= repeat["SWR"] <= high:
        comparison["status"] = "cleared on repeat"
    elif (repeat["SWR"] > high) == (point["SWR"] > high):
        comparison["status"] = "review"
    else:
        comparison["status"] = "inconclusive"


def check_coverage_point(
    station,
    job,
    point,
    median,
    limit,
    *,
    accepted=None,
    history=(),
    delta=0.3,
    reflection_floor=0.05,
):
    load_alarm = job["kind"] != "antenna" and point["SWR"] > limit
    if load_alarm:
        point["load_check"] = dict(limit=limit, confirmed=None)
    checks = []
    for label, healthy in (
        ("accepted", accepted and accepted["SWR"]),
        (
            "recent",
            sample_median(p["SWR"] for p in history) if len(history) >= 3 else None,
        ),
    ):
        if healthy is not None and abs(point["SWR"] - healthy) >= delta:
            checks.append(
                dict(
                    metric="swr_change",
                    reference=label,
                    healthy=healthy,
                    original=point["SWR"],
                    threshold=delta,
                    status="inconclusive",
                )
            )
    reflection = reflection_trigger(point, history, accepted, reflection_floor)
    if reflection:
        checks.append(dict(reflection, status="inconclusive"))
    if checks:
        point["rf_checks"] = checks
    check_weekly_reading(station, job, point, median)
    weekly = point.get("weekly", {})
    if not load_alarm and not checks and weekly.get("status") != "review":
        return 0
    repeat = weekly.get("repeat")
    if repeat is None:
        repeat = {**station.read(job, point["f"]), "ts": utc_now()}
    if load_alarm:
        point["load_check"] = dict(
            limit=limit, repeat=repeat, confirmed=repeat["SWR"] > limit
        )
    point["repeat_swr"] = repeat["SWR"]
    for check in checks:
        check.update(status=repeat_verdict(check, repeat), repeat=repeat)
    weekly_change = (
        abs(point["SWR"] / median - 1) if weekly.get("status") == "review" else 0
    )
    return max(
        weekly_change,
        point["SWR"] / limit - 1 if load_alarm and repeat["SWR"] > limit else 0,
        max(
            (
                abs(c["original"] - c.get("healthy", 0)) / c["threshold"]
                for c in checks
                if c["status"] == "confirmed"
            ),
            default=0,
        ),
    )


def credit_devices(meta, devices):
    meta["covered"] = sorted(set(meta["covered"]) | devices)
    meta["unchecked"] = sorted(set(meta["unchecked"]) - devices)


def coverage_batches(manifest, candidates, station, meta, folder, rejected):
    primary = list(manifest["jobs"])
    attempted = set()

    def add_recovery(job):
        for i, scheduled in enumerate(primary):
            if key(scheduled) == key(job):
                return [primary.pop(i)]
        replacement = dict(job, recovery=True)
        manifest["jobs"].append(replacement)
        manifest.update(connection_coverage(manifest, manifest["jobs"]))
        meta["selected"] += 1
        save(folder / "plan.json", manifest)
        return [replacement]

    failed_endpoints = set()

    def first_available(options):
        for other in options:
            identity = key(other)
            if (
                identity in attempted
                or (other["endpoint"], other["band"]) in failed_endpoints
            ):
                continue
            wanted = settings(other, manifest["devices"])
            if any(
                (uid, None) in rejected or (uid, config) in rejected
                for uid, config in wanted.items()
            ):
                continue
            try:
                station.preflight(other)
            except UnavailableDevice:
                continue
            attempted.add(identity)
            return other
        return None

    def discover_replacement(job, bypass_only):
        graph = getattr(candidates, "graphs", {}).get(job["band"])
        if graph is None:
            return None
        excluded = set()
        edges = set()
        for uid, config in rejected:
            if (
                config is None
                or config == (None, job["band"])
                and uid == job["endpoint"].split(":")[0]
            ):
                excluded.add(uid)
            elif config[1] == job["band"] and config[0]:
                pin, out = config[0].split("-", 1)
                edges.add((f"{uid}:{pin}", f"{uid}:{out}"))
        for uid in {pin.split(":")[0] for pin in graph}:
            try:
                station.check_modes([uid])
            except UnavailableDevice:
                excluded.add(uid)
            status = station.bus.status_cache.get(uid, {})
            if (
                uid not in station.owned
                and any(
                    isinstance(v, dict) and v.get("selected")
                    for v in (status.get("INTERNAL") or {}).values()
                )
                and uid in settings_for_graph
            ):
                excluded.add(uid)
        path = recovery_path(
            graph, job["endpoint"], excluded, edges, bypass_only=bypass_only
        )
        if path is None:
            return None
        alternate = dict(job, path=list(path))
        if key(alternate) not in attempted:
            candidates.append(alternate)
            return first_available([alternate])
        return None

    settings_for_graph = {
        uid for j in candidates for uid in settings(j, manifest["devices"])
    }

    while primary:
        pair = [primary[0]["endpoint"], primary[0]["band"]]
        position = 0
        if pair in meta["pending_measurements"] and not uses_bypass(primary[0]["path"]):
            # A supplementary visit to an exclusive branch cannot displace the bypass measurement.
            position = next(
                (
                    i
                    for i, j in enumerate(primary)
                    if [j["endpoint"], j["band"]] == pair and uses_bypass(j["path"])
                ),
                0,
            )
        job = primary.pop(position)
        if pair not in meta["pending_measurements"] and not physical_devices(
            job
        ).intersection(meta["unchecked"]):
            # A diagnostic control or replacement already covered this entire spot path.
            manifest["jobs"].remove(job)
            manifest.update(connection_coverage(manifest, manifest["jobs"]))
            meta["selected"] -= 1
            save(folder / "plan.json", manifest)
            continue
        failures = meta["failed"]
        isolations = len(meta["isolation"])
        attempted.add(key(job))
        yield [job]
        if pair in meta["pending_measurements"] and meta["failed"] > failures:
            missing = physical_devices(job).intersection(meta["unchecked"])
            options = [
                j
                for j in candidates
                if j["endpoint"] == job["endpoint"] and j["band"] == job["band"]
            ]
            for attempt in range(3):
                if pair not in meta["pending_measurements"]:
                    break
                options.sort(
                    key=lambda j: (
                        not uses_bypass(j["path"]),
                        -len(physical_devices(j) & missing),
                        station.switching_cost(j),
                        len(j["path"]),
                        key(j),
                    )
                )
                replacement = first_available(
                    j for j in options if uses_bypass(j["path"])
                )
                if replacement is None:
                    replacement = (
                        discover_replacement(job, True)
                        or first_available(options)
                        or discover_replacement(job, False)
                    )
                if replacement is None:
                    break
                yield add_recovery(replacement)
            if pair in meta["pending_measurements"]:
                failed_endpoints.add(tuple(pair))

        if len(primary) > 1 and (
            meta["failed"] > failures or len(meta["isolation"]) > isolations
        ):
            # Resume from the last control or the released path after a failure.
            distance = switching_distances(
                primary,
                manifest["devices"],
                len(primary),
                station.current_settings(),
                current_a1=(
                    int(station.a1_range, 2)
                    if isinstance(station.a1_range, str)
                    else None
                ),
            )
            order = order_visits(list(range(len(primary))), distance)
            primary = [primary[i] for i in order]

    # Only acquire a replacement if it can recover missing coverage. Preflight
    # reads cached occupancy and mode and never switches an occupied device.
    while True:
        missing = set(meta["unchecked"])
        if not missing:
            return
        ranked = []
        for j in candidates:
            gain = physical_devices(j) & missing
            if gain and key(j) not in attempted:
                ranked.append(
                    (
                        not uses_bypass(j["path"]),
                        j["kind"] == "antenna"
                        and j["endpoint"].split(":")[0] not in gain,
                        -len(gain),
                        j["kind"] == "screen",
                        station.switching_cost(j),
                        len(j["path"]),
                        key(j),
                        j,
                    )
                )
        best = first_available(
            item[-1] for item in sorted(ranked, key=lambda item: item[:-1])
        )
        if best is None:
            return
        prior_failures = meta["failed"]
        prior_rejections = len(rejected)
        yield add_recovery(best)
        if meta["failed"] > prior_failures and len(rejected) == prior_rejections:
            # An unattributed failure on a replacement still leaves paths to other
            # endpoints available for every missing device.
            failed_endpoints.add((best["endpoint"], best["band"]))


def established_routes(candidates, history, baseline=None):
    """Preserve comparable route/frequency grids from completed operational sweeps."""
    return {
        (job["band"], tuple(job["path"]))
        for job in candidates
        if (baseline and complete(baseline.get(key(job), []), job))
        or any(
            set(job["frequencies"]) == points.keys()
            for points in history.get(key(job), {}).values()
        )
    }


def diagnostic_path(job, devices, graphs):
    # A same-frequency follow-up can terminate partway along another measured route.
    path, band, endpoint = job["path"], job["band"], job["endpoint"]
    uid = endpoint.split(":")[0]
    allowed = (
        (
            job["kind"] in {"checkpoint", "screen"}
            and band == CHECKPOINT_BAND
            and terminated_input(devices, endpoint)
        )
        or (job["kind"] == "antenna" and devices.get(uid, {}).get("type") == "ANTENNA")
        or (job["kind"] in {"reference", "load-route"} and endpoint == "LOAD-2KA:1")
    )
    if (
        allowed
        and band in graphs
        and len(path) >= 2
        and path[0] == SOURCE
        and path[-1] == endpoint
        and path[-2].split(":")[0] != uid
        and physical_path(path)
        and all(graphs[band].has_edge(a, b) for a, b in zip(path, path[1:]))
    ):
        return dict(
            endpoint=endpoint,
            path=path,
            band=band,
            kind="checkpoint" if job["kind"] == "screen" else job["kind"],
        )
    return None


class LiveRoutes(list):
    """Keep the per-run band graphs available for recovery without archiving them."""

    def __init__(self, routes, graphs):
        super().__init__(routes)
        self.graphs = graphs


def include_historical_routes(catalog, graphs, history, baseline):
    """Keep recent comparable chains when the current diagram still supports them."""
    jobs = {(j["endpoint"], j["band"]): j for j in catalog["jobs"]}
    selected = Counter()
    routes = sorted(
        history, key=lambda route: max(history[route], default=""), reverse=True
    )
    if baseline:
        routes = [*baseline, *routes]
    for endpoint, band, chain in dict.fromkeys(routes):
        pair = endpoint, band
        job = jobs.get(pair)
        if not job or selected[pair] >= 8:
            continue
        path = chain.split(" -> ")
        if not diagnostic_path(dict(job, path=path), catalog["devices"], graphs):
            continue
        selected[pair] += 1
        if path != job["path"] and path not in job.get("alternatives", []):
            job.setdefault("alternatives", []).append(path)


def measurement_plan(args, request, history_dir, catalog_path=None):
    """Discover the station once per run, before the runner can acquire any relays."""
    catalog, graphs = discover_catalog(
        args.broker, args.port, request.get("diagram") or DEFAULT_DIAGRAM
    )
    history = station_history(history_dir)
    baseline = records(args.baseline) if args.baseline else None
    include_historical_routes(catalog, graphs, history, baseline)
    candidates = LiveRoutes(candidate_routes(catalog), graphs)
    if not candidates:
        raise ValueError("The live station topology contains no measurable VNA routes.")
    snapshot = coverage_plan(
        catalog, candidates, established_routes(candidates, history, baseline)
    )
    if catalog_path is not None:
        save_catalog(catalog_path, snapshot)

    purpose = request.get("purpose")
    if purpose in (None, "full"):
        if not args.endpoint:
            return snapshot, candidates, history
        # A named endpoint uses the available bypass on each requested port and band.
        jobs = [j for j in catalog["jobs"] if j["endpoint"] in args.endpoint]
        preferred = {(j["endpoint"], j["band"]) for j in jobs if uses_bypass(j["path"])}
        jobs = [
            j
            for j in jobs
            if uses_bypass(j["path"]) or (j["endpoint"], j["band"]) not in preferred
        ]
    else:
        # Manual sweeps and diagnostic comparisons depend on the exact requested path.
        available = {key(j): j for j in candidates}
        roles = {"load-route": "reference", "screen": "checkpoint"}
        jobs = []
        for requested in request["jobs"]:
            if requested.get("fallback_for") or (
                args.endpoint and requested["endpoint"] not in args.endpoint
            ):
                continue
            current = available.get(key(requested))
            if current is None and purpose in {"manual", "diagnostic"}:
                current = diagnostic_path(requested, catalog["devices"], graphs)
            kind = roles.get(requested["kind"], requested["kind"])
            if current is None or roles.get(current["kind"], current["kind"]) != kind:
                raise ValueError(
                    f'The selected route to {requested["endpoint"]} on {requested["band"]} is no longer available. Choose a current route.'
                )
            job = dict(current, frequencies=requested["frequencies"])
            for field in ("cases", "triggers"):
                if field in requested:
                    job[field] = requested[field]
            jobs.append(job)
    missing = set(args.endpoint or ()) - {j["endpoint"] for j in jobs}
    if missing or not jobs:
        raise ValueError(
            "No current measurement route for "
            + (", ".join(sorted(missing)) or "this request")
            + "."
        )
    manifest = dict(
        catalog,
        jobs=jobs,
        purpose=purpose or "selected",
        station_required_count=len(snapshot["required_measurements"]),
        gaps=[],
        **connection_coverage(catalog, jobs),
    )
    if purpose == "diagnostic":
        manifest.update(
            {k: request[k] for k in ("original_run", "original_run_id") if k in request}
        )
    manifest = prepare_run_plan(manifest, args.endpoint)
    for j in manifest["jobs"]:
        if j["kind"] in CHECKPOINT_KINDS and (
            j["band"] != CHECKPOINT_BAND or j["frequencies"] != [CHECKPOINT_HZ]
        ):
            raise UnsupportedFrequency(
                f"Terminated 2x1 inputs require one spot at {CHECKPOINT_HZ // 1000} kHz."
            )
        lo, hi = BANDS[j["band"]]
        if not j["frequencies"] or any(
            type(f) is not int or not lo <= f <= hi for f in j["frequencies"]
        ):
            raise ValueError(f'Invalid frequency for {j["band"]}.')
    return manifest, candidates, history


def execute(
    args,
    manifest,
    directory,
    *,
    run_name=None,
    history_dir=None,
    catalog_path=None,
    station_lock=None,
):
    with (
        STATION_LOCK.open("a") if station_lock is None else nullcontext(station_lock)
    ) as lock:
        if not os.path.samestat(os.fstat(lock.fileno()), STATION_LOCK.stat()):
            raise ValueError("The measurement runner requires the station lock")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _execute(
            args,
            manifest,
            directory,
            run_name=run_name,
            history_dir=history_dir,
            catalog_path=catalog_path,
        )


def _execute(
    args, manifest, directory, *, run_name=None, history_dir=None, catalog_path=None
):
    manifest, candidates, history = measurement_plan(
        args, manifest, history_dir or directory, catalog_path
    )
    full = not args.endpoint and manifest.get("purpose") in (None, "full")
    folder = directory / (
        run_name or (time.strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:6])
    )
    folder.mkdir(parents=True)
    save(folder / "plan.json", manifest)
    selected = [
        j
        for j in manifest["jobs"]
        if not args.endpoint or j["endpoint"] in args.endpoint
    ]
    meta = dict(
        scope=manifest.get("purpose") or ("selected" if args.endpoint else "full"),
        runner_pid=os.getpid(),
        reference_limit=args.reference_limit,
        selected=len(selected),
        completed=0,
        failed=0,
        fallback_completed=0,
        fallback_attempts=0,
        completeness="running",
        scheduling=args.order,
        start=utc_now(),
        state="running",
        errors=[],
        writes=0,
        endpoints=args.endpoint,
        settle_ms=args.settle_ms,
    )
    if full:
        meta.update(
            scheduling="relay-optimized device coverage",
            covered=[],
            unchecked=manifest["coverage_targets"].copy(),
            pending_measurements=manifest["required_measurements"].copy(),
            required_count=len(manifest["required_measurements"]),
            isolation=[],
            flagged_routes=[],
        )
    save(folder / "run.json", meta)
    bus = station = None
    audit = (folder / "commands.jsonl").open("x", buffering=1)
    try:
        references = (
            weekly_medians(history_dir or directory, meta["start"], history=history)
            if manifest.get("purpose") != "diagnostic"
            else {}
        )
        accepted = accepted_baseline(args.baseline, meta["start"], args.reference_limit)
        bus = DailyBus(args.broker, args.port, False)
        station = Station(bus, manifest["devices"], args.settle_ms / 1000, audit)
        time.sleep(1)
        rejected = set()
        with (folder / "measure.jsonl").open("a", buffering=1) as out:
            stages = (
                [("reference",), ("antenna", "checkpoint", "screen", "load-route")]
                if args.order == "interleaved"
                else [
                    (kind,)
                    for kind in (
                        "reference",
                        "antenna",
                        "checkpoint",
                        "screen",
                        "load-route",
                    )
                ]
            )
            batches = (
                coverage_batches(manifest, candidates, station, meta, folder, rejected)
                if full
                else ([j for j in selected if j["kind"] in stage] for stage in stages)
            )
            for pending in batches:
                while pending:
                    job = (
                        pending[0]
                        if len(pending) == 1
                        else min(pending, key=station.switching_cost)
                    )
                    pending.remove(job)
                    stage = job["kind"]
                    base = dict(
                        kind=stage,
                        path=" -> ".join(job["path"]),
                        destination=job["endpoint"].split(":")[0],
                        endpoint=job["endpoint"],
                        band=job["band"],
                        source=job["path"][0],
                    )
                    f = None
                    worst = None
                    severity = 0
                    try:
                        station.prepare(job)
                        grid = set(job["frequencies"])
                        prior = accepted.get(key(job), {})
                        if set(prior) != grid:
                            prior = {}
                        days = [
                            samples
                            for day, samples in sorted(
                                history.get(key(job), {}).items()
                            )
                            if day < meta["start"][:10] and set(samples) == grid
                        ][-7:]
                        for f in job["frequencies"]:
                            point = {
                                **station.read(job, f),
                                **base,
                                "ts": utc_now(),
                            }
                            try:
                                median = references.get(key(job), {}).get(f)
                                if manifest.get("purpose") != "diagnostic":
                                    score = check_coverage_point(
                                        station,
                                        job,
                                        point,
                                        median,
                                        args.reference_limit,
                                        accepted=prior.get(f),
                                        history=[samples[f] for samples in days],
                                        delta=args.swr_delta,
                                        reflection_floor=args.reflection_floor,
                                    )
                                    if full and score > severity:
                                        severity, worst = score, point
                            finally:
                                print(json.dumps(point), file=out)
                        counter = (
                            "fallback_completed"
                            if job.get("fallback_for")
                            else "completed"
                        )
                        meta[counter] += 1
                        if full:
                            pair = [job["endpoint"], job["band"]]
                            if pair in meta["pending_measurements"]:
                                meta["pending_measurements"].remove(pair)
                            credit_devices(meta, physical_devices(job))
                            for uid, config in settings(
                                job, manifest["devices"]
                            ).items():
                                rejected.discard((uid, None))
                                rejected.discard((uid, config))
                    except RuntimeError as err:
                        if full and isinstance(err, RejectedSetting):
                            config = (
                                None
                                if err.field == "MODE"
                                else settings(job, manifest["devices"]).get(err.uid)
                            )
                            rejected.add((err.uid, config))
                        if not job.get("fallback_for"):
                            meta["failed"] += 1
                        meta["errors"].append(f'{job["endpoint"]} {job["band"]}: {err}')
                        print(
                            json.dumps(
                                {**base, "ts": utc_now(), "f": f, "error": str(err)}
                            ),
                            file=out,
                        )
                        if isinstance(err, AcquisitionError):
                            raise
                        station.release(station.owned.copy())
                        if (
                            isinstance(err, UnavailableDevice)
                            and f is None
                            and not full
                            and args.allow_fallback
                            and not job.get("fallback_for")
                            and manifest.get("purpose") != "diagnostic"
                        ):
                            alternate = available_alternative(
                                job, station, manifest["jobs"]
                            )
                            if alternate:
                                meta["fallback_attempts"] += 1
                                manifest["jobs"].append(alternate)
                                save(folder / "plan.json", manifest)
                                pending.append(alternate)
                    if worst is not None:
                        # Keep a confirmed reading even if the rest of the sweep failed.
                        meta["flagged_routes"].append(list(key(job)))
                        result = isolate_route(
                            station,
                            job,
                            worst,
                            candidates,
                            references,
                            args.reference_limit,
                            archive=meta["isolation"],
                        )
                        for control in result["controls"]:
                            if control["result"] == "within limit":
                                devices = physical_devices(control)
                                if control["kind"] == "antenna":
                                    devices.discard(control["endpoint"].split(":")[0])
                                credit_devices(meta, devices)
                            elif control["result"] == "high or changed":
                                meta["flagged_routes"].append(
                                    list(key(dict(control, band=job["band"])))
                                )
                    save(folder / "run.json", meta)
        meta["state"] = "finished"
    except AcquisitionError as err:
        meta["state"] = "acquisition suspended"
        meta["errors"].append(f"VNA acquisition suspended: {err}")
    except BaseException as err:
        meta["state"] = "interrupted"
        meta["errors"].append(str(err) or type(err).__name__)
        raise
    finally:
        try:
            if station:
                station.restore_owned()
        except RuntimeError as err:
            meta["errors"].append(str(err))
            meta["state"] = "restore failed"
            meta["unrestored_devices"] = sorted(station.owned)
            raise
        finally:
            if station:
                station.wait_for_relays()
            audit.close()
            if bus:
                bus.client.disconnect()
                bus.client.loop_stop()
            meta["completeness"] = (
                "complete"
                if meta["state"] == "finished"
                and (
                    not meta["unchecked"] and not meta["pending_measurements"]
                    if full
                    else meta["completed"] == meta["selected"]
                )
                and meta["selected"]
                else "partial" if meta["completed"] else "failed"
            )
            meta.update(end=utc_now(), writes=station.writes if station else 0)
            if full and meta["isolation"]:
                reconcile_cases(
                    meta["isolation"], manifest, records(folder), args.reference_limit
                )
            save(folder / "run.json", meta)
            meta["rf_review"] = make_report(
                folder,
                args.baseline,
                args.swr_delta,
                args.reference_limit,
                args.reflection_floor,
            )
            save(folder / "run.json", meta)
            print(folder / "report.html", flush=True)
    return meta["completeness"] != "complete"


def stop_on_termination(signum, frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="action", required=True)
    build = subs.add_parser("plan")
    build.add_argument("--diagram", default=DEFAULT_DIAGRAM)
    build.add_argument("--output", type=Path, required=True)
    build.add_argument(
        "--qualified",
        action="append",
        default=[],
        help="Validate a physical 2x1 input; all reachable terminated inputs are included.",
    )
    run = subs.add_parser("run")
    run.add_argument(
        "--plan", type=Path, help="Station settings or an exact diagnostic request"
    )
    run.add_argument("--diagram", help="Live station diagram URL")
    run.add_argument("--output-dir", type=Path, default=Path("data/daily"))
    run.add_argument(
        "--endpoint", action="append", help="Limit commissioning run to this UID:port"
    )
    run.add_argument(
        "--settle-ms",
        type=int,
        default=DEFAULT_SETTLE_MS,
        help="Minimum settling time after a relay command, in milliseconds (default: %(default)s)",
    )
    run.add_argument(
        "--allow-fallback",
        action="store_true",
        help="Try a separately labelled route when a fixed route is unavailable",
    )
    run.add_argument(
        "--order",
        choices=("staged", "interleaved"),
        default="staged",
        help="Keep references first; interleaved mode minimizes remaining setup changes across stages",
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
        sub.add_argument("--reflection-floor", type=float, default=0.05)
        sub.add_argument("--reference-limit", type=float, default=1.5)
    args = parser.parse_args()
    if args.action == "plan":
        manifest = plan(args.broker, args.port, args.diagram, set(args.qualified))
        args.output.parent.mkdir(parents=True, exist_ok=True)
        save_catalog(args.output, manifest)
        print(
            f"{len(manifest['coverage_targets'])} physical devices on routes, "
            f"{len(manifest['jobs'])} routes, "
            f"{sum(len(j['frequencies']) for j in manifest['jobs'])} readings. "
            f"{len(manifest['no_vna_route'])} HF devices have no saved VNA route."
        )
        return
    if not all(
        math.isfinite(x) and x > 0
        for x in (args.swr_delta, args.reference_limit, args.reflection_floor)
    ):
        parser.error("Thresholds must be positive finite numbers")
    if args.action == "report":
        meta = json.loads((args.folder / "run.json").read_text())
        if meta["state"] == "running":
            parser.error("The run is still in progress")
        meta["rf_review"] = make_report(
            args.folder,
            args.baseline,
            args.swr_delta,
            args.reference_limit,
            args.reflection_floor,
        )
        save(args.folder / "run.json", meta)
        return
    station_cache = Path(__file__).resolve().parent / "data" / "daily-plan.json"
    if args.plan:
        manifest = json.loads(args.plan.read_text())
    else:
        manifest = (
            {"diagram": json.loads(station_cache.read_text()).get("diagram")}
            if station_cache.exists()
            else {}
        )
    if args.diagram:
        manifest["diagram"] = args.diagram
    if args.baseline:
        baseline_meta = json.loads((args.baseline / "run.json").read_text())
        if (
            baseline_meta["state"] != "finished"
            or baseline_meta.get("source_route_verified") is False
            or baseline_meta.get("errors")
            or baseline_meta["start"] >= utc_now()
        ):
            parser.error("Choose an earlier finished run as baseline")
    if args.settle_ms < 0:
        parser.error("Invalid settling time")
    catalog_path = (
        station_cache
        if args.output_dir.resolve() == station_cache.parent / "daily"
        else None
    )

    signal.signal(signal.SIGTERM, stop_on_termination)
    try:
        incomplete = execute(args, manifest, args.output_dir, catalog_path=catalog_path)
    except BlockingIOError:
        parser.error("The station is already in use")
    except UnsupportedFrequency as err:
        parser.error(str(err))
    if incomplete:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
