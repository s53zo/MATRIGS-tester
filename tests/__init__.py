"""Offline tests for the MATRIGS station software."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


def isolate_station_lock():
    work = TemporaryDirectory()
    unittest.addModuleCleanup(work.cleanup)
    lock = patch("daily.STATION_LOCK", Path(work.name) / "station.lock")
    lock.start()
    unittest.addModuleCleanup(lock.stop)
