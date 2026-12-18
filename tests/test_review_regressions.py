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


class ReviewRegressions(unittest.TestCase):
    def test_identity_distinguishes_partial_resolution_from_expected_serial_validation(self):
        collector = DataCollector()
        with patch.dict('os.environ', {'EXPECTED_DEVICE_SERIAL': ''}):
            self.assertEqual(collector.health_dimensions()['identity'], 'unresolved')
            collector.device_info = {'serial_number': 'observed'}
            self.assertEqual(collector.health_dimensions()['identity'], 'partial')
            collector.device_info['model'] = 'SUN2000'
            self.assertEqual(collector.health_dimensions()['identity'], 'resolved')
        with patch.dict('os.environ', {'EXPECTED_DEVICE_SERIAL': 'observed'}):
            self.assertEqual(collector.health_dimensions()['identity'], 'unverified')
            collector.identity_serial_observed = 'observed'
            collector.identity_link_id = collector.current_identity_link()
            self.assertEqual(collector.health_dimensions()['identity'], 'validated')
        with patch.dict('os.environ', {'EXPECTED_DEVICE_SERIAL': 'different'}):
            self.assertEqual(collector.health_dimensions()['identity'], 'mismatch')

    def test_first_verified_ntp_sync_reanchors_but_unverified_later_jump_is_invalid(self):
        collector = DataCollector()
        collector._clock_anchor = (1000, 10)
        collector._clock_sync_marker = None
        with patch('data_collector.time.time', return_value=2000), patch('data_collector.time.monotonic', return_value=20), patch.object(collector, '_read_clock_sync_marker', return_value=None):
            self.assertEqual(collector.clock_state(), 'clock_invalid')
        with patch('data_collector.time.time', return_value=1700000000), patch('data_collector.time.monotonic', return_value=20), patch.object(collector, '_read_clock_sync_marker', return_value=1):
            self.assertEqual(collector.clock_state(), 'synchronized')
        with patch('data_collector.time.time', return_value=1700003700), patch('data_collector.time.monotonic', return_value=120), patch.object(collector, '_read_clock_sync_marker', return_value=1):
            self.assertEqual(collector.clock_state(), 'clock_invalid')
        with patch('data_collector.time.time', return_value=1700003700), patch('data_collector.time.monotonic', return_value=120), patch.object(collector, '_read_clock_sync_marker', return_value=2):
            self.assertEqual(collector.clock_state(), 'synchronized')

    def test_clock_jump_back_does_not_clear_invalid_without_new_sync(self):
        collector = DataCollector()
        collector._clock_anchor = (1000, 10)
        collector._clock_sync_marker = 1
        with patch.object(collector, '_read_clock_sync_marker', return_value=1), patch('data_collector.time.monotonic', return_value=20):
            with patch('data_collector.time.time', return_value=2000):
                self.assertEqual(collector.clock_state(), 'clock_invalid')
            with patch('data_collector.time.time', return_value=1010):
                self.assertEqual(collector.clock_state(), 'clock_invalid')
        with patch.object(collector, '_read_clock_sync_marker', return_value=2):
            self.assertEqual(collector.clock_state(), 'synchronized')

    def test_failed_shutdown_dominates_running_boolean(self):
        async def run():
            collector = DataCollector()
            collector.is_running = True
            with patch.object(collector.modbus_client, 'close', side_effect=RuntimeError('shutdown failed')):
                with self.assertRaises(RuntimeError):
                    await collector.stop()
            self.assertEqual(collector.health_dimensions()['collector'], 'failed')
        asyncio.run(run())

    def test_actual_pymodbus_cancellation_cannot_continue_field_loop(self):
        async def run(method):
            async def connect_without_network(client):
                client.ctx.transport = Mock()
                return True
            collector = DataCollector()
            collector.COLLECTION_BUDGET_SECONDS = .03
            collector.IDENTITY_BUDGET_SECONDS = .03
            wrapper = HuaweiModbusClient('127.0.0.1', 502, 1, timeout=1)
            with patch.object(AsyncModbusTcpClient, 'connect', connect_without_network):
                await wrapper.connect()
            collector.modbus_client = wrapper
            with patch.object(wrapper.client.ctx, 'pdu_send') as send:
                started = asyncio.get_running_loop().time()
                if method == "_collect_telemetry_data":
                    with self.assertRaises(TimeoutError):
                        await getattr(collector, method)()
                else:
                    with patch.dict("os.environ", {"EXPECTED_DEVICE_SERIAL": ""}):
                        await getattr(collector, method)()
                self.assertLess(asyncio.get_running_loop().time() - started, .5)
                self.assertEqual(send.call_count, 1)
            wrapper.close()
        for method in ('_collect_telemetry_data', '_collect_device_info'):
            asyncio.run(run(method))



    def test_start_failure_and_closed_spool_remain_explicitly_readable(self):
        collector = DataCollector()
        self.assertEqual(collector.health_dimensions()['collector'], 'stopped')
        with patch('data_collector.config.spool.enabled', False), patch.dict('os.environ', {'ALARM_INGEST_URL': 'https://example.invalid/inbox'}):
            with self.assertRaisesRegex(RuntimeError, 'durable spool'):
                asyncio.run(collector.start())
        self.assertEqual(collector.get_status()['dimensions']['collector'], 'failed')
        with tempfile.TemporaryDirectory() as directory:
            collector.telemetry_spool = TelemetrySpool(directory+'/closed.db', min_free_bytes=0).open()
            collector.telemetry_spool.close()
            self.assertFalse(collector.get_status()['ready'])

    def test_expected_recovery_window_pauses_failures_and_actions(self):
        with tempfile.TemporaryDirectory() as directory:
            clock = [1000]
            def runner(command, timeout):
                if command[0] == 'ping':
                    return subprocess.CompletedProcess(command, 1, stdout='')
                return subprocess.CompletedProcess(command, 0, stdout='{}')
            dog = DtuWatchdog(WatchdogConfig(state_path=directory+'/state', event_log_path=directory+'/events', mode='auto'), runner=runner, now=lambda: clock[0])
            dog.record_action('last_vbus_cycle')
            dog.state.update(network_failures=11)
            clock[0] = 1060
            result = dog.evaluate()
            self.assertEqual(result['phase'], 'settling')
            self.assertEqual(result['network_failures'], 11)
            self.assertEqual(result['actions'], [])
            clock[0] = 1181
            self.assertEqual(dog.evaluate()['network_failures'], 12)

    def test_completed_identity_cleanup_reuses_allocated_pages_and_runs_without_drain(self):
        with tempfile.TemporaryDirectory() as directory:
            spool = TelemetrySpool(directory+'/spool.db', min_free_bytes=0).open()
            for i in range(180):
                spool.enqueue(source_ts=datetime(2026, 1, 1, tzinfo=timezone.utc)+timedelta(minutes=i),
                    measurement='test', site='s', device='d', fields={'power': i},
                    tags={'site_id': 's', 'device_id': 'd'}, line_protocol='test power='+str(i)+'x'*300)
            while spool.pending_batch():
                spool.mark_acknowledged(spool.pending_batch())
                spool.mark_drained(spool.acknowledged_batch())
            spool.conn.execute("UPDATE point_identity SET first_seen_at='2000-01-01'")
            # No pending rows: collection maintenance must still prune identities.
            spool.enqueue_collection([], {})
            self.assertEqual(spool.conn.execute('SELECT count(*) FROM point_identity').fetchone()[0], 0)
            spool.conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            allocated = spool._db_bytes()
            used = spool._capacity_bytes()
            self.assertLess(used, allocated)
            spool.max_bytes = used + (allocated-used)//2
            spool.enqueue(source_ts=datetime.now(timezone.utc), measurement='test', site='s', device='d',
                fields={'power': 1}, tags={'site_id': 's', 'device_id': 'd'}, line_protocol='test power=1')
            self.assertEqual(spool.stats()['spool_pending'], 1)
            spool.close()

    def test_lost_write_ack_transmits_once_in_actual_pymodbus_transaction(self):
        async def run():
            async def connect_without_network(client):
                client.ctx.transport = Mock()
                return True

            wrapper = HuaweiModbusClient('127.0.0.1', 502, 1, timeout=.001)
            with patch.object(AsyncModbusTcpClient, 'connect', connect_without_network):
                await wrapper.connect()
            self.assertEqual(wrapper.client.ctx.retries, 0)
            with patch.object(wrapper.client.ctx, 'pdu_send') as send:
                with self.assertRaises(Exception):
                    await wrapper.write_registers(40000, [1])
                self.assertEqual(send.call_count, 1)
            wrapper.close()

        asyncio.run(run())

    def test_malformed_health_timestamp_and_netcheck_never_crash_evaluation(self):
        with tempfile.TemporaryDirectory() as directory:
            for timestamp in (None, 42, [], {}, True):
                for netcheck in (None, [], True, 'running'):
                    def runner(command, timeout):
                        if command[0] == 'curl':
                            body = {'status': 'healthy', 'timestamp': timestamp}
                        elif command[:2] == ['tailscale', 'status']:
                            body = {'BackendState': 'Running', 'Self': {'Online': True}}
                        elif command[:2] == ['tailscale', 'netcheck']:
                            body = netcheck
                        else:
                            return subprocess.CompletedProcess(command, 0, stdout='')
                        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(body))
                    dog = DtuWatchdog(WatchdogConfig(state_path=directory+'/state', event_log_path=directory+'/events'), runner=runner, now=lambda: 2000)
                    dog.state['netcheck_evidence'] = {'observed_at': 'invalid'}
                    result = dog.evaluate()
                    self.assertEqual(result['exporter_health'], 'degraded')
                    self.assertEqual(result['tailscale_netcheck'], 'degraded')
                    self.assertEqual(result['actions'], [])


if __name__ == '__main__':
    unittest.main()
