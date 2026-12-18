import fcntl
import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from dtu_watchdog import DtuWatchdog, WatchdogConfig, RecoveryActionOutcome


class WatchdogReviewRound2(unittest.TestCase):
    def make(self, directory, wall):
        dog = DtuWatchdog(WatchdogConfig(state_path=directory+'/state', event_log_path=directory+'/events',
                           mode='observe', networkmanager_connection='modem'),
                          runner=lambda c, t: subprocess.CompletedProcess(c, 1, stdout=''), now=lambda: wall[0])
        return dog

    def test_constructor_load_and_signature_share_exclusive_evaluation_lock(self):
        original_load = DtuWatchdog.load_state
        original_signature = DtuWatchdog.state_signature
        observed = []
        def locked_read(dog, method, label):
            with Path(dog.config.state_path+'.lock').open('a') as competing:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)
            observed.append(label)
            return method(dog)
        with tempfile.TemporaryDirectory() as directory, patch.object(DtuWatchdog, 'load_state', lambda dog: locked_read(dog, original_load, 'load')), patch.object(DtuWatchdog, 'state_signature', lambda dog: locked_read(dog, original_signature, 'signature')):
            self.make(directory, [10000])
        self.assertEqual(observed, ['load', 'signature'])

    def test_gradual_wall_advance_does_not_expire_hourly_or_daily_budgets(self):
        with tempfile.TemporaryDirectory() as directory:
            wall, mono = [10000], [100]
            dog = self.make(directory, wall)
            dog.monotonic = lambda: mono[0]
            dog.boot_id = dog._clock_domain = 'test-boot'
            dog.state.update(modem_reconnects=[10000]*dog.config.max_reconnects_per_hour,
                             usb_resets=[10000]*dog.config.max_usb_resets_per_day,
                             vbus_cycles=[10000]*dog.config.max_vbus_cycles_per_day)
            dog.evaluate()
            for _ in range(100):
                wall[0] += 50
                mono[0] += 10
                dog.evaluate()
            self.assertEqual(dog.budget_time(), 11000)
            self.assertFalse(dog.can_reconnect_modem())
            for key, limit in [('usb_resets', dog.config.max_usb_resets_per_day), ('vbus_cycles', dog.config.max_vbus_cycles_per_day)]:
                self.assertEqual(len([ts for ts in dog.state[key] if ts >= dog.budget_time()-86400]), limit)
            self.assertEqual(dog.state['recovery_blocked'], 'wall_clock_discontinuity_requires_review')

    def test_current_monitoring_does_not_reuse_previous_action_as_current(self):
        with tempfile.TemporaryDirectory() as directory:
            wall = [10000]
            dog = self.make(directory, wall)
            dog.reconnect_modem = Mock(return_value=RecoveryActionOutcome('command_succeeded', 'fixture', 'display'))
            dog.perform_action('reconnect_modem')
            def healthy(command, timeout):
                output = ''
                if command[:2] == ['tailscale', 'status']:
                    output = json.dumps({'BackendState': 'Running', 'Self': {'Online': True}})
                elif command[:2] == ['tailscale', 'netcheck']:
                    output = json.dumps({'UDP': True})
                elif command[0] == 'curl' and '-fsS' in command:
                    output = json.dumps({'status': 'healthy', 'timestamp': datetime.fromtimestamp(wall[0], timezone.utc).isoformat()})
                elif command[0] == 'vcgencmd':
                    output = 'throttled=0x0'
                return subprocess.CompletedProcess(command, 0, stdout=output)
            dog.runner = healthy
            dog.config.mode = 'auto'
            wall[0] += 200
            result = dog.evaluate()
            self.assertEqual(result['phase'], 'monitoring')
            self.assertIsNone(result['recovery']['action'])
            self.assertEqual(result['recovery']['result'], 'not_attempted')
            self.assertEqual(result['last_action']['action'], 'reconnect_modem')
            self.assertTrue(result['last_action']['historical'])
            self.assertEqual(result['last_action']['completed_at'], 10000)
