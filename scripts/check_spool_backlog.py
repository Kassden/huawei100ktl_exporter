#!/usr/bin/env python3
"""Synthetic minute-backlog SQLite replay, with no network or hardware changes."""
import argparse
from datetime import datetime, timezone, timedelta
import json
import tempfile
import time
from data_collector import DataCollector
from influxdb_writer import TelemetryPoint
from modbus_client import TELEMETRY_MAP
from telemetry_spool import TelemetrySpool


def run(days):
    count = days * 1440
    first = datetime(2026, 1, 1, tzinfo=timezone.utc)
    fields = {field: 0.0 for field in TELEMETRY_MAP}
    fields.update(inverter_state=3.0, grid_frequency=50.0)
    identity = {'model': 'SUN2000 fixture', 'serial_number': 'offline-replay-fixture', 'rated_power': 100}
    collector = DataCollector()
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix='spool-backlog-') as directory:
        spool = TelemetrySpool(directory+'/spool.db', min_free_bytes=0, max_bytes=1024**3).open()
        collector.telemetry_spool = spool
        def point(index):
            values = {**fields, 'active_power': float(index % 100)}
            return collector._spool_point_payload(TelemetryPoint(first+timedelta(minutes=index), 'fixture', 'fixture', values, identity))
        # Daily transactions accelerate fixture creation; process-kill tests
        # separately exercise the production minute-commit durability boundary.
        for day in range(days):
            spool.enqueue_collection([point(i) for i in range(day*1440, (day+1)*1440)], {})
        assert spool.stats()['spool_pending'] == count
        peak = spool.stats()['spool_bytes']
        spool.close()
        spool = TelemetrySpool(directory+'/spool.db', min_free_bytes=0).open()
        seen = set()
        injected = False
        while True:
            batch = spool.pending_batch()
            if not batch:
                break
            for record in batch:
                stamp = datetime.fromisoformat(record.source_ts.replace('Z', '+00:00'))
                index = int((stamp-first).total_seconds()/60)
                assert index not in seen
                assert record.fields == {**fields, 'active_power': float(index % 100)}
                assert record.tags['site_id'] == record.tags['device_id'] == 'fixture'
                assert record.tags['device_serial_number'] == identity['serial_number']
                seen.add(index)
            # This is an isolated sink: all fields and source times are checked
            # before acknowledgement/deletion, not a real InfluxDB delivery test.
            spool.mark_acknowledged(batch)
            spool.mark_drained(batch)
            if not injected:
                spool.enqueue(**point(count))
                assert any(row.source_ts == point(count)['source_ts'].isoformat().replace('+00:00', 'Z') for row in spool.pending_batch())
                injected = True
        assert seen == set(range(count+1))
        assert spool.stats()['spool_pending'] == spool.stats()['spool_acknowledged'] == 0
        assert spool.conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        spool.close()
    return {'passed': True, 'simulatedDays': days, 'minuteSamples': count, 'replayedIncludingFreshSample': len(seen),
            'fieldsPerSample': len(fields), 'peakAllocatedBytes': peak, 'elapsedSeconds': round(time.monotonic()-started, 2),
            'networkRequests': 0, 'temporaryDatabaseRemoved': True}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--days', type=int, default=45)
    args = parser.parse_args()
    if not 1 <= args.days <= 45:
        parser.error('--days must be in 1..45')
    print(json.dumps(run(args.days), sort_keys=True))
