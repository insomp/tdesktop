"""Operator tools for the private Desktop service. Use a dedicated Linux account."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import ssl
import stat
import subprocess
import time

import psycopg
from psycopg import sql

from accounts import Accounts, INVITE_TTL
from database import VERSION, transaction
from hub import FEATURES, PORT, initialize, state_lock
from snapshot import COLUMNS, TABLES, reset_sequences


SNAPSHOT_FORMAT = 2


def private(path, *, directory=False):
    info = path.lstat()
    kind = stat.S_ISDIR(info.st_mode) if directory else (
        stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    if not kind or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError('Expected a private, owned directory or regular file.')


def check_distinct(source, destination):
    source, destination = source.resolve(), destination.resolve()
    if (source == destination or source in destination.parents
            or destination in source.parents):
        raise ValueError('Use separate, non-overlapping source and destination directories.')


def health(root, port, wait):
    context = ssl.create_default_context(cafile=str(root / 'server.pem'))
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    deadline = time.monotonic() + wait
    while True:
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=3) as sock:
                with context.wrap_socket(sock, server_hostname='localhost') as secured:
                    expires = ssl.cert_time_to_seconds(secured.getpeercert()['notAfter'])
                    secured.sendall(b'{"op":"health"}\n')
                    with secured.makefile('rb') as stream:
                        reply = json.loads(stream.readline(512))
                    if reply != {'ready': True, **FEATURES}:
                        raise RuntimeError('Service version or database readiness mismatch.')
                    print(json.dumps({**reply, 'certificate_days_left':
                                      int((expires - time.time()) // 86400)}))
                    return
        except ConnectionRefusedError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.3)


def _copy_query(table, *, export):
    direction = sql.SQL('TO STDOUT' if export else 'FROM STDIN')
    columns = sql.SQL(', ').join(map(sql.Identifier, COLUMNS[table]))
    return sql.SQL("COPY {} ({}) {} WITH (FORMAT text, ENCODING 'UTF8')").format(
        sql.Identifier(table), columns, direction)


def backup(root, output):
    private(root, directory=True)
    check_distinct(root, output)
    with state_lock(root, snapshot=True):
        output.mkdir(mode=0o700)
        files = {}
        # Export every table inside the same repeatable-read snapshot. A
        # complete history can exceed the normal per-request query deadline.
        with transaction(root) as db, db.cursor() as cursor:
            db.execute("SET LOCAL statement_timeout = '30min'")
            db.execute("SET LOCAL bytea_output = 'hex'")
            for table in TABLES:
                name = table + '.copy'
                checksum = hashlib.sha256()
                with (output / name).open('xb') as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    with cursor.copy(_copy_query(table, export=True)) as copy:
                        for block in copy:
                            stream.write(block)
                            checksum.update(block)
                files[name] = checksum.hexdigest()
        manifest = dict(format=SNAPSHOT_FORMAT, schema=VERSION,
                        created=datetime.now(timezone.utc).isoformat(), files=files)
        with (output / 'manifest.json').open('x', encoding='utf-8') as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(manifest, stream, sort_keys=True, indent=2)
            stream.write('\n')
    print(f'Saved {len(files)} PostgreSQL tables. Protect the complete snapshot directory.')


def restore(snapshot, output):
    private(snapshot, directory=True)
    check_distinct(snapshot, output)
    manifest = snapshot / 'manifest.json'
    private(manifest)
    if manifest.stat().st_size > 16384:
        raise ValueError('Snapshot manifest too large.')
    data = json.loads(manifest.read_text(encoding='utf-8'))
    expected = {table + '.copy' for table in TABLES}
    if (not isinstance(data, dict) or data.get('format') != SNAPSHOT_FORMAT
            or data.get('schema') != VERSION or not isinstance(data.get('files'), dict)
            or set(data['files']) != expected
            or {path.name for path in snapshot.iterdir()} != expected | {'manifest.json'}):
        raise ValueError('Snapshot is incomplete or has an unknown format.')
    for name in expected:
        private(snapshot / name)

    def populate(db):
        # Only import data for known columns. A damaged file rolls back
        # both the data and the new schema before its binding is published.
        with db.cursor() as cursor:
            for table in TABLES:
                name = table + '.copy'
                checksum = hashlib.sha256()
                with (snapshot / name).open('rb') as stream:
                    with cursor.copy(_copy_query(table, export=False)) as copy:
                        for block in iter(lambda: stream.read(1024 * 1024), b''):
                            checksum.update(block)
                            copy.write(block)
                        if checksum.hexdigest() != data['files'][name]:
                            raise ValueError('Snapshot checksum mismatch.')
        reset_sequences(db)

    output.mkdir(mode=0o700)
    initialize(output, populate=populate)
    print('Restored with a new server certificate. Redistribute server.pem and reissue invitations.')


def replace_invitation(root, username):
    code = secrets.token_urlsafe(32)
    with state_lock(root), Accounts(root)._db(write=True) as db:
        # Serialize replacements on the registered user. If registration is
        # redeeming the previous code, wait for its DELETE before checking
        # whether the peer slot is still free.
        row = db.execute("""
            SELECT pair,actor FROM users WHERE username=%s FOR NO KEY UPDATE
        """, (username,)).fetchone()
        if not row:
            raise ValueError('Specify one registered username in an incomplete pair.')
        pair, actor = row
        other = 202 if actor == 101 else 101
        db.execute('DELETE FROM invitations WHERE pair=%s AND actor=%s', (pair, other))
        if db.execute('SELECT 1 FROM users WHERE pair=%s AND actor=%s', (pair, other)).fetchone():
            raise ValueError('Specify one registered username in an incomplete pair.')
        db.execute('INSERT INTO invitations VALUES (%s,%s,%s,%s)',
                   (hashlib.sha256(code.encode('ascii')).digest(), pair, other,
                    int(time.time()) + INVITE_TTL))
    print(code)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest='action', required=True)
    status = commands.add_parser('health')
    status.add_argument('--state', type=Path, required=True)
    status.add_argument('--port', type=int, default=PORT)
    status.add_argument('--wait', type=int, choices=range(61), default=0, metavar='SECONDS')
    save = commands.add_parser('backup')
    save.add_argument('--state', type=Path, required=True)
    save.add_argument('--out', type=Path, required=True)
    recover = commands.add_parser('restore')
    recover.add_argument('--snapshot', type=Path, required=True)
    recover.add_argument('--out', type=Path, required=True)
    reissue = commands.add_parser('replace-invitation')
    reissue.add_argument('--state', type=Path, required=True)
    reissue.add_argument('--username', required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        root = (args.snapshot if args.action == 'restore' else args.state).absolute()
        private(root, directory=True)
        if args.action == 'health':
            if not 1 <= args.port <= 65535:
                parser.error('Port must be between 1 and 65535.')
            health(root, args.port, args.wait)
        elif args.action == 'backup':
            backup(root, args.out.absolute())
        elif args.action == 'restore':
            restore(root, args.out.absolute())
        else:
            replace_invitation(root, args.username)
    except psycopg.Error:
        # Database diagnostics can include connection details and row contents.
        parser.exit(1, 'Operation failed. Check PostgreSQL access and snapshot integrity.\n')
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f'Operation failed. {error}\n')


if __name__ == '__main__':
    main()
