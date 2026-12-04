#!/usr/bin/env python3
"""Measure VNA routes from a routing CSV and append ZeroII readings to measure.jsonl.

The CSV runner uses the daily runner's station lock, ownership checks and relay control.

Run:
    python3 measure_v11.py \
        --paths-file paths_ABcoverage.csv \
        --broker 10.0.10.9 --port 4883 \
        --output-dir data --debug
"""
from __future__ import annotations
import argparse
import csv
import fcntl
import json
import re
import signal
import sys
import time
import uuid
from threading import Condition, Event
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Iterable, Optional

import paho.mqtt.client as mqtt
from paho.mqtt.properties import Properties
from paho.mqtt.packettypes import PacketTypes


def is_rxtx2x1(uid: str, dtype: str | None = None) -> bool:
    """
    True for AB selectors that expose RX/TX sides as RX-A / TX-A.
    Prefer dtype from retained status (e.g. 'RXTX2x1'); fallback to UID heuristic.
    """
    try:
        if dtype and str(dtype).upper() == "RXTX2X1":
            return True
    except Exception:
        pass
    # Heuristic: most AB-* you operate are RXTX2x1 (adjust if needed)
    return uid.startswith("AB-")

def normalize_internal_for_specials(
    uid: str,
    dtype: str | None,
    internal_map: dict,
    *,
    band: str,
    input_token: str | None,
    is_antenna_fn=None,
) -> dict:
    """
    - ANTENNA: force {"1-SINK": {selected:true, ...}} as the only key.
    - RXTX2x1: ensure only one of TX-A / RX-A is selected based on path hop.
    - otherwise: return internal_map unchanged.
    """
    is_antenna = is_antenna_fn or (lambda u: False)

    # 1) Antennas: TEST is still required elsewhere; INTERNAL must be only 1-SINK
    if is_antenna(uid):
        return {"1-SINK": {"selected": True, "rxtx": "RX", "band": band}}

    # 2) RXTX2x1: choose TX-A or RX-A based on hop input side
    if is_rxtx2x1(uid, dtype):
        tx = {"selected": False, "rxtx": "RX", "band": band}
        rx = {"selected": False, "rxtx": "RX", "band": band}
        side = (input_token or "").upper()
        if side in ("TX", "TX-A"):
            tx["selected"] = True
        elif side in ("RX", "RX-A"):
            rx["selected"] = True
        else:
            # default to RX side if unknown
            rx["selected"] = True
        return {"TX-A": tx, "RX-A": rx}

    return internal_map

# ##############################################################################
# Constants
# ##############################################################################
READY_TIMEOUT           = 2.0   # s to wait for selector confirming state
MAX_RETRIES             = 3
ANALYZER_TIMEOUT        = 2.0   # s to wait for zeroii data
MAX_ANALYZER_RETRIES    = 3

BANDS = {
    "B160": (1_800_000, 2_000_000),
    "B80" : (3_500_000, 3_800_000),
    "B40" : (7_000_000, 7_200_000),
    "B20" : (14_000_000, 14_350_000),
    "B15" : (21_000_000, 21_450_000),
    "B10" : (28_000_000, 29_700_000),
    "B6"  : (50_000_000, 54_000_000),
}

A1_80_WINDOWS = ((3_500_000, 3_580_000), (3_660_000, 3_800_000))
A1_80_COVERAGE = "3500–3580 and 3660–3800 kHz"
CHECKPOINT_BAND = "B20"
CHECKPOINT_HZ = 14_100_000
CHECKPOINT_KINDS = {"checkpoint", "screen"}


def measurement_frequency_supported(endpoint: str, frequency: int, *, kind: str = "") -> bool:
    if kind in CHECKPOINT_KINDS:
        return frequency == CHECKPOINT_HZ
    return endpoint.partition(":")[0] != "A1-80" or any(
        lo <= frequency <= hi for lo, hi in A1_80_WINDOWS
    )

# ##############################################################################
# Utility helpers
# ##############################################################################
def timestamp() -> str:
    """Returns a formatted timestamp string with milliseconds."""
    return datetime.now().strftime("%H:%M:%S.%f")[:-3]

_IN_PORT_RE = re.compile(r"^(RX|TX|\d+(-[A-Z])?|IN)$", re.I)

