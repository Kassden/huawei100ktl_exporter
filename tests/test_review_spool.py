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


class ReviewSpoolTests(unittest.TestCase):
    def test_wal_reuse_survives_repeated_collection_drain_cycles(self):
        with tempfile.TemporaryDirectory() as directory:
            spool = TelemetrySpool(directory+'/spool.db', max_bytes=300000, min_free_bytes=0).open()
            sizes = []
            for i in range(60):
                point = dict(source_ts=datetime(2026, 1, 1, tzinfo=timezone.utc)+timedelta(minutes=i),
                    measurement='test', site='s', device='d', fields={'power': i},
                    tags={'site_id': 's', 'device_id': 'd'}, line_protocol='test power='+str(i)+'x'*1000)
                spool.enqueue_collection([point], {})
                spool.mark_acknowledged(spool.pending_batch())
                spool.mark_drained(spool.acknowledged_batch())
                sizes.append(spool._db_bytes())
            self.assertEqual(spool.rejected_points, 0)
            self.assertLess(max(sizes), 400000)
            self.assertLess(spool.conn.execute('PRAGMA page_count').fetchone()[0], 30)
            self.assertEqual(spool.conn.execute('PRAGMA synchronous').fetchone()[0], 2)
            spool.close()

