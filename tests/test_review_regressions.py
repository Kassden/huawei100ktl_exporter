import asyncio
import json
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from dtu_watchdog import DtuWatchdog, WatchdogConfig
from modbus_client import HuaweiModbusClient
from pymodbus.client import AsyncModbusTcpClient


class ReviewRegressions(unittest.TestCase):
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