# Devices that stay in the path but never receive MQTT commands (amplifiers, etc.)
UNCONTROLLED = {
    "AMP-1","AMP-2","AMP-3","AMP-4","AMP-12","AMP-A","AMP-B","AMP-B160","AMP-B40",
    "BPF-A1-HP10","BPF-A1-HP15","BPF-A1-HP20","BPF-A1-HP40","BPF-A1-HP80","BPF-A1-HP160",
    "BPF-A2-HP10","BPF-A2-HP15","BPF-A2-HP20","BPF-A2-HP40",
    "BPF-A3-HP10","BPF-A3-HP15","BPF-A3-HP20","BPF-A3-HP40","BPF-A3-HP80","BPF-A3-HP160",
}

def is_uncontrolled(uid: str) -> bool:
    return uid in UNCONTROLLED

def extract_device_port_map(path_str: str) -> dict[str, str]:
    """
    Walk the arrow-separated path string and return {uid: first_input_port}.
    """
    want = {}
    for token in (t.strip() for t in path_str.split("->")):
        if ":" not in token:
            continue
        uid, port = map(str.strip, token.split(":", 1))
        if uid.startswith(("RTX", "A-", "LOAD")) or is_uncontrolled(uid):
            continue
        if port.upper() in ("A", "OUT"):
            continue
        if _IN_PORT_RE.match(port):
            want.setdefault(uid, port)
    return want

def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def path_is_antenna(uid: str) -> bool:
    return (uid.startswith("A") and not uid.startswith("AB-")) or uid.startswith("LOAD")


def band_frequencies(band: str, antenna: bool, count: int = 50, *, endpoint: str = "", kind: str = "") -> List[int]:
    if kind in CHECKPOINT_KINDS:
        return [CHECKPOINT_HZ] if band == CHECKPOINT_BAND else []
    start, stop = BANDS[band]
    if antenna:
        # 1 kHz inward margin from each band edge
        margin = 1_000  
        lo = start + margin
        hi = stop  - margin
        span = hi - lo

        # Generate `count` equally-spaced sample freqs between lo and hi
        grid = [
            lo + int(i * span / (count - 1))
            for i in range(count)
        ]
    else:
        # Single mid-band point for non-antennas
        grid = [start + (stop - start) // 2]
    return [f for f in grid if measurement_frequency_supported(endpoint, f)]


def canonical_port(uid: str, token: str) -> str:
    """
    Convert the CSV token into the INTERNAL key required by the device.
    """
    if token in ("RX", "TX"):
        return token
    if token.isdigit() and "-" not in token:
        return f"{token}-A"
    return token

def log_result(rec: dict, fh):
    fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
    fh.flush()

def is_ignored(uid: str) -> bool:
    if uid.startswith("AMP-"):
        return True
    if uid.startswith("BPF-") and "HP" in uid:
        return True
    return False


# ##############################################################################
# MQTT layer with v5 request-reply
# ##############################################################################
class MqttBus:
    def __init__(self, host: str, port: int, debug: bool = False):
        self.debug = debug
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, protocol=mqtt.MQTTv5)
        self.client.on_message = self._on_message
        self.status_cache: Dict[str, Dict] = {}
        self.device_types: Dict[str, str] = {}
        self.status_changed = Condition()
        self.rr_waiters: Dict[str, Any] = {}
        self.client.connect(host, port)
        self.client.loop_start()
        self.client.subscribe("matrigs/0/dt/+/d/+")
        self.client.subscribe(Analyzer.DATA_TOPIC)
        boot_deadline = time.time() + 1.0
        while time.time() < boot_deadline and not self.status_cache:
            time.sleep(0.05)

    def send_commands_and_wait(self, commands: list[tuple], timeout: float = 1.0) -> bool:
        if not commands:
            return True
        pending_replies = {f"matrigs/0/measure/{uuid.uuid4().hex}": False for _ in commands}
        all_replied = Event()

        def on_reply(topic):
            pending_replies[topic] = True
            if all(pending_replies.values()):
                all_replied.set()

        try:
            for resp_topic in pending_replies:
                self.rr_waiters[resp_topic] = lambda msg, t=resp_topic: on_reply(t)
                self.client.subscribe(resp_topic)
            for resp_topic, (topic, payload, ctype) in zip(pending_replies, commands):
                props = Properties(PacketTypes.PUBLISH)
                props.ResponseTopic = resp_topic
                props.ContentType = ctype
                if self.debug:
                    print(f"[{timestamp()}] >>> {topic} {payload}")
                self.client.publish(topic, payload, properties=props)
            received = all_replied.wait(timeout)
        finally:
            for resp_topic in pending_replies:
                if self.rr_waiters.pop(resp_topic, None) is not None:
                    self.client.unsubscribe(resp_topic)
        if not received:
            if self.debug:
                missed = [k for k, v in pending_replies.items() if not v]
                print(f"[{timestamp()}] [WARN] send_commands_and_wait timed out. No reply for: {missed}")
            return False
        return True

    def wait_status(self, uid: str, predicate, timeout: float) -> bool:
        with self.status_changed:
            return self.status_changed.wait_for(
                lambda: predicate(self.status_cache.get(uid, {})), timeout
            )

    def store_status(self, uid, value):
        with self.status_changed:
            self.status_cache[uid] = value
            self.status_changed.notify_all()

    def _on_message(self, _client, _userdata, msg: mqtt.MQTTMessage):
        topic = msg.topic
        payload_raw = msg.payload.decode(errors="ignore")
        if self.debug:
            print(f"[{timestamp()}] <<< {topic} {payload_raw}")
        waiter = self.rr_waiters.get(topic)
        if waiter:
            waiter(msg)
            return
        try:
            if topic == Analyzer.DATA_TOPIC:
                if not msg.retain:
                    self.store_status(topic, json.loads(payload_raw))
            elif topic.startswith("matrigs/0/dt/") and "/d/" in topic:
                uid = topic.split("/d/")[1]
                self.device_types[uid] = topic.split("/")[3]
                self.store_status(uid, json.loads(payload_raw))
        except json.JSONDecodeError:
            if self.debug:
                print(f"[{timestamp()}] [WARN] Could not decode JSON from topic {topic}: {payload_raw}")
            pass

