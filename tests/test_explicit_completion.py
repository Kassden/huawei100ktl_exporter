import asyncio
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from datetime import datetime, timezone

from config import config
from dtu_watchdog import DtuWatchdog, WatchdogConfig, RecoveryActionOutcome
from data_collector import DataCollector, ALARM_TRANSITION_FIELDS
from influxdb_writer import InfluxDBWriter
from modbus_client import HuaweiModbusClient
from telemetry_spool import TelemetrySpool


class ExplicitCompletionTests(unittest.TestCase):
    def test_action_outcome_never_depends_on_human_message(self):
        with tempfile.TemporaryDirectory() as directory:
            dog = self.dog(directory)
            dog.reconnect_modem = Mock(return_value=RecoveryActionOutcome(
                'command_succeeded', 'activation_succeeded', 'failed is merely a word in this display text'))
            dog.perform_action('reconnect_modem')
            state = self.dog(directory).state['recovery']
            self.assertEqual(state['result'], 'command_succeeded')
            self.assertEqual(state['reason'], 'activation_succeeded')
        with tempfile.TemporaryDirectory() as directory:
            dog = self.dog(directory)
            dog.reconnect_modem = Mock(return_value='reconnected')
            dog.perform_action('reconnect_modem')
            self.assertEqual(dog.state['recovery']['result'], 'unknown')
            self.assertEqual(self.dog(directory).evaluate()['actions'], [])

    def dog(self, directory, now=lambda: 10000):
        return DtuWatchdog(WatchdogConfig(state_path=directory+'/state', event_log_path=directory+'/events', mode='auto', networkmanager_connection='modem'),
                           runner=lambda c, t: subprocess.CompletedProcess(c, 1, stdout=''), now=now)

    def test_corrupt_and_invalid_states_never_reset_into_auto_recovery(self):
        for content in ('{', '[]', '{"modem_reconnects": [null]}', '{"network_failures": "bad"}', '{"action_clocks": []}', '{"evaluation_clock": {}}'):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as directory:
                Path(directory+'/state').write_text(content)
                dog = self.dog(directory)
                import base64
                self.assertEqual(base64.b64decode(dog.state["rejected_state_bytes_base64"]).decode(), content)
                for _ in range(15):
                    result = dog.evaluate()
                    self.assertEqual(result['actions'], [])
                    self.assertEqual(result['phase'], 'blocked')
                self.assertTrue(self.dog(directory).state['recovery_blocked'])

    def test_interruption_before_side_effect_is_durable_and_not_repeated(self):
        with tempfile.TemporaryDirectory() as directory:
            dog = self.dog(directory)
            def interrupted():
                raise KeyboardInterrupt()
            dog.reconnect_modem = interrupted
            with self.assertRaises(KeyboardInterrupt):
                dog.perform_action('reconnect_modem')
            restarted = self.dog(directory)
            self.assertEqual(restarted.state['recovery']['result'], 'interrupted_unknown')
            self.assertEqual(restarted.evaluate()['actions'], [])

    def test_action_failure_and_exact_exhaustion_survive_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            dog = self.dog(directory)
            dog.perform_action('reconnect_modem')
            state = self.dog(directory).state
            self.assertEqual(state['recovery']['result'], 'failed')
            self.assertEqual(len(state['modem_reconnects']), 1)
            dog.state['modem_reconnects'] = [10000]*3
            self.assertIn('modem_reconnects_budget_exhausted', dog.recovery_reasons())

    def test_legacy_migration_retains_budgets_on_new_boot_forward_wall(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory+'/state').write_text(json.dumps({'modem_reconnects': [1, 2, 3], 'last_modem_reconnect': 3}))
            dog = self.dog(directory)
            dog.evaluate()
            self.assertEqual(dog.state['modem_reconnects'], [10000]*3)
            self.assertFalse(dog.can_reconnect_modem())
            self.assertEqual(dog.state['migration']['previous_result'], 'legacy_unknown')
            self.assertEqual(dog.state['recovery']['phase'], 'settling')
            self.assertEqual(dog.state['recovery']['result'], 'legacy_unknown')

    def test_writer_offline_initialization_and_close_evidence(self):
        async def run():
            writer = InfluxDBWriter()
            with patch.object(config.influxdb, 'token', 'test-only'), patch('influxdb_writer.InfluxDBClient') as client:
                client.return_value.ping.side_effect = RuntimeError('offline')
                self.assertTrue(await writer.connect())
                client.return_value.ping.assert_not_called()
                self.assertEqual(writer.evidence()['delivery'], 'unknown')
                client.return_value.write_api.return_value.write.side_effect = RuntimeError('offline')
                self.assertFalse(await writer.write_points([]))
                self.assertEqual(writer.evidence()['delivery'], 'write_failed')
                await writer.disconnect()
                self.assertFalse(writer.is_initialized())
                self.assertEqual(writer.lifecycle_state, 'closed')
        with patch.object(config.exporter, 'retry_attempts', 0):
            asyncio.run(run())

    def test_alarm_baseline_partial_persistence_and_unknown_severity(self):
        collector = DataCollector()
        self.assertEqual(collector.alarm_baseline()['state'], 'uninitialized')
        events = collector._build_alarm_events({'alarm_1': 1}, datetime.now(timezone.utc))
        self.assertTrue(events)
        self.assertTrue(events[0].initial_active)
        self.assertIsNone(events[0].previous_value)
        self.assertEqual(collector.alarm_baseline()['state'], 'partial')
        self.assertEqual(collector._calculate_alarm_severity({}), 'unknown')
        with tempfile.TemporaryDirectory() as directory:
            spool = TelemetrySpool(directory+'/spool.db', min_free_bytes=0).open()
            spool.enqueue_collection([], collector.last_alarm_snapshot)
            self.assertEqual(spool.get_state('alarm_baseline'), collector.alarm_baseline())
            spool.close()
        collector._build_alarm_events({k: 0 for k in ALARM_TRANSITION_FIELDS}, datetime.now(timezone.utc))
        self.assertEqual(collector.alarm_baseline()['state'], 'initialized')

    def test_readiness_requires_clock_modbus_quality_and_writable_storage(self):
        collector = DataCollector()
        collector.is_running = True
        collector.modbus_client = Mock(health_state='degraded')
        collector.modbus_client.is_connected.return_value = True
        collector.telemetry_spool = Mock()
        collector.telemetry_spool.stats.return_value = {'storage_state': 'error'}
        with patch.object(collector, 'clock_state', return_value='unknown'):
            blockers = collector.readiness_blockers()
        self.assertIn('modbus:degraded', blockers)
        self.assertIn('clock:unknown', blockers)
        self.assertIn('storage:error', blockers)
        self.assertTrue(any(b.startswith('missing_critical_fields:') for b in blockers))

    def test_modbus_close_clears_responding(self):
        client = HuaweiModbusClient('test', 502, 1)
        client.client = Mock()
        client.health_state = 'responding'
        client.close()
        self.assertEqual(client.health_state, 'disconnected')
        self.assertFalse(client.is_connected())

    def test_delivery_historical_or_future_verification_cannot_claim_healthy(self):
        from iot_driver_copilot.huawei_sun_2000_solar_inverter.driver import cloud_delivery_status
        now = datetime(2026, 12, 18, tzinfo=timezone.utc)
        for timestamp in ('2026-12-01T00:00:00Z', '2027-01-01T00:00:00Z', 'malformed'):
            result = cloud_delivery_status({'last_successful_upload_at': timestamp}, now)
            self.assertEqual(result['status'], 'degraded')
        accepted = cloud_delivery_status({'spool_acknowledged': 1}, now)
        self.assertEqual(accepted['status'], 'degraded')
        self.assertEqual(accepted['accepted_unverified'], 1)
        fresh = cloud_delivery_status({'last_successful_upload_at': now.isoformat()}, now)
        self.assertEqual(fresh['verification_freshness'], 'fresh')

    def test_future_schema_and_invalid_enums_clocks_and_numeric_types_block(self):
        base = {'schema_version': 2, 'network_failures': 0, 'modem_reconnects': [],
                'recovery': {'phase': 'monitoring', 'action': None, 'result': 'not_attempted', 'reasons': []}}
        mutations = [ {'schema_version': 4}, {'schema_version': True}, {'network_failures': True},
                     {'modem_reconnects': [float('nan')]}, {'modem_reconnects': [-1]},
                     {'last_usb_reset': True}, {'last_modem_reconnect': float('nan')},
                     {'last_vbus_cycle': -1}, {'action_clocks': {'last_usb_reset': {'monotonic': True}}},
                     {'action_clocks': {'last_usb_reset': {'monotonic': -1, 'boot_id': 'x'}}} ]
        for key in ('phase', 'action', 'result'):
            mutations.append({'recovery': {**base['recovery'], key: 'future_value'}})
        for mutation in mutations:
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as directory:
                Path(directory+'/state').write_text(json.dumps({**base, **mutation}))
                dog = self.dog(directory)
                self.assertTrue(dog.state['recovery_blocked'])
                self.assertEqual(dog.evaluate()['actions'], [])

    def test_timeout_remains_uncertain_and_blocks_later_actions(self):
        with tempfile.TemporaryDirectory() as directory:
            dog = self.dog(directory)
            dog.runner = Mock(side_effect=subprocess.TimeoutExpired('nmcli', 20))
            dog.perform_action('reconnect_modem')
            self.assertEqual(dog.state['recovery']['result'], 'unknown')
            self.assertEqual(self.dog(directory).evaluate()['actions'], [])
