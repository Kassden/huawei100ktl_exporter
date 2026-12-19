import asyncio
import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import patch, AsyncMock

from config import config, ExporterConfig
from data_collector import DataCollector
from influxdb_writer import TelemetryPoint, influxdb_writer
from modbus_client import TELEMETRY_MAP, DEVICE_MAP
from sampling_policy import ALARM_FIELDS, HEARTBEAT_FIELDS, standby_no_irradiation
from telemetry_spool import TelemetrySpool


def heartbeat():
    return dict.fromkeys(ALARM_FIELDS, 0) | {'active_power': 0, 'inverter_state': 1, 'device_state': 0xA000}


def fixture_collector(fallback=False):
    collector = DataCollector()
    calls = []
    signals = heartbeat()
    async def read(address, count):
        calls.append((address, count))
        if fallback and count > 2:
            raise RuntimeError('fixture unsupported block')
        for key, value in signals.items():
            if address == TELEMETRY_MAP[key]['address']:
                return [0, value] if count == 2 else [value]
        return [100] * count
    collector.modbus_client.read_holding_registers = read
    collector.device_info = {key: 'fixture_' + key for key in DEVICE_MAP}
    collector.identity_serial_observed = collector.device_info['serial_number']
    collector.identity_link_id = collector.current_identity_link()
    collector.device_info_observed_at = datetime(2026, 12, 19, tzinfo=timezone.utc)
    collector.clock_state = lambda: 'synchronized'
    return collector, calls, signals