# ##############################################################################
# Switch controller
# ##############################################################################
class SwitchController:
    def __init__(self, bus: MqttBus, debug: bool = False):
        self.bus = bus
        self.debug = debug

    @staticmethod
    @staticmethod
    def t_set(uid: str, field: str) -> str:
        """Constructs the command topic. Uses a special format for A1-80."""
        # New: Use a specific topic path for A1-80, as per the mosquitto_rr example
        if uid == "A1-80":
            return f"matrigs/0/dt/ANTENNA/d/{uid}/p:set/{field}"
        # Standard format for all other devices
        return f"matrigs/0/dt//d/{uid}/p:set/{field}"


    def set_antenna_sink_selected(self, uid: str, band: str, selected: bool) -> bool:
        """Toggle an antenna's 1-SINK. Uses the corrected payload format."""
        
        # New: Use the simpler payload format from the mosquitto_rr example,
        # which does not contain the "status": "OK" key.
        internal_payload = {
            "1-SINK": {"selected": selected, "rxtx": "RX", "band": band}
        }
        
        cmd = [(self.t_set(uid, "INTERNAL"), json.dumps(internal_payload), "json")]

        # The mosquitto_rr command is a request-reply, so we use the standard method.
        ok = self.bus.send_commands_and_wait(cmd, timeout=1.0)

        def _ok(state: dict) -> bool:
            try:
                return state.get("INTERNAL", {}).get("1-SINK", {}).get("selected") == selected
            except Exception:
                return False
        echoed = self.bus.wait_status(uid, _ok, timeout=1.2)
        return ok or echoed


    def program_path(self, device_map: dict[str, str], band: str) -> bool:
        # This is reverted to the original logic. With the t_set fix, it now
        # correctly handles A1-80 alongside all other devices in a single batch.
        controlled_devices = {u: p for u, p in device_map.items() if not is_uncontrolled(u)}
        if not controlled_devices:
            return True
        if self.debug:
            print(f"[{timestamp()}] [DEBUG] [program_path] Phase 1: Setting {list(controlled_devices.keys())} to TEST mode.")
        mode_commands = [(self.t_set(uid, "MODE"), "TEST", "text") for uid in controlled_devices]
        if not self.bus.send_commands_and_wait(mode_commands):
            if self.debug:
                print(f"[{timestamp()}] [ERROR] Failed to set all devices to TEST mode.")
            return False
        time.sleep(0.1)
        if self.debug:
            print(f"[{timestamp()}] [DEBUG] [program_path] Phase 2: Configuring INTERNAL ports.")
        internal_commands = []
        for uid, port_token in controlled_devices.items():
            want_port = canonical_port(uid, port_token)

            if uid in ("BPF-TX-A", "BPF-TX-B", "BPF-TX-B-BYPASS", "BPF-RX-HORLOOP"):
                internal_payload = {
                    want_port: {"selected": True, "rxtx": "RX", "band": band}
                }
            else:
                payload = self.bus.status_cache.get(uid, {})
                if path_is_antenna(uid):
                    # For A1-80, uid != "A1-80" is false, setting selected=False, which is the correct initial state.
                    internal_payload = {"1-SINK": {"selected": uid != "A1-80", "rxtx": "RX", "band": band}}
                else:
                    keys = [k for k in payload.get("INTERNAL", {}).keys() if k != "status"]
                    if not keys:
                        if want_port in ("RX", "TX"):
                            keys = [f"{w}-A" for w in ("TX", "RX")]
                        elif "-" in want_port:
                            base = want_port.split("-")[0]
                            keys = [f"{base}-{c}" for c in "ABCDEF"]
                        else:
                            keys = [want_port]

                    def _selected(k: str) -> bool:
                        if want_port in ("RX","TX") and (k.startswith("TX") or k.startswith("RX")):
                            return (want_port == "TX" and k.startswith("TX")) or (want_port == "RX" and k.startswith("RX"))
                        return k == want_port or k == f"{want_port}-A"

                    internal_payload = {
                        k: {"selected": _selected(k), "rxtx": "RX", "band": band}
                        for k in keys
                    }
            internal_commands.append(
                (self.t_set(uid, "INTERNAL"), json.dumps(internal_payload), "json")
            )
        
        if not self.bus.send_commands_and_wait(internal_commands):
            if self.debug:
                print(f"[{timestamp()}] [ERROR] Failed to set INTERNAL ports for all devices.")
            return False
        if self.debug:
            print(f"[{timestamp()}] [DEBUG] [program_path] Successfully configured path.")
        return True
    
    
    
    def set_rtx_frequency(self, source_uid: str, band: str, freq: int, *, set_band: bool = True):
            """Publishes the BANDS and F commands to an RTX device."""

            if self.debug:
                print(f"[{timestamp()}] [DEBUG] Setting RTX {source_uid} to Band: {band}, Freq: {freq}")

            # 1. Set the band on the RTX topic
            band_topic = f"matrigs/0/dt/RTX/d/{source_uid}/p:set/BANDS"
            if set_band:
                self.bus.client.publish(band_topic, band)

            # 2. Set the frequency on the RTX topic
            freq_topic = f"matrigs/0/dt/RTX/d/{source_uid}/p:set/F"
            self.bus.client.publish(freq_topic, str(freq))
            
            # Allow a moment for the system to react to the change
            time.sleep(0.1)

    def restore_path(self, uids: Iterable[str]):
        controlled_uids = [uid for uid in uids if not is_uncontrolled(uid)]
        if not controlled_uids:
            return
        is_interrupt = isinstance(sys.exc_info()[0], type(KeyboardInterrupt))
        if self.debug or is_interrupt:
            print(f"[{timestamp()}] [INFO] [restore_path] Restoring {controlled_uids} to NORMAL mode.")
        restore_commands = [(self.t_set(uid, "MODE"), "NORMAL", "text") for uid in controlled_uids]
        self.bus.send_commands_and_wait(restore_commands, timeout=0.5)

    def restore_device(self, uid: str):
        self.bus.client.publish(self.t_set(uid, "MODE"), "NORMAL")

