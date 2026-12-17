import asyncio
import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import Mock, patch

from dtu_watchdog import DtuWatchdog, WatchdogConfig
from modbus_client import HuaweiModbusClient
from pymodbus.client import AsyncModbusTcpClient
from telemetry_spool import TelemetrySpool
from data_collector import DataCollector


class ReviewWatchdogTests(unittest.TestCase):
    def test_settling_display_uses_remaining_monotonic_after_wall_step(self):
        with tempfile.TemporaryDirectory() as directory:
            wall, mono = [1000], [10]
            def runner(command, timeout):
                return subprocess.CompletedProcess(command, 1, stdout='')
            dog = DtuWatchdog(WatchdogConfig(state_path=directory+'/state', event_log_path=directory+'/events'), runner=runner, now=lambda: wall[0])
            dog.monotonic = lambda: mono[0]
            dog.boot_id = 'test-boot'
            dog.record_action('last_vbus_cycle')
            for stepped in (5000, 100):
                wall[0], mono[0] = stepped, 40
                result = dog.evaluate()
                self.assertEqual(result['phase'], 'settling')
                self.assertEqual(result['settling_until'], stepped + 150)

