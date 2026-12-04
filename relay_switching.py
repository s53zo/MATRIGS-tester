"""Estimate changes to RX relay outputs from the station driver's hardware mappings."""

import json
import os
import re
from itertools import groupby
from pathlib import Path
from typing import NamedTuple

import json5

DEFAULT_FLOW = Path("/opt/matrigs/nodered-data/projects/Matrigs-Driver/flow.json")
VIRTUAL = {"AB-B3-VNA"}

# Output masks for one selected RX connection in the station's two splitter drivers.
SPLITTER_MASKS = {
    "sm-sj2w-4pin": {"A": 0b1001, "B": 0b1010, "C": 0b1100},
    "sm-qrocz-12m-4pin": {"A": 1, "B": 2, "C": 7, "D": 15},
}
# One independent output per selected RF connection.
INTERLOCKS = {
    "1x6-6pin",
    "6x1-6pin",
    "2x8-4o3a-16pin",
    "2x1-s52ka-2pin",
    "1x2-s52ka-2pin",
}
NO_RX_OUTPUT = {"AUTO-HANDLE", "onlyfans-1pin"}
KNOWN_DRIVERS = (
    INTERLOCKS
    | NO_RX_OUTPUT
    | SPLITTER_MASKS.keys()
    | {
        "a50-1pin",
        "2x1-1pin",
        "1x2-1pin",
        "bpf-6pin",
        "ob804020-80m-3pin",
    }
)


def driver_types(host):
    """Read only the declarative MAPPINGS object. Never execute flow code."""
    filename = os.environ.get("MATRIGS_DRIVER_FLOW")
    if filename is None and host not in {"10.0.10.9", "localhost", "127.0.0.1"}:
        return {}
    try:
        nodes = json.loads(Path(filename or DEFAULT_FLOW).read_text())
        if not isinstance(nodes, list):
            return {}
        disabled = {
            n.get("id")
            for n in nodes
            if isinstance(n, dict) and n.get("type") == "tab" and n.get("disabled")
        }
        for node in nodes:
            if (
                not isinstance(node, dict)
                or node.get("name") != "MAPPINGS"
                or node.get("type") != "function"
                or not isinstance(node.get("func"), str)
                or node.get("d")
                or node.get("z") in disabled
            ):
                continue
            match = re.search(
                r"""^\s*global\.set\(\s*['"]MAPPINGS['"]\s*,\s*(\{.*\})\s*\)\s*;?\s*\Z""",
                node["func"],
                re.MULTILINE | re.DOTALL,
            )
            if match:
                mapping = json5.loads(match[1])
                if not isinstance(mapping, dict):
                    continue
                return {
                    uid: cfg["type"]
                    for uid, cfg in mapping.items()
                    if isinstance(cfg, dict) and isinstance(cfg.get("type"), str)
                }
    except (OSError, ValueError):
        pass
    return {}


def a1_rx_pattern(frequency):
    if frequency <= 3_580_000:
        return "001"
    if frequency <= 3_740_000:
        return "010"
    if frequency <= 3_770_000:
        return "100"
    return "000"


def outputs(driver, port, band):
    if port is None or driver in NO_RX_OUTPUT or driver == "ob804020-80m-3pin":
        return ()
    if driver in SPLITTER_MASKS:
        mask = SPLITTER_MASKS[driver].get(port.partition("-")[2])
        if mask is not None:
            return tuple(i for i in range(4) if mask & (1 << i))
    if driver == "bpf-6pin":
        return (band,)
    if driver == "1x2-1pin":
        return (1,) if port == "1-B" else ()
    if driver == "2x1-1pin":
        return (1,) if port == "2-A" else ()
    if driver == "2x1-s52ka-2pin":
        return ({"TX-A": "1-A", "RX-A": "2-A"}.get(port, port),)
    if driver == "1x2-s52ka-2pin":
        return ({"1-TX": "1-A", "2-RX": "1-B"}.get(port, port),)
    # Includes interlocked switches, A50, and the per-selected-contact
    # estimate for devices (e.g. Ethernet Antenna Genius) without a coil map.
    return (port,)


class VisitState(NamedTuple):
    outputs: int
    owned: int
    active: int
    selections: int
    a1_first: int | None
    a1_last: int | None
    sweep_changes: int
    sweep_writes: int


class RelayModel:
    """Encode outputs and controller commands separately for fast tour comparisons."""

    def __init__(self, devices):
        self.devices = devices
        self.bits = {}

    def bit(self, key):
        return 1 << self.bits.setdefault(key, len(self.bits))

    def state(self, settings, frequencies=(), current_a1=None):
        pins = owned = active = selections = 0
        for uid, (port, band) in settings.items():
            owned |= self.bit(uid)
            if port is None:
                continue
            active |= self.bit(uid)
            selections |= self.bit((uid, port, band))
            if uid not in VIRTUAL:
                for output in outputs(
                    self.devices.get(uid, {}).get("relay_driver"), port, band
                ):
                    pins |= self.bit((uid, output))
        first = last = current_a1
        changes = writes = 0
        if frequencies and settings.get("A1-80", (None,))[0] == "1-SINK":
            ranges = [
                int(pattern, 2)
                for pattern, _ in groupby(map(a1_rx_pattern, frequencies))
            ]
            first, last = ranges[0], ranges[-1]
            changes = sum((a ^ b).bit_count() for a, b in zip(ranges, ranges[1:]))
            writes = 2 * (len(ranges) - 1)  # Deselect/reselect when crossing a range.
        return VisitState(pins, owned, active, selections, first, last, changes, writes)

    @staticmethod
    def transition(old, new):
        changes = (old.outputs ^ new.outputs).bit_count() + new.sweep_changes
        writes = (
            (old.owned ^ new.owned).bit_count()
            + (new.selections & ~old.selections).bit_count()
            + (old.active & new.owned & ~new.active).bit_count()
            + new.sweep_writes
        )
        if (
            old.a1_last is not None
            and new.a1_first is not None
            and old.a1_last != new.a1_first
        ):
            changes += (old.a1_last ^ new.a1_first).bit_count()
            writes += 2
        # The A1-80 driver holds its last outputs on release. The initial
        # range after entering a new chain has no independent readback.
        return changes, writes