# ##############################################################################
# Analyzer
# ##############################################################################
class Analyzer:
    CMD_TOPIC  = "matrigs/zeroii/cmd"
    DATA_TOPIC = "matrigs/zeroii/data"

    def __init__(self, bus: MqttBus, debug: bool = False):
        self.bus = bus
        self.debug = debug

    def measure(self, freq: int) -> dict | None:
        with self.bus.status_changed:
            self.bus.status_cache.pop(self.DATA_TOPIC, None)
            self.bus.client.publish(self.CMD_TOPIC, str(freq))

            def ok(payload):
                return isinstance(payload, dict) and payload.get("f") == freq

            if self.bus.wait_status(self.DATA_TOPIC, ok, ANALYZER_TIMEOUT):
                return self.bus.status_cache[self.DATA_TOPIC]
        return None


# ##############################################################################
# Main runner
# ##############################################################################


def read_csv_routes(paths_csv: Path, freq: Optional[int]):
    from daily_plan import SOURCE, physical_path

    routes = []
    non_vna_rows = 0
    with paths_csv.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        reader.fieldnames = [name.strip() for name in reader.fieldnames or []]
        destination = next(
            (
                name
                for name in ("AB", "Antenna", "Destination", "DEST")
                if name in reader.fieldnames
            ),
            None,
        )
        if destination is None or "Path" not in reader.fieldnames:
            raise ValueError("CSV requires a destination column and a Path column")
        for row in reader:
            path_text = (row["Path"] or "").strip()
            reported_port = (row.get("ABPORT") or row.get("DESTPORT") or "").strip()
            # paths_all_with_AB appends five-field switch rows to a four-field antenna export.
            if row.get(None) and reader.fieldnames == [
                "RTX",
                "Antenna",
                "Hops",
                "Path",
            ]:
                if len(row[None]) != 1 or not path_text.isdigit():
                    raise ValueError(
                        f"CSV line {reader.line_num} has unexpected fields"
                    )
                reported_port, path_text = row["Hops"].strip(), row[None][0].strip()
            pins = [pin.strip() for pin in path_text.split("->")]
            if len(pins) < 2 or any(
                pin.count(":") != 1 or not all(pin.split(":")) for pin in pins
            ):
                raise ValueError(f"CSV line {reader.line_num} has an invalid RF path")
            endpoint = pins[-1]
            uid, port = endpoint.split(":")
            dest = (row[destination] or "").strip()
            if dest not in (uid, endpoint) or (reported_port and reported_port != port):
                raise ValueError(
                    f"CSV line {reader.line_num}: destination disagrees with {endpoint}"
                )
            if uid == "A1-80" and port != "1":
                raise ValueError(f"Invalid A1-80 terminal {endpoint}")
            if pins[0] != SOURCE:
                non_vna_rows += 1
                continue
            if not physical_path(pins) or pins[-2].split(":")[0] == uid:
                print(
                    f"Skipping CSV line {reader.line_num}. The route re-enters a device or terminal.",
                    file=sys.stderr,
                )
                continue
            if freq is not None and not measurement_frequency_supported(uid, freq):
                print(
                    f"Skipping {endpoint} at {freq} Hz. A1-80 supports {A1_80_COVERAGE}.",
                    file=sys.stderr,
                )
                continue
            routes.append(dict(endpoint=endpoint, path=pins, path_text=path_text))
    if non_vna_rows:
        print(
            f"Skipping {non_vna_rows} route(s) with sources other than {SOURCE}.",
            file=sys.stderr,
        )
    if not routes:
        raise ValueError("No eligible VNA route for the requested measurement")
    return routes


