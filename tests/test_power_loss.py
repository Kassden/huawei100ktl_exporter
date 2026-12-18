"""Local SIGKILL integration: committed WAL rows and receipts survive restart."""
import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from telemetry_spool import TelemetrySpool


class PowerLossTests(unittest.TestCase):
    def test_committed_sample_baseline_and_receipt_survive_sigkill(self):
        with tempfile.TemporaryDirectory() as directory:
            path = directory + '/spool.db'
            program = '''
import sys,time
from datetime import datetime,timezone
from telemetry_spool import TelemetrySpool
s=TelemetrySpool(sys.argv[1],min_free_bytes=0).open()
with s.transaction():
 s.enqueue(source_ts=datetime.now(timezone.utc),measurement='alarm_events',site='s',device='d',fields={'alarm_code':2001.0},tags={'site_id':'s','device_id':'d'},line_protocol='alarm_events,site_id=s,device_id=d alarm_code=2001 1')
 s.set_state('last_alarm_snapshot',{'alarm_1':1})
r=s.pending_batch()[0]
s.mark_acknowledged([r])
s.set_state('alarm_receipt:'+r.payload_hash,{'accepted':True})
print(r.payload_hash,flush=True)
time.sleep(60)
'''
            process = subprocess.Popen([sys.executable, '-c', program, path], cwd=Path(__file__).resolve().parents[1], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                # Poll for committed receipt with a bounded wait, without a blocking readline.
                import selectors
                selector = selectors.DefaultSelector()
                selector.register(process.stdout, selectors.EVENT_READ)
                self.assertTrue(selector.select(timeout=10), 'child did not commit in time')
                payload_hash = process.stdout.readline().strip()
                selector.close()
                self.assertEqual(len(payload_hash), 64)
                os.kill(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
                spool = TelemetrySpool(path, min_free_bytes=0).open()
                try:
                    self.assertEqual(spool.stats()['spool_acknowledged'], 1)
                    self.assertEqual(spool.get_state('last_alarm_snapshot'), {'alarm_1': 1})
                    self.assertTrue(spool.get_state('alarm_receipt:'+payload_hash)['accepted'])
                    self.assertEqual(spool.conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
                finally:
                    spool.close()
            finally:
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=5)
