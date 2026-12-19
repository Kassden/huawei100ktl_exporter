import asyncio
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, Mock, patch

import alarm_ingest
import data_collector
from data_collector import DataCollector
from dtu_watchdog import DtuWatchdog, WatchdogConfig
from influxdb_writer import AlarmEventPoint, TelemetryPoint, UploadResult
from modbus_client import HuaweiModbusClient
from telemetry_spool import TelemetrySpool


class ResilienceTests(unittest.TestCase):
    def collector(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        collector = DataCollector()
        collector.telemetry_spool = TelemetrySpool(directory.name + '/spool.db', min_free_bytes=0).open()
        self.addCleanup(lambda: collector.telemetry_spool.close())
        return collector

    def point(self, collector, index=0):
        collector._enqueue_spool_point(TelemetryPoint(datetime.now(timezone.utc) + timedelta(seconds=index), 'dev', 'site', {'active_power': index}))

    def test_cleanup_retains_referenced_and_quarantined_identities(self):
        c = self.collector()
        for i in range(3):
            self.point(c, i)
        rows = c.telemetry_spool.pending_batch()
        c.telemetry_spool.mark_acknowledged([rows[0]])
        c.telemetry_spool.mark_drained([rows[0]])
        c.telemetry_spool.quarantine(rows[1], 'invalid')
        c.telemetry_spool.conn.execute("UPDATE point_identity SET first_seen_at='2000-01-01'")
        self.assertEqual(c.telemetry_spool.cleanup_identities(), 1)
        self.assertEqual(c.telemetry_spool.conn.execute('SELECT count(*) FROM point_identity').fetchone()[0], 2)
        self.assertEqual(c.telemetry_spool.conn.execute('PRAGMA synchronous').fetchone()[0], 2)

    def test_rejection_survives_transaction_rollback_and_restart(self):
        c = self.collector()
        c.telemetry_spool.max_bytes = 1
        with self.assertRaises(RuntimeError):
            c.telemetry_spool.enqueue_collection([c._spool_point_payload(TelemetryPoint(datetime.now(timezone.utc), 'dev', 'site', {'power': 1}))], {})
        path = str(c.telemetry_spool.path)
        c.telemetry_spool.close()
        c.telemetry_spool = TelemetrySpool(path, min_free_bytes=0).open()
        self.assertEqual(c.telemetry_spool.stats()['spool_rejected_points'], 1)

    def test_missing_alarm_read_preserves_baseline_and_initial_active(self):
        c = self.collector()
        now = datetime.now(timezone.utc)
        initial = c._build_alarm_events({'alarm_1': 1}, now)
        self.assertTrue(initial[0].initial_active)
        self.assertIsNone(initial[0].previous_value)
        self.assertEqual(c._build_alarm_events({'alarm_1': None}, now), [])
        clear = c._build_alarm_events({'alarm_1': 0}, now)
        self.assertEqual(clear[0].previous_value, 1)
        self.assertFalse(clear[0].initial_active)

    def test_invalid_line_isolated_and_auth_never_quarantines(self):
        c = self.collector()
        for i in range(4):
            self.point(c, i)
        rows = c.telemetry_spool.pending_batch()
        bad = rows[1].id
        async def write(batch):
            return UploadResult('invalid' if any(r.id == bad for r in batch) else 'accepted')
        with patch.object(data_collector.influxdb_writer, 'write_spool_records', side_effect=write):
            self.assertFalse(asyncio.run(c._write_isolated(rows)))
        stats = c.telemetry_spool.stats()
        self.assertEqual((stats['spool_acknowledged'], stats['spool_quarantined']), (3, 1))
        self.point(c, 9)
        with patch.object(data_collector.influxdb_writer, 'write_spool_records', new=AsyncMock(return_value=UploadResult('auth'))):
            asyncio.run(c._write_isolated(c.telemetry_spool.pending_batch()))
        self.assertEqual(c.telemetry_spool.stats()['spool_quarantined'], 1)

    def test_alarm_receipt_retry_after_restart(self):
        c = self.collector()
        c._enqueue_spool_alarm_event(AlarmEventPoint(datetime.now(timezone.utc), 'dev', 'site', 'alarm_transition', 'alarm_1', 0, 1, 2001, 'major'))
        rows = c.telemetry_spool.pending_batch()
        c.telemetry_spool.mark_acknowledged(rows)
        with patch('alarm_ingest.deliver', new=AsyncMock(return_value=set())), patch.object(data_collector.influxdb_writer, 'verify_spool_record_results', new=AsyncMock(return_value=[True])):
            self.assertFalse(asyncio.run(c._verify_and_drain_spool_rows(rows)))
        path = str(c.telemetry_spool.path)
        c.telemetry_spool.close()
        c.telemetry_spool = TelemetrySpool(path, min_free_bytes=0).open()
        c.telemetry_spool.conn.execute('UPDATE telemetry_spool SET next_attempt_at=NULL')
        retry = c.telemetry_spool.acknowledged_batch()
        self.assertEqual(alarm_ingest.event_envelope(retry[0])['eventId'], rows[0].payload_hash)
        with patch('alarm_ingest.deliver', new=AsyncMock(return_value={rows[0].payload_hash})), patch.object(data_collector.influxdb_writer, 'verify_spool_record_results', new=AsyncMock(return_value=[True])):
            self.assertTrue(asyncio.run(c._verify_and_drain_spool_rows(retry)))
        self.assertEqual(c.telemetry_spool.stats()['spool_acknowledged'], 0)

    def test_ingest_envelope_scope_and_ack_filter(self):
        c = self.collector()
        c._enqueue_spool_alarm_event(AlarmEventPoint(datetime.now(timezone.utc), 'dev', 'site', 'alarm_transition', 'alarm_1', None, 1, 2001, 'major', initial_active=True))
        rows = c.telemetry_spool.pending_batch()
        response = Mock(status_code=200, content=b'{}')
        response.json.return_value = {'acceptedEventIds': [rows[0].payload_hash, 'foreign']}
        with patch.dict(os.environ, {'ALARM_INGEST_URL': 'https://example.invalid/api/solar/alarm-ingest', 'ALARM_INGEST_TOKEN': 'device-test'}), patch('alarm_ingest.requests.post', return_value=response) as post:
            self.assertEqual(asyncio.run(alarm_ingest.deliver(rows)), {rows[0].payload_hash})
        body = post.call_args.kwargs['json']
        self.assertEqual(body['schemaVersion'], 1)
        self.assertTrue(body['events'][0]['initialActive'])
        self.assertNotIn('site', body['events'][0])
        self.assertFalse(post.call_args.kwargs['allow_redirects'])

    def test_shared_bus_serializes_two_clients(self):
        async def run():
            clients = [HuaweiModbusClient('host', 502, 1) for _ in range(2)]
            active = 0
            async def transaction(*args, **kwargs):
                nonlocal active
                active += 1
                self.assertEqual(active, 1)
                await asyncio.sleep(.01)
                active -= 1
                return Mock(isError=lambda: False, registers=[1])
            for client in clients:
                client.client = Mock(connected=True, read_holding_registers=transaction, write_register=transaction)
            await asyncio.gather(clients[0].read_holding_registers(1, 1), clients[1].write_registers(1, [1]))
            self.assertEqual(clients[0].health_state, 'responding')
        asyncio.run(run())

    def test_watchdog_rejects_malformed_expired_and_auth_evidence(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for body in ('{}', 'not json', '{"status":"healthy","timestamp":"1970-01-01T00:00:00Z"}', '{"status":"unhealthy"}'):
            def runner(command, timeout):
                return subprocess.CompletedProcess(command, 0, stdout=json.dumps({'BackendState': 'NeedsLogin', 'Self': {'Online': False}}) if command[:2] == ['tailscale', 'status'] else body)
            dog = DtuWatchdog(WatchdogConfig(state_path=directory.name+'/state', event_log_path=directory.name+'/events', mode='auto'), runner=runner, now=lambda: 2000)
            result = dog.evaluate()
            self.assertNotEqual(result['exporter_health'], 'healthy')
            self.assertNotEqual(result['tailscale_status'], 'healthy')
            self.assertEqual(result['actions'], [])

    def test_health_heartbeat_bounded_and_partial_fields_visible(self):
        c = self.collector()
        c.field_observations = {'active_power': {'present': True}}
        now = datetime.now(timezone.utc)
        c.last_successful_collection_at = now
        c._queue_health(now)
        c._queue_health(now + timedelta(seconds=1))
        self.assertEqual(c.telemetry_spool.stats()['spool_pending'], 1)
        self.assertIn('alarm_1', c.health_dimensions()['missingCriticalFields'])
        self.assertEqual(c.telemetry_spool.pending_batch()[0].measurement, 'exporter_health')
        c.last_successful_collection_at = now + timedelta(hours=1)
        self.assertFalse(c.is_collection_fresh())

    def test_stop_waits_for_active_job_before_close(self):
        async def run():
            c = self.collector()
            c.is_running = True
            order = []
            c.scheduler = Mock(running=True)
            c.modbus_client.close = lambda: order.append('closed')
            async def job():
                c._active_jobs.add(asyncio.current_task())
                await asyncio.sleep(.01)
                order.append('finished')
                c._active_jobs.discard(asyncio.current_task())
            task = asyncio.create_task(job())
            await asyncio.sleep(0)
            with patch.object(data_collector.influxdb_writer, 'disconnect', new=AsyncMock()):
                await c.stop()
            await task
            self.assertEqual(order, ['finished', 'closed'])
        asyncio.run(run())

    def test_gzip_enabled_at_client_construction(self):
        from influxdb_writer import InfluxDBWriter
        from config import config
        writer = InfluxDBWriter()
        with patch.object(config.influxdb, 'token', 'test-only'), patch('influxdb_writer.InfluxDBClient') as client:
            client.return_value.ping.return_value = True
            self.assertTrue(asyncio.run(writer.connect()))
            self.assertTrue(client.call_args.kwargs['enable_gzip'])

    def test_modbus_total_deadline_does_not_replay_write(self):
        async def run():
            client = HuaweiModbusClient('test', 502, 1, timeout=.01)
            calls = []
            async def stalled(*args, **kwargs):
                calls.append(1)
                await asyncio.sleep(10)
            client.client = Mock(connected=True, write_register=stalled)
            with self.assertRaises(TimeoutError):
                await client.write_registers(1, [1])
            self.assertEqual(len(calls), 1)
            self.assertEqual(client.health_state, 'degraded')
        asyncio.run(run())

    def test_write_error_classification_requires_point_diagnostic(self):
        from influxdb_writer import InfluxDBWriter
        from influxdb_client.rest import ApiException
        c = self.collector()
        self.point(c)
        writer = InfluxDBWriter()
        writer._initialized = True
        writer.client = Mock()
        writer.write_api = Mock()
        for status, body, kind in [(401, '', 'auth'), (403, '', 'auth'), (429, '', 'retryable'), (503, '', 'retryable'), (413, '', 'split'), (400, 'bad request configuration', 'retryable'), (422, 'field type conflict', 'invalid')]:
            error = ApiException(status=status)
            error.body = body
            writer.write_api.write.side_effect = error
            result = asyncio.run(writer.write_spool_records(c.telemetry_spool.pending_batch()))
            self.assertEqual(result.kind, kind)

    def test_pv_contiguous_block_and_individual_fallback(self):
        for fail_block in (False, True):
            c = self.collector()
            calls = []
            async def read(address, count):
                calls.append((address, count))
                if count == 40 and fail_block:
                    raise RuntimeError('unsupported block')
                return [100] * count
            c.modbus_client.read_holding_registers = read
            telemetry = asyncio.run(c._collect_telemetry_data())
            self.assertEqual(telemetry['pv1_voltage'], 10)
            self.assertEqual(telemetry['pv20_current'], 1)
            self.assertIn((32016, 40), calls)
            self.assertEqual((32016, 1) in calls, fail_block)


    def test_budget_retains_power_and_persists_partial_quality(self):
        from modbus_client import TELEMETRY_MAP
        async def run(stall_at):
            c = self.collector()
            c.COLLECTION_BUDGET_SECONDS = .03
            c.is_running = True
            c.lifecycle_state = 'running'
            c.device_info = {key: 'known' for key in data_collector.DEVICE_MAP}
            calls = []
            async def read(address, count):
                calls.append(address)
                if address == TELEMETRY_MAP[stall_at]['address']:
                    await asyncio.sleep(10)
                return [100] * count
            c.modbus_client.read_holding_registers = read
            started = asyncio.get_running_loop().time()
            await c._collect_and_buffer_data()
            self.assertLess(asyncio.get_running_loop().time() - started, .5)
            self.assertEqual(calls[0], TELEMETRY_MAP['active_power']['address'])
            self.assertEqual(calls[-1], TELEMETRY_MAP[stall_at]['address'])
            rows = c.telemetry_spool.pending_batch()
            self.assertTrue(any('active_power=' in row.line_protocol for row in rows))
            self.assertTrue(any(row.measurement == 'exporter_health' and 'collection_quality=\"partial\"' in row.line_protocol for row in rows))
            self.assertTrue(c.field_observations['active_power']['present'])
            self.assertFalse(c.field_observations[stall_at]['present'])
            self.assertEqual(c.consecutive_collection_failures, 0)
            if stall_at == 'inverter_state':
                self.assertEqual(c.health_dimensions()['collector'], 'degraded')
                self.assertIn('inverter_state', c.health_dimensions()['missingCriticalFields'])
            else:
                self.assertEqual(calls[:len(c.CRITICAL_TELEMETRY_FIELDS)], [TELEMETRY_MAP[k]['address'] for k in c.CRITICAL_TELEMETRY_FIELDS])
        for stall_at in ('inverter_state', 'grid_voltage_L1_L2'):
            asyncio.run(run(stall_at))

    def test_identity_optional_expiry_starts_and_persists_known_identity(self):
        from modbus_client import DEVICE_MAP
        async def run(expected):
            c = self.collector()
            c.IDENTITY_BUDGET_SECONDS = .03
            calls = []
            serial = [int.from_bytes(b'SN', 'big')]
            async def read(address, count):
                calls.append(address)
                if address == DEVICE_MAP['serial_number']['address']:
                    return serial
                await asyncio.sleep(10)
            c.modbus_client.read_holding_registers = read
            c.modbus_client.connect = AsyncMock()
            with patch.dict(os.environ, {'EXPECTED_DEVICE_SERIAL': expected}), patch.object(data_collector.config.spool, 'enabled', False), patch.object(data_collector.influxdb_writer, 'connect', new=AsyncMock(return_value=True)), patch.object(data_collector.influxdb_writer, 'disconnect', new=AsyncMock()), patch.object(c, '_collect_and_buffer_data', new=AsyncMock()), patch.object(c, '_upload_batch', new=AsyncMock()), patch.object(data_collector, 'AsyncIOScheduler') as scheduler:
                started = asyncio.get_running_loop().time()
                if expected == 'wrong':
                    with self.assertRaisesRegex(RuntimeError, 'serial'):
                        await c.start()
                    self.assertFalse(c.is_running)
                else:
                    await c.start()
                    self.assertTrue(c.is_running)
                    self.assertEqual(c.telemetry_spool.get_state('device_identity')['serial_number'], 'SN')
                    scheduler.return_value.start.assert_called_once()
                self.assertLess(asyncio.get_running_loop().time() - started, .5)
            self.assertEqual(calls, [DEVICE_MAP[k]['address'] for k in ('serial_number', 'model')])
        for expected in ('', 'SN', 'wrong'):
            asyncio.run(run(expected))

    def test_no_usable_telemetry_and_unresolved_required_serial_fail(self):
        async def run():
            c = self.collector()
            c.modbus_client.read_holding_registers = AsyncMock(side_effect=RuntimeError('unavailable'))
            with self.assertRaisesRegex(RuntimeError, 'any telemetry'):
                await c._collect_telemetry_data()
            c.IDENTITY_BUDGET_SECONDS = .02
            async def stall(*args):
                await asyncio.sleep(10)
            c.modbus_client.read_holding_registers = stall
            with patch.dict(os.environ, {'EXPECTED_DEVICE_SERIAL': 'required'}):
                with self.assertRaisesRegex(RuntimeError, 'serial'):
                    await c._collect_device_info()
        asyncio.run(run())