def csv_jobs(routes, devices, freq):
    from daily_plan import terminated_input

    jobs = []
    for route in routes:
        endpoint = route["endpoint"]
        uid, _ = endpoint.split(":")
        pins = [pin.split(":") for pin in route["path"]]
        missing = {device for device, _ in pins if device not in devices}
        if missing:
            print(
                f"Skipping {endpoint}. Missing station inventory for {', '.join(sorted(missing))}.",
                file=sys.stderr,
            )
            continue
        dtype = devices[uid]["type"]
        if any(devices[device]["type"] == "RTX" for device, _ in pins):
            raise ValueError("A measurement path cannot contain a QSO transceiver")
        checkpoint = terminated_input(devices, endpoint)
        if checkpoint:
            kind = "checkpoint"
        elif dtype == "ANTENNA":
            kind = "antenna"
        elif endpoint == "LOAD-2KA:1" and dtype == "LOAD":
            kind = "reference"
        else:
            print(
                f"Skipping {endpoint}. It is not a measurement endpoint.",
                file=sys.stderr,
            )
            continue
        compatible = [
            band
            for band in BANDS
            if all(
                ("*" in devices[device]["bands"] or band in devices[device]["bands"])
                and (port not in BANDS or port == band)
                for device, port in pins
            )
        ]
        if checkpoint:
            compatible = [band for band in compatible if band == CHECKPOINT_BAND]
        if uid == "A1-80":
            compatible = [band for band in compatible if band == "B80"]
        if freq is not None:
            compatible = [
                band for band in compatible if BANDS[band][0] <= freq <= BANDS[band][1]
            ]
        if not compatible or (
            freq is not None
            and not measurement_frequency_supported(endpoint, freq, kind=kind)
        ):
            print(
                f"Skipping {endpoint}. No supported measurement at the requested frequency.",
                file=sys.stderr,
            )
            continue
        # Preserve the endpoint's advertised band preference on compatible paths.
        band = next((b for b in compatible if b in devices[uid]["bands"]), None)
        if band is None:
            band = next((b for b in compatible if b in route["path_text"]), None)
        if band is None:
            band = "B20" if "B20" in compatible else compatible[0]
        grid = (
            [freq]
            if freq is not None
            else band_frequencies(band, kind == "antenna", endpoint=endpoint, kind=kind)
        )
        if not grid:
            raise ValueError(
                f"Empty measurement frequency grid for {endpoint} on {band}"
            )
        jobs.append(dict(route, kind=kind, band=band, frequencies=grid))
    if not jobs:
        raise ValueError("No eligible measurement route at the requested frequency")
    return jobs


