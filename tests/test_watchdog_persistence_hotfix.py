"""Actual evaluate/save/reload cycles. Every OS/network command is a fixture."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from dtu_watchdog import DtuWatchdog, WatchdogConfig, RecoveryActionOutcome

class PersistenceHotfixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tick = 10000
        self.commands = []
        original = Path.read_text
        def read(path, *args, **kwargs):
            if str(path) == '/proc/sys/kernel/random/boot_id':
                return 'fixture-boot'
            return original(path, *args, **kwargs)
        patcher = patch.object(Path, 'read_text', read)
        patcher.start();self.addCleanup(patcher.stop)

    def runner(self, command, timeout):
        self.commands.append(command)
        if command[0] == 'ping':
            return subprocess.CompletedProcess(command, 1, stdout='')
        if command[:2] == ['tailscale', 'status']:
            out = json.dumps({'BackendState': 'Running', 'Self': {'Online': True}})
        elif command[:2] == ['tailscale', 'netcheck']:
            out = '{"UDP":true}'
        elif command[0] == 'vcgencmd':
            out = 'throttled=0x0'
        else:
            out = ''
        return subprocess.CompletedProcess(command, 0, stdout=out)

    def config(self, **kw):
        return WatchdogConfig(state_path=self.tmp.name+'/state.json', event_log_path=self.tmp.name+'/events.jsonl', mode='auto', network_failure_threshold=1, **kw)

    def watchdog(self, cfg):
        return DtuWatchdog(cfg, runner=self.runner, now=lambda: self.tick)

    def test_skipped_usb_and_vbus_roundtrip_remain_eligible_on_later_processes(self):
        for action in ('reset_modem_usb', 'cycle_modem_vbus'):
            with self.subTest(action=action):
                cfg=self.config(usb_device='fixture' if action=='reset_modem_usb' else None, vbus_hub='fixture' if action=='cycle_modem_vbus' else None)
                Path(cfg.state_path).unlink(missing_ok=True)
                for _ in range(3):
                    w=self.watchdog(cfg)
                    self.assertFalse(w.state.get('recovery_blocked'))
                    w.can_reconnect_modem=lambda: False
                    setattr(w,'can_'+action,lambda: True)
                    setattr(w,action,lambda: RecoveryActionOutcome('skipped','fixture_guard','guard skipped'))
                    result=w.evaluate()
                    self.assertEqual(result['phase'],'cooldown')
                    self.assertEqual(result['recovery']['result'],'skipped')
                    self.assertEqual(result['last_action']['reason'],'fixture_guard')
                    self.assertFalse(result['recovery_blocked'])
                    self.tick+=60
                self.assertFalse(any(c[0] in ('usbreset','uhubctl','systemd-run') for c in self.commands))

    def test_skipped_action_survives_three_separate_timer_processes(self):
        import sys
        code = r'''
import sys,json,subprocess
from pathlib import Path
from unittest.mock import patch
from dtu_watchdog import DtuWatchdog,WatchdogConfig,RecoveryActionOutcome
original=Path.read_text
def read(p,*args,**kwargs):
    return 'fixture-boot' if str(p)=='/proc/sys/kernel/random/boot_id' else original(p,*args,**kwargs)
def runner(c,t):
    return subprocess.CompletedProcess(c,1 if c[0]=='ping' else 0,stdout='throttled=0x0' if c[0]=='vcgencmd' else '')
with patch.object(Path,'read_text',read):
    w=DtuWatchdog(WatchdogConfig(state_path=sys.argv[1],event_log_path=sys.argv[2],mode='auto',usb_device='fixture',network_failure_threshold=1),runner=runner,now=lambda:float(sys.argv[3]))
    w.can_reconnect_modem=lambda:False
    w.can_reset_modem_usb=lambda:True
    w.reset_modem_usb=lambda:RecoveryActionOutcome('skipped','fixture_guard','skipped without side effect')
    r=w.evaluate()
    print(json.dumps({'phase':r['phase'],'result':r['recovery']['result'],'blocked':r['recovery_blocked'],'resets':len(w.state.get('usb_resets',[]))}))
'''
        cfg=self.config()
        for tick in (10000,10060,10120):
            result=subprocess.run([sys.executable,'-B','-c',code,cfg.state_path,cfg.event_log_path,str(tick)],cwd=Path(__file__).resolve().parents[1],capture_output=True,text=True,timeout=10,check=True)
            observed=json.loads(result.stdout)
            self.assertEqual(observed,{'phase':'cooldown','result':'skipped','blocked':None,'resets':0})

    def test_interrupted_unknown_action_and_original_commands_survive_multiple_ticks(self):
        cfg=self.config();w=self.watchdog(cfg)
        def interrupted():
            w.state['recovery']['commands']=[{'command':['fixture-only'], 'returncode':125}]
            w.save_state()
            raise KeyboardInterrupt('fixture crash; no side effect')
        w.reset_modem_usb=interrupted
        with self.assertRaises(KeyboardInterrupt):w.perform_action('reset_modem_usb')
        for _ in range(4):
            self.tick+=60;w=self.watchdog(cfg)
            self.assertEqual(w.state['recovery']['result'],'interrupted_unknown')
            result=w.evaluate()
            self.assertEqual(result['recovery']['result'],'interrupted_unknown')
            self.assertEqual(result['recovery']['action'],'reset_modem_usb')
            self.assertEqual(result['recovery']['started_at'],10000)
            self.assertIsNone(result['recovery'].get('completed_at'))
            self.assertEqual(result['recovery']['commands'][0]['returncode'],125)
            self.assertEqual(result['last_action']['result'],'interrupted_unknown')
            self.assertEqual(result['actions'],[])
            self.assertEqual(result['recovery_blocked'],'interrupted_action_requires_manual_review')

    def test_old_writer_backoff_is_accepted_but_unknown_phase_still_preserves_bytes(self):
        cfg=self.config();w=self.watchdog(cfg)
        w.state['recovery']={'phase':'backoff','action':'reset_modem_usb','result':'skipped','reasons':[]}
        w.save_state();self.assertFalse(self.watchdog(cfg).state.get('recovery_blocked'))
        state=json.loads(Path(cfg.state_path).read_text());state['recovery']['phase']='unsupported_future_phase'
        raw=json.dumps(state);Path(cfg.state_path).write_text(raw)
        blocked=self.watchdog(cfg)
        self.assertEqual(blocked.state['recovery_blocked'],'persisted_recovery_invalid')
        blocked.evaluate()
        import base64
        self.assertEqual(base64.b64decode(blocked.state['rejected_state_bytes_base64']).decode(),raw)
        self.assertEqual(blocked.state['recovery']['result'],'unknown')
