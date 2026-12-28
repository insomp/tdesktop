"""Operator tools for the private Desktop service. Use a dedicated Linux account."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import ssl
import stat
import subprocess
import time

from accounts import Accounts, INVITE_TTL
from hub import FEATURES, PORT, initialize, state_lock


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


def digest(path):
    private(path)
    result = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            result.update(block)
    return result.hexdigest()


def copy_database(source, target, *, accounts=False):
    private(source)
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as original:
        with closing(sqlite3.connect(target)) as copied:
            original.backup(copied)
            if accounts:
                with copied:
                    copied.execute('PRAGMA secure_delete=ON')
                    copied.execute('DELETE FROM sessions')
                    copied.execute('DELETE FROM invitations')
                    copied.execute('DELETE FROM attempts')
                    if copied.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                      "AND name='space_invites'").fetchone():
                        copied.execute('DELETE FROM space_invites')
            if (copied.execute('PRAGMA quick_check').fetchall() != [('ok',)]
                    or copied.execute('PRAGMA foreign_key_check').fetchone()):
                raise ValueError('Incomplete or damaged database.')


def inventory(root):
    rooms = root / 'rooms'
    private(rooms, directory=True)
    result = ['accounts.sqlite3']
    for path in sorted(rooms.iterdir()):
        if not re.fullmatch(r'[1-9][0-9]*\.sqlite3', path.name):
            raise ValueError('Unexpected room file. Check for an unclean service shutdown.')
        private(path)
        result.append('rooms/' + path.name)
    return result


def backup(root, output):
    check_distinct(root, output)
    with state_lock(root, snapshot=True):
        names = inventory(root)
        output.mkdir(mode=0o700)
        (output / 'rooms').mkdir(mode=0o700)
        files = {}
        for name in names:
            path = output / name
            copy_database(root / name, path, accounts=name == 'accounts.sqlite3')
            files[name] = digest(path)
        manifest = dict(format=1, created=datetime.now(timezone.utc).isoformat(), files=files)
        with (output / 'manifest.json').open('x', encoding='utf-8') as stream:
            json.dump(manifest, stream, sort_keys=True, indent=2)
            stream.write('\n')
    print(f'Saved {len(files)} databases. Protect the complete snapshot directory.')


def restore(snapshot, output):
    check_distinct(snapshot, output)
    manifest = snapshot / 'manifest.json'
    private(manifest)
    data = json.loads(manifest.read_text(encoding='utf-8'))
    names = inventory(snapshot)
    if (not isinstance(data, dict) or data.get('format') != 1
            or not isinstance(data.get('files'), dict) or sorted(data['files']) != names):
        raise ValueError('Snapshot is incomplete or has an unknown format.')
    for name in names:
        if digest(snapshot / name) != data['files'][name]:
            raise ValueError('Snapshot checksum mismatch.')
    output.mkdir(mode=0o700)
    stage = output / '.restoring'
    initialize(stage)
    (stage / 'rooms').mkdir(mode=0o700)
    for name in names:
        copy_database(snapshot / name, stage / name, accounts=name == 'accounts.sqlite3')
    for name in ('rooms', 'server.key', 'server.pem', 'accounts.sqlite3'):
        (stage / name).rename(output / name)
    stage.rmdir()
    print('Restored with a new server certificate. Redistribute server.pem and reissue invitations.')


def replace_invitation(root, username):
    code = secrets.token_urlsafe(32)
    with state_lock(root), Accounts(root / 'accounts.sqlite3')._db(write=True) as db:
        row = db.execute("""
            SELECT pair,actor FROM users AS u WHERE u.username=? AND NOT EXISTS (
                SELECT 1 FROM users AS peer WHERE peer.pair=u.pair AND peer.actor!=u.actor)
        """, (username,)).fetchone()
        if not row:
            raise ValueError('Specify one registered username in an incomplete pair.')
        pair, actor = row
        other = 202 if actor == 101 else 101
        db.execute('DELETE FROM invitations WHERE pair=? AND actor=?', (pair, other))
        db.execute('INSERT INTO invitations VALUES (?,?,?,?)',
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
    except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
        parser.exit(1, f'Operation failed. {error}\n')


if __name__ == '__main__':
    main()
