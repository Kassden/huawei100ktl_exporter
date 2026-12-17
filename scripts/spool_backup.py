#!/usr/bin/env python3
"""Take and read back an exclusive new SQLite backup; never replace live data."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
from urllib.parse import quote


def manifest(conn):
    integrity = conn.execute('PRAGMA integrity_check').fetchone()[0]
    if integrity != 'ok':
        raise RuntimeError('SQLite integrity check failed')
    return {'integrity': integrity,
            'schema_version': conn.execute('PRAGMA user_version').fetchone()[0],
            'rows': dict(conn.execute('SELECT status,count(*) FROM telemetry_spool GROUP BY status').fetchall()),
            'identities': conn.execute('SELECT count(*) FROM point_identity').fetchone()[0],
            'state_entries': conn.execute('SELECT count(*) FROM collector_state').fetchone()[0]}


def backup(source, destination):
    source, destination = Path(source).resolve(), Path(destination).resolve()
    if source == destination:
        raise ValueError('Backup destination must differ from live database')
    # URI read-only forbids accidentally creating an empty source database.
    with sqlite3.connect('file:'+quote(str(source))+'?mode=ro', uri=True, timeout=5) as original:
        fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        try:
            with sqlite3.connect(destination) as target:
                original.backup(target, pages=128, sleep=.01)
                result = manifest(target)
        except BaseException:
            destination.unlink(missing_ok=True)  # Only our exclusive new file.
            raise
    # Read through a separate connection to prove the produced artifact is usable.
    with sqlite3.connect('file:'+quote(str(destination))+'?mode=ro', uri=True) as readback:
        if manifest(readback) != result:
            raise RuntimeError('Backup readback mismatch')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', help='Existing telemetry-spool SQLite database')
    parser.add_argument('destination', help='New backup path; must not exist')
    args = parser.parse_args()
    try:
        print(json.dumps(backup(args.source, args.destination), sort_keys=True))
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        parser.exit(1, str(error)+'\n')


if __name__ == '__main__':
    main()
