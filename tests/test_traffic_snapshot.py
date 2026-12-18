import importlib.util
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('traffic_snapshot', Path(__file__).resolve().parents[1] / 'scripts/traffic_snapshot.py')
traffic = importlib.util.module_from_spec(spec)
spec.loader.exec_module(traffic)


class TrafficTests(unittest.TestCase):
    def test_snapshot_is_read_only_and_delta_rejects_reset(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stats = root / 'eth1' / 'statistics'
            stats.mkdir(parents=True)
            (stats / 'rx_bytes').write_text('100')
            (stats / 'tx_bytes').write_text('20')
            before = traffic.snapshot('eth1', root)
            after = {**before, 'rxBytes': 150, 'txBytes': 30, 'observedAt': before['observedAt'] + 60}
            self.assertEqual(traffic.delta(before, after), {'rxBytes': 50, 'txBytes': 10, 'elapsedSeconds': 60})
            self.assertEqual((stats / 'rx_bytes').read_text(), '100')
            with self.assertRaises(ValueError):
                traffic.delta(after, before)
            with self.assertRaises(ValueError):
                traffic.snapshot('../secret', root)