def run(
    paths_csv: Path,
    broker: str,
    port: int,
    output_dir: Path,
    debug: bool,
    verbose: bool,
    freq: Optional[int] = None,
):
    # The daily modules use the MQTT primitives defined above.
    from daily import DailyBus, ROUTED, STATION_LOCK, Station
    from station_errors import AcquisitionError
    from relay_switching import driver_types

    routes = read_csv_routes(paths_csv, freq)
    with STATION_LOCK.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as err:
            raise RuntimeError("The station is already in use") from err
        bus = DailyBus(broker, port, debug)
        station = None
        try:
            required = {pin.split(":")[0] for route in routes for pin in route["path"]}
            bus.wait_status(
                "VNA-RE",
                lambda _: required.issubset(bus.device_types)
                and required.issubset(bus.status_cache),
                timeout=2,
            )
            devices = {
                uid: dict(
                    type=bus.device_types[uid],
                    bands=bus.status_cache[uid].get("bands", "").split(),
                )
                for uid in required
                if uid in bus.device_types and uid in bus.status_cache
            }
            if devices.get("VNA-RE", {}).get("type") != "VNA":
                raise AcquisitionError("Missing VNA-RE source in the station inventory")
            for uid, driver in driver_types(broker).items():
                if uid in devices:
                    devices[uid]["relay_driver"] = driver
            jobs = csv_jobs(routes, devices, freq)
            if not bus.wait_status(
                ROUTED,
                lambda _: isinstance(bus.status_cache.get(ROUTED), dict),
                timeout=2,
            ):
                raise RuntimeError("Missing station route occupancy")
            station = Station(bus, devices)
            output_dir.mkdir(parents=True, exist_ok=True)
            failed = 0
            with (output_dir / "measure.jsonl").open("a", encoding="utf-8") as out:
                while jobs:
                    job = min(jobs, key=station.switching_cost)
                    jobs.remove(job)
                    base = dict(
                        source=job["path"][0],
                        destination=job["endpoint"].split(":")[0],
                        endpoint=job["endpoint"],
                        path=job["path_text"],
                        band=job["band"],
                    )
                    f = None
                    try:
                        station.prepare(job)
                        for f in job["frequencies"]:
                            point = dict(station.read(job, f), **base, ts=utc_now())
                            log_result(point, out)
                            if verbose:
                                print(
                                    f'{job["endpoint"]} at {f} Hz: SWR {point["SWR"]}'
                                )
                    except RuntimeError as err:
                        log_result(dict(base, f=f, error=str(err), ts=utc_now()), out)
                        if isinstance(err, AcquisitionError):
                            raise
                        failed += 1
                        station.restore_owned()
            if failed:
                raise RuntimeError(
                    f"{failed} measurement route(s) failed. See {output_dir / 'measure.jsonl'}"
                )
        finally:
            try:
                if station is not None:
                    station.restore_owned()
                    station.wait_for_relays()
            finally:
                bus.client.disconnect()
                bus.client.loop_stop()


# ##############################################################################
# CLI
# ##############################################################################
def main():
    ap = argparse.ArgumentParser(description="Matrigs RF path measurement runner")
    ap.add_argument("--paths-file", type=Path, required=True)
    ap.add_argument("--broker", default="localhost")
    ap.add_argument("--port", type=int, default=4883)
    ap.add_argument("--output-dir", type=Path, default=Path("data/measurements"))
    ap.add_argument("--debug", action="store_true")
    ap.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Show start/end devices and measurement results",
    )
    ap.add_argument(
        "--freq", type=int, help="Measure only at this single frequency in Hz."
    )
    args = ap.parse_args()
    from daily import stop_on_termination

    signal.signal(signal.SIGTERM, stop_on_termination)
    try:
        run(
            args.paths_file,
            args.broker,
            args.port,
            args.output_dir,
            args.debug,
            args.verbose,
            args.freq,
        )
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, ValueError, RuntimeError) as err:
        ap.error(str(err))


if __name__ == "__main__":
    main()
