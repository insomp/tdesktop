"""Offline, read-only import of an encrypted Desktop SQLite deployment."""
import argparse
from contextlib import closing, contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess

import psycopg
from psycopg import sql

from hub import initialize
from operations import check_distinct, private
from snapshot import COLUMNS, reset_sequences
import wire


EXTRA = {
    'invitations': ('digest', 'pair', 'actor', 'expires'),
    'space_invites': ('digest', 'space', 'expires'),
    'attempts': ('username', 'attempts', 'until'),
}
ROOM = ('accounts', 'messages', 'events')


@contextmanager
def source_db(path):
    private(path)
    for suffix in ('-journal', '-wal', '-shm'):
        if os.path.lexists(str(path) + suffix):
            raise ValueError('Close and checkpoint the SQLite database before migration.')
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('BEGIN')
        if (db.execute('PRAGMA quick_check').fetchall() != [('ok',)]
                or db.execute('PRAGMA foreign_key_check').fetchone()):
            raise ValueError('Damaged or inconsistent SQLite database.')
        yield db


def transfer(db, source, table, columns, pair=None):
    # Identifiers come only from the static layout, never SQLite metadata.
    names = columns if pair is None else columns[1:]
    rows = source.execute('SELECT ' + ','.join(names) + ' FROM ' + table)
    query = sql.SQL('COPY {} ({}) FROM STDIN').format(
        sql.Identifier(table), sql.SQL(',').join(map(sql.Identifier, columns)))
    count = 0
    with db.cursor() as cur, cur.copy(query) as stream:
        for row in rows:
            if table == 'messages':
                wire.envelope(row[names.index('body')])
            elif table == 'space_posts':
                from base64 import b64decode
                packet = b64decode(row[names.index('body')], validate=True)
                image = row[names.index('image')]
                if packet[64:68] != b'DCE1' or (image is not None and image[64:68] != b'DCE1'):
                    raise ValueError('Expected encrypted posts and images.')
            stream.write_row(row if pair is None else (pair, *row))
            count += 1
    return count


def import_tables(db, source, rooms):
    tables = {r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'pairs', 'users', 'invitations', 'sessions', 'attempts'} <= tables:
        raise ValueError('Unrecognized account database.')
    if 'identities' not in tables and source.execute('SELECT 1 FROM users LIMIT 1').fetchone():
        raise ValueError('This legacy deployment predates client keys. Keep its original reader.')
    if 'spaces' in tables and not {'space_posts', 'space_members', 'space_invites',
                                    'space_bookmarks'} <= tables:
        raise ValueError('Incomplete space database.')
    counts = {}
    for table, columns in (COLUMNS | EXTRA).items():
        if table not in ROOM and table in tables:
            counts[table] = transfer(db, source, table, columns)
    if counts['users'] != counts.get('identities', 0):
        raise ValueError('Missing client identities.')
    pairs = {row[0] for row in source.execute('SELECT pair FROM pairs')}
    counts.update(dict.fromkeys(ROOM, 0))
    if rooms.exists():
        private(rooms, directory=True)
        for path in sorted(rooms.iterdir()):
            if not re.fullmatch(r'[1-9][0-9]*\.sqlite3', path.name):
                raise ValueError('Unexpected room file. Check the source database.')
            pair = int(path.stem)
            if pair not in pairs:
                raise ValueError('Orphaned SQLite room.')
            pairs.remove(pair)
            with source_db(path) as room:
                if room.execute('SELECT uid FROM accounts ORDER BY uid').fetchall() != [(101,), (202,)]:
                    raise ValueError('Incomplete pair state.')
                for table in ROOM:
                    counts[table] += transfer(db, room, table, COLUMNS[table], pair)
    # SQLite didn't create a file until the first RPC for a pair.
    for pair in pairs:
        db.execute('INSERT INTO accounts VALUES (%s,101,1,0,0),(%s,202,1,0,0)', (pair, pair))
        counts['accounts'] += 2
    for table, expected in counts.items():
        query = sql.SQL('SELECT count(*) FROM {}').format(sql.Identifier(table))
        if db.execute(query).fetchone()[0] != expected:
            raise ValueError('PostgreSQL row count mismatch.')
    reset_sequences(db)
    return counts


def migrate(root, output):
    root, output = Path(root).absolute(), Path(output).absolute()
    private(root, directory=True)
    check_distinct(root, output)
    if output.exists():
        raise FileExistsError('Choose a new destination directory.')
    path = root / 'accounts.sqlite3'
    private(path)
    counts = {}
    # Matches the old hub's shared lock for serve/invite. Never write to its files.
    with path.open('rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with source_db(path) as source:
            def populate(db):
                counts.update(import_tables(db, source, root / 'rooms'))
            initialize(output, populate=populate)
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        print(json.dumps(migrate(args.state, args.out), sort_keys=True))
    except BlockingIOError:
        parser.exit(1, 'Stop the old service before starting migration.\n')
    except (psycopg.Error, sqlite3.Error, OSError, ValueError, TypeError,
            subprocess.SubprocessError) as error:
        parser.exit(1, f'Import failed ({type(error).__name__}). Check source and PostgreSQL.\n')


if __name__ == '__main__':
    main()
