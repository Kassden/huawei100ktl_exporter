"""Offline, bounded poll/serializer comparison. Run from repository root."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
import data_collector
from config import config
from influxdb_writer import TelemetryPoint, influxdb_writer
from test_sampling_optimization import fixture_collector
from telemetry_spool import TelemetrySpool


def measure(name, inputs, separate, standby, fallback=False):
    c, calls, _ = fixture_collector(fallback)
    samples = []
    timestamp = datetime(2026, 12, 19, tzinfo=timezone.utc)
    metadata_bytes = 0
    fingerprint = None
    if separate:
        fields = {k: str(v) for k, v in c.device_info.items()}
        metadata = influxdb_writer.device_info_payload(timestamp, 'fixture_device', 'fixture_site', fields)
        fingerprint = metadata['fingerprint']
        metadata_bytes = len(metadata['point']['line_protocol'].encode())
    with patch.dict(os.environ, {}, clear=True), \
         patch.object(config.exporter, 'configured_pv_inputs', inputs), \
         patch.object(config.exporter, 'standby_sampling_enabled', standby):
        for seconds in range(0, 301, 60):
            calls.clear()
            with patch.object(data_collector, 'time', SimpleNamespace(monotonic=lambda: float(seconds))):
                telemetry = asyncio.run(c._collect_telemetry_data())
            point = TelemetryPoint(timestamp + timedelta(seconds=seconds), 'fixture_device', 'fixture_site', telemetry, c.device_info, separate, fingerprint)
            line = influxdb_writer._create_point(point).to_line_protocol()
            samples.append({'elapsed_seconds': seconds, 'mode': c.sampling_mode,
                            'read_calls': len(calls), 'registers_requested': sum(n for _, n in calls),
                            'telemetry_utf8_bytes': len(line.encode())})
    return {'name': name, 'samples': samples, 'metadata_change_utf8_bytes': metadata_bytes,
            'total_read_calls': sum(s['read_calls'] for s in samples),
            'total_registers_requested': sum(s['registers_requested'] for s in samples),
            'total_telemetry_and_metadata_utf8_bytes': metadata_bytes + sum(s['telemetry_utf8_bytes'] for s in samples)}


def measure_delivery(name, inputs, separate, standby):
    """Include actual health and alarm serializer overhead, without network writes."""
    c, calls, _ = fixture_collector()
    timestamp = datetime(2026, 12, 19, tzinfo=timezone.utc)
    seconds = 0
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return timestamp + timedelta(seconds=seconds)
    with tempfile.TemporaryDirectory(prefix='exporter-phase2-fixture-') as directory:
        c.telemetry_spool = TelemetrySpool(directory + '/spool.db', min_free_bytes=0).open()
        try:
            with patch.dict(os.environ, {}, clear=True), \
                 patch.object(config.exporter, 'configured_pv_inputs', inputs), \
                 patch.object(config.exporter, 'metadata_mode', 'separate' if separate else 'legacy'), \
                 patch.object(config.exporter, 'standby_sampling_enabled', standby), \
                 patch.object(data_collector, 'datetime', Clock):
                for seconds in range(0, 301, 60):
                    with patch.object(data_collector, 'time', SimpleNamespace(monotonic=lambda: float(seconds))):
                        asyncio.run(c._collect_and_buffer_data())
            totals = {}
            for row in c.telemetry_spool.conn.execute('SELECT measurement, line_protocol FROM telemetry_spool'):
                item = totals.setdefault(row['measurement'], {'rows': 0, 'utf8_bytes': 0})
                item['rows'] += 1
                item['utf8_bytes'] += len(row['line_protocol'].encode())
            return {'name': name, 'measurements': totals,
                    'all_measurement_utf8_bytes': sum(v['utf8_bytes'] for v in totals.values())}
        finally:
            c.telemetry_spool.close()


def report():
    files = ['config.py', 'sampling_policy.py', 'data_collector.py', 'influxdb_writer.py',
             'telemetry_spool.py', 'tests/test_sampling_optimization.py', 'tests/measure_sampling_fixture.py',
             'modbus_client.py', 'tests/test_state_resilience.py', '.env.example']
    return {'fixture_version': 1,
            'fixture': 'heartbeat: standby bit=1/device=0xA000/power=0/all alarms=0; other registers=100; complete synthetic string identity',
            'scope': 'Actual collector register calls and actual Influx serializer. Six samples at 0..300 seconds inclusive. UTF-8 line protocol excludes newline, health/alarm rows, HTTP/TLS/gzip and network overhead. Metadata emitted once. No live traffic claim.',
            'source_sha256': {f: hashlib.sha256((ROOT / f).read_bytes()).hexdigest() for f in files},
            'delivery_cases': [measure_delivery('baseline_full_all20_legacy', tuple(range(1, 21)), False, False),
                               measure_delivery('optimized_standby_even10_separate', tuple(range(2, 21, 2)), True, True)],
            'cases': [measure('baseline_full_all20_legacy', tuple(range(1, 21)), False, False),
                      measure('optimized_full_even10_separate', tuple(range(2, 21, 2)), True, False),
                      measure('optimized_standby_even10_separate', tuple(range(2, 21, 2)), True, True),
                      measure('baseline_pv_fallback_all20_legacy', tuple(range(1, 21)), False, False, True),
                      measure('optimized_pv_fallback_even10_separate', tuple(range(2, 21, 2)), True, False, True)]}


if __name__ == '__main__':
    print(json.dumps(report(), indent=2, sort_keys=True))
