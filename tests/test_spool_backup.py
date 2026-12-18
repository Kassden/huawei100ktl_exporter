import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from telemetry_spool import TelemetrySpool


class BackupTests(unittest.TestCase):
    def test_online_backup_readback_preserves_receipts_without_replacing_new_live_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            source, destination = Path(directory)/'live.db', Path(directory)/'backup.db'
            spool = TelemetrySpool(str(source), min_free_bytes=0).open()
            point = dict(source_ts=datetime.now(timezone.utc), measurement='m', site='s', device='d',
                         tags={'site_id': 's', 'device_id': 'd'}, fields={'power': 1}, line_protocol='m power=1')
            spool.enqueue(**point)
            spool.set_state('alarm_receipt:test', {'accepted': True})
            result = subprocess.run([sys.executable, 'scripts/spool_backup.py', str(source), str(destination)], capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(result.stdout)['rows'], {'pending': 1})
            self.assertEqual(os.stat(destination).st_mode & 0o777, 0o600)
            spool.set_state('newer_state', {'preserve': True})
            again = subprocess.run([sys.executable, 'scripts/spool_backup.py', str(source), str(destination)], capture_output=True)
            self.assertNotEqual(again.returncode, 0)
            self.assertEqual(spool.get_state('newer_state'), {'preserve': True})
            with sqlite3.connect(destination) as restored:
                self.assertEqual(restored.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
                self.assertEqual(restored.execute("SELECT count(*) FROM collector_state WHERE key='alarm_receipt:test'").fetchone()[0], 1)
                self.assertEqual(restored.execute("SELECT count(*) FROM collector_state WHERE key='newer_state'").fetchone()[0], 0)
            spool.close()

    def test_missing_source_is_not_created(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)/'missing.db'
            result = subprocess.run([sys.executable, 'scripts/spool_backup.py', str(source), str(Path(directory)/'backup.db')], capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(source.exists())
