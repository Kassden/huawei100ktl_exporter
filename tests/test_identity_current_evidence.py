import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from data_collector import DataCollector


class CurrentIdentityTests(unittest.TestCase):
    def test_optional_refresh_timeout_cannot_invalidate_authorization_then_buffer(self):
        async def run():
            collector = DataCollector()
            collector.is_running = True
            collector.device_info = {'serial_number': 'EXPECTED', 'model': 'model'}
            collector.identity_serial_observed = 'EXPECTED'
            collector.identity_link_id = collector.current_identity_link()
            collector._collect_telemetry_data = AsyncMock(return_value={'active_power': 42})
            async def expired():
                collector.identity_serial_observed = None
                collector.identity_link_id = None
                raise TimeoutError()
            collector._collect_device_info = expired
            with patch.dict('os.environ', {'EXPECTED_DEVICE_SERIAL': 'EXPECTED'}), patch('data_collector.time.monotonic', return_value=4000):
                await collector._collect_and_buffer_data()
                self.assertEqual(len(collector.data_buffer), 0)
                self.assertEqual(collector.health_dimensions()['identityValidation'], 'unverified')
                self.assertIsNone(collector.last_successful_collection_at)
        asyncio.run(run())

    def test_collection_after_mismatch_never_buffers_unauthorized_telemetry(self):
        async def run():
            collector = DataCollector()
            collector._deadline_read = AsyncMock(return_value=[0])
            collector._parse_device_value = lambda registers, kind: 'REPLACEMENT' if kind == 'string' else 1
            collector._collect_telemetry_data = AsyncMock(return_value={'active_power': 42})
            with patch.dict('os.environ', {'EXPECTED_DEVICE_SERIAL': 'EXPECTED'}):
                with self.assertRaisesRegex(RuntimeError, 'serial'):
                    await collector._collect_device_info()
                for _ in range(2):
                    await collector._collect_and_buffer_data()
                    self.assertEqual(len(collector.data_buffer), 0)
                    self.assertIsNone(collector.last_successful_collection_at)
                    self.assertEqual(collector.health_dimensions()['identityValidation'], 'mismatch')
                self.assertEqual(collector.consecutive_collection_failures, 2)
        asyncio.run(run())

    def test_cached_matching_serial_cannot_authorize_current_read_timeout(self):
        async def run():
            collector = DataCollector()
            collector.device_info = {'model': 'old-model', 'serial_number': 'EXPECTED'}
            collector.modbus_client.read_holding_registers = AsyncMock(side_effect=TimeoutError())
            with patch.dict('os.environ', {'EXPECTED_DEVICE_SERIAL': 'EXPECTED'}):
                with self.assertRaisesRegex(RuntimeError, 'serial'):
                    await collector._collect_device_info()
                dimensions = collector.health_dimensions()
                self.assertEqual(dimensions['identity'], 'unverified')
                self.assertEqual(dimensions['identityValidation'], 'unverified')
                self.assertEqual(dimensions['identityProvenance'], 'cached')
                self.assertIsNone(dimensions['identityObservedAt'])
                self.assertIn('identity:unverified', collector.readiness_blockers())
            self.assertEqual(collector.device_info['serial_number'], 'EXPECTED')
        asyncio.run(run())

    def test_current_mismatch_fails_and_fresh_match_records_provenance(self):
        async def run(current):
            collector = DataCollector()
            collector.device_info = {'model': 'old-model', 'serial_number': 'EXPECTED'}
            collector._deadline_read = AsyncMock(return_value=[0])
            collector._parse_device_value = lambda registers, kind: current if kind == 'string' else 1
            with patch.dict('os.environ', {'EXPECTED_DEVICE_SERIAL': 'EXPECTED'}):
                if current != 'EXPECTED':
                    with self.assertRaisesRegex(RuntimeError, 'serial'):
                        await collector._collect_device_info()
                else:
                    await collector._collect_device_info()
                dimensions = collector.health_dimensions()
                self.assertEqual(dimensions['identityValidation'], 'confirmed' if current == 'EXPECTED' else 'mismatch')
                self.assertEqual(dimensions['identityProvenance'], 'current_connection')
                self.assertIsNotNone(dimensions['identityObservedAt'])
                self.assertNotEqual(collector.device_info['model'], 'old-model')
                collector.modbus_client.close()
                self.assertEqual(collector.health_dimensions()['identityValidation'], 'unverified')
        for current in ('REPLACEMENT', 'EXPECTED'):
            with self.subTest(current=current):
                asyncio.run(run(current))