class SamplingOptimizationTests(unittest.TestCase):
    def test_config_defaults_explicit_even_and_invalid_inputs(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(ExporterConfig().configured_pv_inputs, tuple(range(1, 21)))
        with patch.dict(os.environ, {'CONFIGURED_PV_INPUTS': '2,4,6,8,10,12,14,16,18,20'}):
            self.assertEqual(ExporterConfig().configured_pv_inputs, tuple(range(2, 21, 2)))
        for value in ('', '0', '21', '2,2', '2,no'):
            with patch.dict(os.environ, {'CONFIGURED_PV_INPUTS': value}), self.assertRaises(ValueError):
                ExporterConfig()
        with patch.dict(os.environ, {'NONCRITICAL_INTERVAL': '301'}), self.assertRaises(ValueError):
            ExporterConfig()
        with patch.dict(os.environ, {'DEVICE_METADATA_MODE': 'invalid'}), self.assertRaises(ValueError):
            ExporterConfig()
        for interval in (59, 301):
            with self.assertRaises(ValueError):
                ExporterConfig(noncritical_interval=interval)

    def test_standby_requires_all_current_consistent_evidence(self):
        def qualifies(values, clock=True, identity=True):
            return standby_no_irradiation(values, clock_synchronized=clock, current_identity=identity)
        self.assertTrue(qualifies(heartbeat()))
        for key in HEARTBEAT_FIELDS:
            for invalid in (None, float('nan'), float('inf'), True):
                self.assertFalse(qualifies(heartbeat() | {key: invalid}), (key, invalid))
        for key in ALARM_FIELDS:
            self.assertFalse(qualifies(heartbeat() | {key: 1}))
        for state in (0, 2, 3, 6, 7, 9, 0xFFFF):
            self.assertFalse(qualifies(heartbeat() | {'inverter_state': state}))
        for mode in (6, 0, 0x0200, 0xFFFF):
            self.assertFalse(qualifies(heartbeat() | {'device_state': mode}))
        self.assertFalse(qualifies(heartbeat(), clock=False))
        self.assertFalse(qualifies(heartbeat(), identity=False))
        self.assertFalse(qualifies(heartbeat() | {'active_power': .101}))
        self.assertFalse(qualifies(heartbeat() | {'active_power': -5}))

    def test_same_cycle_wake_and_five_minute_full_refresh(self):
        c, calls, signals = fixture_collector()
        with patch.dict(os.environ, {}, clear=True), patch.object(config.exporter, 'configured_pv_inputs', tuple(range(1, 21))):
            first = asyncio.run(c._collect_telemetry_data())
            self.assertEqual(len(calls), 39)
            calls.clear()
            reduced = asyncio.run(c._collect_telemetry_data())
            self.assertEqual(len(calls), 11)
            self.assertEqual(c.sampling_mode, 'standby_no_irradiation')
            self.assertEqual(set(c.intentionally_omitted_fields), set(TELEMETRY_MAP) - set(HEARTBEAT_FIELDS))
            self.assertTrue(all(reduced[k] == first[k] for k in HEARTBEAT_FIELDS))
            self.assertIsNone(reduced['pv1_voltage'])
            c._last_full_sample -= 300
            calls.clear()
            asyncio.run(c._collect_telemetry_data())
            self.assertEqual(len(calls), 39)
            for key, value in (('active_power', 500), ('device_state', 0x0200), ('inverter_state', 6), ('alarm_1', 1), ('number_of_major_alarms', 1)):
                signals[key] = value
                calls.clear()
                asyncio.run(c._collect_telemetry_data())
                self.assertEqual(c.sampling_mode, 'full')
                self.assertEqual(len(calls), 39)
                signals.update(heartbeat())

    def test_unknown_clock_identity_and_reconnect_fail_open(self):
        for invalid in ('clock', 'identity', 'reconnect', 'required_serial'):
            c, calls, _ = fixture_collector()
            c._last_full_sample = time.monotonic()
            if invalid == 'clock':
                c.clock_state = lambda: 'unknown'
            elif invalid == 'identity':
                c.identity_serial_observed = None
            elif invalid == 'reconnect':
                c.identity_link_id = ('old', 0)
            with patch.dict(os.environ, {'EXPECTED_DEVICE_SERIAL': 'mismatch'} if invalid == 'required_serial' else {}, clear=True):
                asyncio.run(c._collect_telemetry_data())
            self.assertEqual(c.sampling_mode, 'full')
            self.assertEqual(len(calls), 39)

    def test_only_configured_pv_ranges_read_and_measured_zero_kept(self):
        for fallback in (False, True):
            c, calls, _ = fixture_collector(fallback)
            with patch.object(config.exporter, 'configured_pv_inputs', (2, 4, 5)):
                result = asyncio.run(c._collect_telemetry_data())
            self.assertIsNone(result['pv1_voltage'])
            self.assertEqual(result['pv2_voltage'], 10)
            self.assertTrue(all(a >= 32018 for a, n in calls if 32016 <= a < 32056))
            self.assertIn((32022, 4), calls)
            self.assertNotIn((32016, 40), calls)
        c, _, _ = fixture_collector()
        c.modbus_client.read_holding_registers = AsyncMock(side_effect=lambda a, n: [0] * n)
        with patch.object(config.exporter, 'configured_pv_inputs', (2,)):
            result = asyncio.run(c._collect_telemetry_data())
        self.assertEqual(result['pv2_voltage'], 0)
        self.assertIn('pv2_voltage=0', influxdb_writer._create_point(TelemetryPoint(datetime.now(timezone.utc), 'dev', 'site', result)).to_line_protocol())

    def spool_collector(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        c, calls, signals = fixture_collector()
        c.telemetry_spool = TelemetrySpool(tmp.name + '/spool.db', min_free_bytes=0).open()
        self.addCleanup(lambda: c.telemetry_spool.close() if c.telemetry_spool else None)
        return c

    def test_health_omission_contract_and_local_status(self):
        c = self.spool_collector()
        c._last_full_sample = time.monotonic()
        with patch.dict(os.environ, {}, clear=True), patch.object(config.exporter, 'configured_pv_inputs', (2, 4)):
            asyncio.run(c._collect_and_buffer_data())
            health = next(r for r in c.telemetry_spool.pending_batch() if r.measurement == 'exporter_health')
            self.assertEqual(health.fields['sampling_policy_version'], 1)
            self.assertEqual(json.loads(health.fields['configured_pv_inputs']), [2, 4])
            self.assertIn('pv2_voltage', json.loads(health.fields['intentionally_omitted_fields']))
            self.assertNotIn('pv1_voltage', json.loads(health.fields['intentionally_omitted_fields']))
            self.assertFalse(set(HEARTBEAT_FIELDS) & set(c.intentionally_omitted_fields))
            self.assertEqual(c.field_observations['pv1_voltage']['status'], 'not_configured')
            self.assertEqual(c.field_observations['pv2_voltage']['status'], 'intentionally_omitted')
            self.assertEqual(c.health_dimensions()['collectionQuality'], 'complete')

    def test_metadata_atomic_rollback_reopen_and_on_change(self):
        c = self.spool_collector()
        metadata = c._metadata_payload()
        point = c._spool_point_payload(TelemetryPoint(datetime.now(timezone.utc), config.exporter.device_id, config.exporter.site_id, {'power': 0}, c.device_info, True))
        original = c.telemetry_spool.set_state
        def fail(key, value):
            if key == 'last_alarm_snapshot':
                raise RuntimeError('fixture interrupted after metadata insert')
            return original(key, value)
        with patch.object(c.telemetry_spool, 'set_state', side_effect=fail), self.assertRaises(RuntimeError):
            c.telemetry_spool.enqueue_collection([point], {}, metadata=metadata)
        self.assertEqual(c.telemetry_spool.stats()['spool_pending'], 0)
        self.assertIsNone(c.telemetry_spool.get_state(metadata['state_key']))
        c.telemetry_spool.enqueue_collection([point], {}, metadata=metadata)
        path = str(c.telemetry_spool.path)
        c.telemetry_spool.close()
        c.telemetry_spool = TelemetrySpool(path, min_free_bytes=0).open()
        c.telemetry_spool.enqueue_collection([point], {}, metadata=metadata)
        rows = c.telemetry_spool.pending_batch()
        self.assertEqual(len(rows), 2)
        info = next(r for r in rows if r.measurement == 'device_info')
        self.assertEqual(info.fields, metadata['point']['fields'])
        self.assertEqual(info.source_ts, '2026-12-19T00:00:00Z')
        self.assertEqual(info.line_protocol, metadata['point']['line_protocol'])
        self.assertNotIn('device_serial_number=', point['line_protocol'])
        c.telemetry_spool.mark_acknowledged(rows)
        c.telemetry_spool.mark_drained(rows)
        c.telemetry_spool.enqueue_collection([], {}, metadata=metadata)
        self.assertEqual(c.telemetry_spool.stats()['spool_pending'], 0)
        c.device_info['firmware_version'] = 'changed'
        c.telemetry_spool.enqueue_collection([], {}, metadata=c._metadata_payload())
        self.assertEqual(c.telemetry_spool.stats()['spool_pending'], 1)
        self.assertEqual(c.telemetry_spool.conn.execute('PRAGMA user_version').fetchone()[0], 1)

    def test_collector_metadata_is_on_change_and_legacy_without_spool(self):
        c = self.spool_collector()
        with patch.dict(os.environ, {}, clear=True), patch.object(c, '_queue_health'), patch.object(c, '_collect_telemetry_data', new=AsyncMock(return_value=heartbeat())):
            asyncio.run(c._collect_and_buffer_data())
            c.device_info_observed_at += timedelta(seconds=1)
            asyncio.run(c._collect_and_buffer_data())
        rows = c.telemetry_spool.pending_batch()
        self.assertEqual(sum(r.measurement == 'device_info' for r in rows), 1)
        c.telemetry_spool.close()
        c.telemetry_spool = None
        self.assertFalse(c.separate_metadata_enabled())
        point = TelemetryPoint(datetime.now(timezone.utc), 'dev', 'site', {'power': 0}, c.device_info, c.separate_metadata_enabled())
        self.assertIn('device_serial_number=', influxdb_writer._create_point(point).to_line_protocol())
        self.assertIn('device_serial_number', influxdb_writer.telemetry_tags(point))

    def test_metadata_readback_required_and_legacy_override(self):
        c = self.spool_collector()
        metadata = c._metadata_payload()
        c.telemetry_spool.enqueue_collection([], {}, metadata=metadata)
        rows = c.telemetry_spool.pending_batch()
        c.telemetry_spool.mark_acknowledged(rows)
        with patch.object(influxdb_writer, 'verify_spool_record_results', new=AsyncMock(return_value=[False])):
            self.assertFalse(asyncio.run(c._verify_and_drain_spool_rows(rows)))
        self.assertEqual(c.telemetry_spool.stats()['spool_acknowledged'], 1)
        with patch.object(influxdb_writer, 'verify_spool_record_results', new=AsyncMock(return_value=[True])):
            self.assertTrue(asyncio.run(c._verify_and_drain_spool_rows(rows)))
        self.assertEqual(c.telemetry_spool.stats()['spool_acknowledged'], 0)
        with patch.object(config.exporter, 'metadata_mode', 'legacy'):
            self.assertFalse(c.separate_metadata_enabled())
            self.assertIsNone(c._metadata_payload())

    def test_enqueue_failure_restores_full_sampling_deadline(self):
        c = self.spool_collector()
        with patch.dict(os.environ, {}, clear=True), patch.object(c, '_queue_health'), \
             patch.object(c.telemetry_spool, 'enqueue_collection', side_effect=RuntimeError('fixture capacity')):
            asyncio.run(c._collect_and_buffer_data())
        self.assertIsNone(c._last_full_sample)
        self.assertEqual(c.consecutive_collection_failures, 1)

    def test_version_link_canonical_coercion_changes_and_replay(self):
        c = self.spool_collector()
        c.device_info.update(rated_power=100, number_of_strings=20, unavailable=None)
        timestamp = c.device_info_observed_at
        info = c._metadata_payload()
        point = TelemetryPoint(timestamp, config.exporter.device_id, config.exporter.site_id,
                               {'active_power': 0}, c.device_info.copy(), True, info['fingerprint'])
        telemetry = c._spool_point_payload(point)
        self.assertEqual(telemetry['tags']['metadata_fingerprint'], info['fingerprint'])
        self.assertEqual(len(info['fingerprint']), 64)
        self.assertIn('metadata_fingerprint=' + info['fingerprint'], telemetry['line_protocol'])
        _, equivalent = influxdb_writer.device_metadata_version(point.device_id, point.site_id,
                             dict(reversed(list(c.device_info.items()))) | {'rated_power': 100.0})
        self.assertEqual(equivalent, info['fingerprint'])
        c.telemetry_spool.enqueue_collection([telemetry], {}, metadata=info)
        c.device_info['serial_number'] = 'replacement'
        c.device_info['rated_power'] = 110
        changed = influxdb_writer.device_info_payload(timestamp + timedelta(seconds=60), point.device_id, point.site_id, c.device_info)
        newer = c._spool_point_payload(TelemetryPoint(timestamp + timedelta(seconds=60), point.device_id, point.site_id,
                                         {'active_power': 1}, c.device_info, True, changed['fingerprint']))
        self.assertNotEqual(newer['tags']['metadata_fingerprint'], info['fingerprint'])
        self.assertEqual(newer['tags']['metadata_fingerprint'], changed['fingerprint'])
        c.telemetry_spool.enqueue_collection([newer], {}, metadata=changed)
        path = str(c.telemetry_spool.path)
        c.telemetry_spool.close()
        c.telemetry_spool = TelemetrySpool(path, min_free_bytes=0).open()
        rows = c.telemetry_spool.pending_batch()
        old = next(r for r in rows if r.line_protocol == telemetry['line_protocol'])
        self.assertEqual(old.tags['metadata_fingerprint'], info['fingerprint'])
        self.assertEqual(old.source_ts, '2026-12-19T00:00:00Z')
        self.assertEqual(len(rows), 4)

    def test_cached_or_unobserved_metadata_never_authorizes_version_link(self):
        for invalid in ('unobserved', 'reconnected', 'no_observation_time', 'payload_serial_mismatch'):
            with self.subTest(invalid=invalid):
                c = self.spool_collector()
                if invalid == 'unobserved':
                    c.identity_serial_observed = None
                elif invalid == 'reconnected':
                    c.identity_link_id = ('old', 0)
                elif invalid == 'no_observation_time':
                    c.device_info_observed_at = None
                else:
                    c.device_info['serial_number'] = 'different-from-current'
                with patch.dict(os.environ, {}, clear=True), patch.object(c, '_queue_health'), \
                     patch.object(c, '_collect_telemetry_data', new=AsyncMock(return_value=heartbeat())):
                    self.assertIsNone(c._metadata_payload())
                    asyncio.run(c._collect_and_buffer_data())
                rows = c.telemetry_spool.pending_batch()
                row = next(r for r in rows if r.measurement == config.influxdb.measurement)
                self.assertNotIn('metadata_fingerprint', row.tags)
                self.assertNotIn('device_serial_number', row.tags)
                self.assertFalse(any(r.measurement == 'device_info' for r in rows))

    def test_delayed_metadata_keeps_exact_link_through_telemetry_first_replay(self):
        c = self.spool_collector()
        with patch.dict(os.environ, {}, clear=True), patch.object(c, '_queue_health'), \
             patch.object(c, '_collect_telemetry_data', new=AsyncMock(return_value=heartbeat())):
            asyncio.run(c._collect_and_buffer_data())
        rows = c.telemetry_spool.pending_batch()
        telemetry = next(r for r in rows if r.measurement == config.influxdb.measurement)
        metadata = next(r for r in rows if r.measurement == 'device_info')
        self.assertEqual(telemetry.tags['metadata_fingerprint'], metadata.tags['metadata_fingerprint'])
        original_line = metadata.line_protocol
        # Cloud can see telemetry while metadata remains pending: no current-identity substitution.
        c.telemetry_spool.mark_acknowledged([telemetry])
        with patch.object(influxdb_writer, 'verify_spool_record_results', new=AsyncMock(return_value=[True])):
            self.assertTrue(asyncio.run(c._verify_and_drain_spool_rows([telemetry])))
        c.device_info['rated_power'] = 999
        path = str(c.telemetry_spool.path)
        c.telemetry_spool.close()
        c.telemetry_spool = TelemetrySpool(path, min_free_bytes=0).open()
        delayed = next(r for r in c.telemetry_spool.pending_batch() if r.measurement == 'device_info')
        self.assertEqual(delayed.line_protocol, original_line)
        self.assertEqual(delayed.tags['metadata_fingerprint'], telemetry.tags['metadata_fingerprint'])
        self.assertNotEqual(delayed.fields.get('rated_power'), 999)
        # The serializer cannot infer current provenance from a cached dictionary alone.
        ungranted = TelemetryPoint(datetime.now(timezone.utc), 'dev', 'site', {'power': 0}, c.device_info, True)
        self.assertNotIn('metadata_fingerprint', influxdb_writer.telemetry_tags(ungranted))

    def test_failed_forced_full_retries_in_standby_until_complete(self):
        for failure_kind in ('read_error', 'deadline'):
            with self.subTest(failure_kind=failure_kind):
                c = self.spool_collector()
                original_read = c.modbus_client.read_holding_registers
                failed = False
                power = 0
                seconds = 0
                async def read(address, count):
                    if address == TELEMETRY_MAP['active_power']['address']:
                        return [0, power]
                    if failed and address == TELEMETRY_MAP['cabinet_temperature']['address']:
                        if failure_kind == 'deadline':
                            await asyncio.sleep(.02)
                        raise RuntimeError('fixture optional read failed')
                    return await original_read(address, count)
                c.modbus_client.read_holding_registers = read
                with patch.dict(os.environ, {}, clear=True), patch('data_collector.datetime', wraps=datetime) as clock:
                    clock.now.side_effect = lambda tz=None: datetime(2026, 12, 19, tzinfo=timezone.utc) + timedelta(seconds=seconds)
                    asyncio.run(c._collect_and_buffer_data())
                    self.assertIsNotNone(c._last_full_sample)
                    seconds, power, failed = 60, 500, True
                    if failure_kind == 'deadline':
                        c.COLLECTION_BUDGET_SECONDS = .01
                    asyncio.run(c._collect_and_buffer_data())
                    self.assertIsNone(c._last_full_sample)
                    self.assertEqual(c.field_observations['cabinet_temperature']['status'], 'missing')
                    # Returning to standby must retry full, and keep failed evidence missing.
                    seconds, power = 120, 0
                    asyncio.run(c._collect_and_buffer_data())
                    self.assertEqual(c.sampling_mode, 'full')
                    self.assertEqual(c.intentionally_omitted_fields, [])
                    self.assertIsNone(c._last_full_sample)
                    self.assertEqual(c.field_observations['cabinet_temperature']['status'], 'missing')
                    self.assertEqual(c.health_dimensions()['collectionQuality'], 'partial')
                    seconds, failed = 180, False
                    c.COLLECTION_BUDGET_SECONDS = 45
                    asyncio.run(c._collect_and_buffer_data())
                    self.assertEqual(c.sampling_mode, 'full')
                    self.assertEqual(c.field_observations['cabinet_temperature']['status'], 'measured')
                    self.assertIsNotNone(c._last_full_sample)
                    seconds = 240
                    asyncio.run(c._collect_and_buffer_data())
                    self.assertEqual(c.sampling_mode, 'standby_no_irradiation')
                    self.assertEqual(c.field_observations['cabinet_temperature']['status'], 'intentionally_omitted')


if __name__ == '__main__':
    unittest.main()
