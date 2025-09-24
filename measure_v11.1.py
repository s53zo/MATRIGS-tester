#!/usr/bin/env python3
"""matrigs_measure.py -- RF-path sweeper for S53M Matrigs

* Drives every RF switch along a CSV-defined path list
* Puts devices into TEST, triggers the ZeroII analyzer, logs JSONL
* Uses MQTT v5 request-reply (Response-Topic) so we know instantly whether
    a command succeeded (mirrors the GUI traffic verbatim)

Run:
    python3 measure_v8.py \
        --paths-file paths_ABcoverage.csv \
        --broker 10.0.10.9 --port 4883 \
        --output-dir data --debug
"""
from __future__ import annotations
import argparse
import json
import re
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Iterable, Optional
from io import StringIO

import pandas as pd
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


# make 50 measurements
def band_frequencies(band: str, antenna: bool, count: int = 50) -> List[int]:
    start, stop = BANDS[band]
    if antenna:
        # 1 kHz inward margin from each band edge
        margin = 1_000  
        lo = start + margin
        hi = stop  - margin
        span = hi - lo

        # Generate `count` equally-spaced sample freqs between lo and hi
        return [
            lo + int(i * span / (count - 1))
            for i in range(count)
        ]
    else:
        # Single mid-band point for non-antennas
        return [start + (stop - start) // 2]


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
        self.client.connect(host, port)
        self.client.loop_start()
        self.status_cache: Dict[str, Dict] = {}
        self.rr_waiters: Dict[str, Any] = {}
        self.client.subscribe("matrigs/0/dt/+/d/+")
        self.client.subscribe(Analyzer.DATA_TOPIC)
        boot_deadline = time.time() + 1.0
        while time.time() < boot_deadline and not self.status_cache:
            time.sleep(0.05)

    def send_commands_and_wait(self, commands: list[tuple], timeout: float = 1.0) -> bool:
        if not commands:
            return True
        pending_replies = {}
        def on_reply(topic):
            pending_replies[topic] = True
        for topic, payload, ctype in commands:
            resp_topic = f"matrigs/0/measure/{uuid.uuid4().hex}"
            pending_replies[resp_topic] = False
            self.rr_waiters[resp_topic] = lambda msg, t=resp_topic: on_reply(t)
            self.client.subscribe(resp_topic)
        for i, (topic, payload, ctype) in enumerate(commands):
            resp_topic = list(pending_replies.keys())[i]
            props = Properties(PacketTypes.PUBLISH)
            props.ResponseTopic = resp_topic
            props.ContentType = ctype
            if self.debug:
                print(f"[{timestamp()}] >>> {topic} {payload}")
            self.client.publish(topic, payload, properties=props)
        deadline = time.time() + timeout
        while time.time() < deadline and not all(pending_replies.values()):
            time.sleep(0.05)
        for resp_topic in pending_replies.keys():
            self.client.unsubscribe(resp_topic)
            self.rr_waiters.pop(resp_topic, None)
        if not all(pending_replies.values()):
            if self.debug:
                missed = [k for k, v in pending_replies.items() if not v]
                print(f"[{timestamp()}] [WARN] send_commands_and_wait timed out. No reply for: {missed}")
            return False
        return True

    def wait_status(self, uid: str, predicate, timeout: float) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate(self.status_cache.get(uid, {})):
                return True
            time.sleep(0.05)
        return False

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
                self.status_cache[topic] = json.loads(payload_raw)
            elif topic.startswith("matrigs/0/dt/") and "/d/" in topic:
                uid = topic.split("/d/")[1]
                self.status_cache[uid] = json.loads(payload_raw)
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
    def t_set(uid: str, field: str) -> str:
        return f"matrigs/0/dt//d/{uid}/p:set/{field}"

    def _send_a1_80_state(self, band: str, selected: bool) -> bool:
        """Sends the special full-state payload to A1-80 and waits for echo."""
        payload = {
            "BANDS": band,
            "ROTATOR": "veliki_stolp",
            "LABEL": "OB804020",
            "bands": band,
            "AGROUP": "DEFAULT",
            "MODE": "TEST",
            "INTERNAL": {
                "1-SINK": {"selected": selected, "rxtx": "RX", "band": band},
                "status": "OK"
            }
        }
        topic = "matrigs/0/dt/ANTENNA/d/A1-80"
        
        if self.debug:
            print(f"[{timestamp()}] [DEBUG] A1-80 SPECIAL CMD >>> {topic} {json.dumps(payload)}")

        self.bus.client.publish(topic, json.dumps(payload))
        
        def _ok(state: dict) -> bool:
            try:
                # Check both MODE and the selected state for confirmation
                is_test_mode = state.get("MODE") == "TEST"
                sink_selected = state.get("INTERNAL", {}).get("1-SINK", {}).get("selected") == selected
                return is_test_mode and sink_selected
            except Exception:
                return False

        return self.bus.wait_status("A1-80", _ok, timeout=1.5)

    def set_antenna_sink_selected(self, uid: str, band: str, selected: bool) -> bool:
        """Toggle an antenna's 1-SINK. Uses special command for A1-80."""
        if uid == "A1-80":
            return self._send_a1_80_state(band, selected)
        else:
            # Original logic for all other antennas
            internal_payload = {"1-SINK": {"selected": selected, "rxtx": "RX", "band": band}, "status": "OK"}
            cmd = [(self.t_set(uid, "INTERNAL"), json.dumps(internal_payload), "json")]
            ok = self.bus.send_commands_and_wait(cmd, timeout=0.5)
            
            def _ok(state: dict) -> bool:
                try:
                    return state.get("INTERNAL", {}).get("1-SINK", {}).get("selected") == selected
                except Exception:
                    return False
            echoed = self.bus.wait_status(uid, _ok, timeout=1.2)
            return ok or echoed

    def program_path(self, device_map: dict[str, str], band: str) -> bool:
        """Configures all devices in a path, handling A1-80 as a special case."""
        # Separate A1-80 from other devices because it uses a different command mechanism
        a1_80_present = "A1-80" in device_map
        devices_for_batch = {u: p for u, p in device_map.items() if not is_uncontrolled(u) and u != "A1-80"}
        
        # --- Phase 1: Set MODE to TEST for all controlled devices ---
        devices_to_set_mode = list(devices_for_batch.keys())
        if a1_80_present:
            devices_to_set_mode.append("A1-80")

        if self.debug:
            print(f"[{timestamp()}] [DEBUG] [program_path] Phase 1: Setting {devices_to_set_mode} to TEST mode.")
        if devices_to_set_mode:
            mode_commands = [(self.t_set(uid, "MODE"), "TEST", "text") for uid in devices_to_set_mode]
            if not self.bus.send_commands_and_wait(mode_commands):
                if self.debug:
                    print(f"[{timestamp()}] [ERROR] Failed to set all devices to TEST mode.")
                return False
        time.sleep(0.1)

        # --- Phase 2: Configure INTERNAL ports ---
        if self.debug:
            print(f"[{timestamp()}] [DEBUG] [program_path] Phase 2: Configuring INTERNAL ports.")
        
        # Part A: Configure A1-80 separately with its special command (set to not selected initially)
        if a1_80_present:
            if not self._send_a1_80_state(band, selected=False):
                if self.debug:
                    print(f"[{timestamp()}] [ERROR] Failed to configure A1-80 INTERNAL port during path setup.")
                return False

        # Part B: Configure all other devices in a single batch
        internal_commands = []
        for uid, port_token in devices_for_batch.items():
            want_port = canonical_port(uid, port_token)
            if uid in ("BPF-TX-A", "BPF-TX-B", "BPF-TX-B-BYPASS", "BPF-RX-HORLOOP"):
                internal_payload = {want_port: {"selected": True, "rxtx": "RX", "band": band}}
            else:
                payload = self.bus.status_cache.get(uid, {})
                # For any other antenna (not A1-80), its sink must be selected to be in the path
                if path_is_antenna(uid):
                    internal_payload = {"1-SINK": {"selected": True, "rxtx": "RX", "band": band}}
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
                        if want_port in ("RX", "TX") and (k.startswith("TX") or k.startswith("RX")):
                            return (want_port == "TX" and k.startswith("TX")) or (want_port == "RX" and k.startswith("RX"))
                        return k == want_port or k == f"{want_port}-A"
                    internal_payload = {k: {"selected": _selected(k), "rxtx": "RX", "band": band} for k in keys}

            internal_commands.append((self.t_set(uid, "INTERNAL"), json.dumps(internal_payload), "json"))
        
        if internal_commands and not self.bus.send_commands_and_wait(internal_commands):
            if self.debug:
                print(f"[{timestamp()}] [ERROR] Failed to set INTERNAL ports for batched devices.")
            return False
            
        if self.debug:
            print(f"[{timestamp()}] [DEBUG] [program_path] Successfully configured path.")
        return True

    def set_rtx_frequency(self, source_uid: str, band: str, freq: int):
            """Publishes the BANDS and F commands to an RTX device."""

            if self.debug:
                print(f"[{timestamp()}] [DEBUG] Setting RTX {source_uid} to Band: {band}, Freq: {freq}")

            # 1. Set the band on the RTX topic
            band_topic = f"matrigs/0/dt/RTX/d/{source_uid}/p:set/BANDS"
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
        self.bus.client.publish(self.CMD_TOPIC, str(freq))
        def ok(payload):
            return isinstance(payload, dict) and payload.get("f") == freq
        if self.bus.wait_status(self.DATA_TOPIC, ok, ANALYZER_TIMEOUT):
            return self.bus.status_cache.get(self.DATA_TOPIC)
        return None

# ##############################################################################
# Main runner
# ##############################################################################

def run(paths_csv: Path, broker: str, port: int, output_dir: Path, debug: bool, verbose: bool, freq: Optional[int] = None):
    output_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = output_dir / "measure.jsonl"
    bus = MqttBus(broker, port, debug)
    switches = SwitchController(bus, debug)
    analyzer = Analyzer(bus, debug)

    all_controlled_devices = set()
    
    time.sleep(0.5)
    for uid, status in bus.status_cache.items():
        if status.get("MODE") == "TEST":
            if debug:
                print(f"[{timestamp()}] [DEBUG] Pre-flight: device {uid} is in TEST, restoring to NORMAL")
            switches.restore_device(uid)
    try:
        if debug:
            print(f"[{timestamp()}] [DEBUG] Reading file from: {paths_csv}")
        file_content = paths_csv.read_text(encoding="utf-8")
        df = pd.read_csv(StringIO(file_content), dtype=str)
        print("Columns read from CSV:", list(df.columns))
        
        df.columns = df.columns.str.strip()          # keep this strip line
        rename_map = {
            "Antenna": "AB",
            "Destination": "AB",
            "DEST": "AB",        # handle your CSV
        }
        df.rename(columns=rename_map, inplace=True)

        if "AB" not in df.columns:
            raise ValueError(f"'AB' column still missing. Found: {list(df.columns)}")
        
    except FileNotFoundError:
        print(f"[{timestamp()}] FATAL: The paths file could not be found at '{paths_csv}'", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"[{timestamp()}] FATAL: Failed to read or parse the CSV file. Error: {e}", file=sys.stderr)
        sys.exit(1)

    # --- Column renaming for compatibility ---
    if "Antenna" in df.columns and "AB" not in df.columns:
        df.rename(columns={"Antenna": "AB"}, inplace=True)
    if "Destination" in df.columns and "AB" not in df.columns:
        df.rename(columns={"Destination": "AB"}, inplace=True)
    if "ABPORT" not in df.columns:
        df.insert(2, "ABPORT", "RX")
    # --- END ---

    unnamed = [c for c in df.columns if c.startswith("Unnamed")]
    if unnamed:
        df["Path"] = df[["Path"] + unnamed].fillna("").agg(",".join, axis=1).str.strip(",")
        df.drop(columns=unnamed, inplace=True)

    # MODIFIED: Pre-process all paths to prepare for optimized selection
    paths_to_measure = []
    for i, row in df.iterrows():
        dst_uid = row["AB"]
        path_str = row["Path"]
        device_map = extract_device_port_map(path_str)
        filtered_map = {uid: port for uid, port in device_map.items() if not is_ignored(uid)}
        paths_to_measure.append({
            "index": i,
            "dst_uid": dst_uid,
            "path_str": path_str,
            "device_map": filtered_map
        })

    if debug:
        print(f"[{timestamp()}] [DEBUG] Pre-processed {len(paths_to_measure)} paths for optimized run.")

    previous_device_map = {}
    measured_count = 0

    try:
        with jsonl_path.open("a", encoding="utf-8") as fh:
            while paths_to_measure:
                best_path_index = -1
                min_distance = float('inf')
                previous_devices = set(previous_device_map.keys())

                for i, candidate_path in enumerate(paths_to_measure):
                    candidate_devices = set(candidate_path["device_map"].keys())
                    distance = len(previous_devices.symmetric_difference(candidate_devices))
                    if distance < min_distance:
                        min_distance = distance
                        best_path_index = i
                
                current_path_info = paths_to_measure.pop(best_path_index)
                
                device_map = current_path_info["device_map"]
                path_str = current_path_info["path_str"]
                dst_uid = current_path_info["dst_uid"] 
                start_uid = path_str.split("->")[0].strip()
                destination_token = path_str.split("->")[-1].strip()

                base_log_record = {"ts": utc_now(), "source": start_uid, "destination": dst_uid, "path": path_str}
                if debug:
                    print(f"\n[{timestamp()}] [DEBUG] Best next path (Row {current_path_info['index']}) found with score {min_distance}")
                    print(f"[{timestamp()}] [DEBUG] Path: {path_str}")

                all_controlled_devices.update(device_map.keys())

                devices_to_restore = previous_devices - set(device_map.keys())
                if devices_to_restore:
                    switches.restore_path(devices_to_restore)

                if not device_map:
                    log_result({**base_log_record, "error": "no_devices"}, fh)
                    continue
                
                last_device_in_map = list(device_map.keys())[-1] if device_map else None
                if last_device_in_map == dst_uid and dst_uid.startswith("AB-"):
                    if debug:
                        print(f"[{timestamp()}] [DEBUG] Endpoint is '{dst_uid}'. Skipping commands to this device.")
                    device_map.pop(last_device_in_map)
                
                band_code = next((b for b in BANDS if b in dst_uid), None)
                if not band_code:
                    device_status = bus.status_cache.get(dst_uid, {})
                    device_band_str = device_status.get("BANDS", device_status.get("bands", ""))
                    if isinstance(device_band_str, str) and device_band_str:
                        band_code = next((b for b in BANDS if b in device_band_str.split()), None)
                if not band_code:
                    band_code = next((b for b in BANDS if b in path_str), "B20")
                
                if verbose:
                    print(f"[{timestamp()}] [INFO] Path: {start_uid} -> {destination_token} ({band_code})")
                
                path_ok = switches.program_path(device_map, band_code)
                
                if path_ok:
                    time.sleep(0.025)  # 25 ms
                    
                    if freq:
                        # If a single frequency is provided via CLI, use only it
                        freqs = [freq]
                        if verbose:
                            print(f"[*] Measuring at single specified frequency: {freq/1e6:,.4f} MHz")
                    else:
                        # Otherwise, perform the full band sweep as before
                        freqs = band_frequencies(band_code, path_is_antenna(dst_uid))
                    
                    source_uid = start_uid.split(":")[0]
                    for f in freqs:
                        if dst_uid == "A1-80":
                            switches.set_antenna_sink_selected("A1-80", band_code, False)
                            time.sleep(0.02)
                            switches.set_rtx_frequency(source_uid, band_code, f)
                            time.sleep(0.02)
                            switches.set_antenna_sink_selected("A1-80", band_code, True)
                            time.sleep(0.02)
                        else:
                            switches.set_rtx_frequency(source_uid, band_code, f)
                        res = analyzer.measure(f)
                        if verbose:
                            if res:
                                display_res = res.copy()
                                for key in ["ts", "path", "band", "f", "source", "destination"]:
                                    display_res.pop(key, None)
                                print(f"  > [{timestamp()}] Freq: {f/1e6:,.4f} MHz, Result: {json.dumps(display_res)}")
                            else:
                                print(f"  > [{timestamp()}] Freq: {f/1e6:,.4f} MHz, Result: Analyzer Timeout")
                        if res:
                            res.update({**base_log_record, "band": band_code})
                            log_result(res, fh)
                        else:
                            log_result({**base_log_record, "band": band_code, "f": f, "error": "analyzer_timeout"}, fh)
                else:
                    if verbose:
                        print(f"  > [{timestamp()}] ERROR: Path setup failed.")
                    log_result({**base_log_record, "error": "path_unready"}, fh)

                previous_device_map = device_map.copy()
                measured_count += 1
                if debug:
                    print(f"[{timestamp()}] [DEBUG] Path {measured_count}/{len(df)} finished. Waiting...")
                time.sleep(0.1)

    except KeyboardInterrupt:
        print(f"\n[{timestamp()}] Interrupted by user. Restoring all devices to NORMAL mode...", file=sys.stderr)
        if all_controlled_devices:
            switches.restore_path(all_controlled_devices)
            time.sleep(1)
            print(f"[{timestamp()}] Cleanup complete.", file=sys.stderr)
        raise
    finally:
        if all_controlled_devices:
            print(f"[{timestamp()}] [INFO] Run finished. Restoring all controlled devices to NORMAL mode.")
            switches.restore_path(all_controlled_devices)
    
    if debug:
        print(f"\n[{timestamp()}] [DEBUG] saved results to {jsonl_path}")

        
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
    ap.add_argument("-v", "--verbose", action="store_true", help="Show start/end devices and measurement results")
    ap.add_argument("--freq", type=int, help="Measure only at this single frequency in Hz.")
    args = ap.parse_args()
    try:
        run(args.paths_file, args.broker, args.port, args.output_dir, args.debug, args.verbose, args.freq)
    except KeyboardInterrupt:
        sys.exit(130)

if __name__ == "__main__":
    main()