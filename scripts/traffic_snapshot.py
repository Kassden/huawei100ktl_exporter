#!/usr/bin/env python3
"""Read-only Linux interface byte snapshots/deltas; never resets counters."""
import argparse
import json
import re
import time
from pathlib import Path


def snapshot(interface, root=Path('/sys/class/net')):
    if not re.fullmatch(r'[A-Za-z0-9_.:-]+', interface):
        raise ValueError('invalid interface name')
    statistics = root / interface / 'statistics'
    boot = Path('/proc/sys/kernel/random/boot_id')
    return {'interface': interface, 'observedAt': time.time(),
            'bootId': boot.read_text().strip() if boot.exists() else None,
            'rxBytes': int((statistics / 'rx_bytes').read_text()),
            'txBytes': int((statistics / 'tx_bytes').read_text())}


def delta(before, after):
    if before['interface'] != after['interface'] or before['bootId'] != after['bootId']:
        raise ValueError('interface/boot changed; start a new interval')
    result = {k: after[k] - before[k] for k in ('rxBytes', 'txBytes')}
    if min(result.values()) < 0:
        raise ValueError('counter reset; start a new interval')
    return {**result, 'elapsedSeconds': after['observedAt'] - before['observedAt']}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('interface')
    parser.add_argument('--before', type=Path)
    args = parser.parse_args()
    result = snapshot(args.interface)
    if args.before:
        result['delta'] = delta(json.loads(args.before.read_text()), result)
    print(json.dumps(result, sort_keys=True))
