"""PostgreSQL storage. libpq configuration stays on the service host."""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import secrets
import stat

import psycopg
from psycopg import sql


MARKER = 'database'
SCHEMA = re.compile(r'chat_[0-9a-f]{32}')
VERSION = 1


def schema_name(root):
    path = Path(root) / MARKER
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_size > 64):
            raise ValueError('Expected a private service database marker.')
        name = path.read_text('ascii').strip()
    except FileNotFoundError:
        raise ValueError('Missing PostgreSQL binding. Restore it or import the SQLite state.') from None
    if not SCHEMA.fullmatch(name):
        raise ValueError('Invalid service database marker.')
    return name


def connect():
    # No DSN on the command line or in the service directory.
    if not os.environ.get('PGDATABASE'):
        raise ValueError('Set PGDATABASE for the dedicated PostgreSQL database.')
    return psycopg.connect(connect_timeout=5, application_name='desktop_chat',
                           options='-c search_path=pg_catalog')


def _use(db, name):
    db.execute(sql.SQL('SET LOCAL search_path TO {}, pg_temp').format(sql.Identifier(name)))


@contextmanager
def transaction(root, *, write=False):
    name = schema_name(root)
    with connect() as db:
        if not write:
            db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        db.execute("SET LOCAL lock_timeout = '3s'")
        db.execute("SET LOCAL statement_timeout = '10s'")
        _use(db, name)
        if db.execute('SELECT version FROM backend_version').fetchall() != [(VERSION,)]:
            raise ValueError('Unsupported PostgreSQL schema version.')
        yield db


def create_schema(root, populate=None):
    name = 'chat_' + secrets.token_hex(16)
    marker = root / MARKER
    if marker.exists():
        raise FileExistsError('State already initialized.')
    with connect() as db:
        db.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(name)))
        _use(db, name)
        for script in ('account_schema.sql', 'room_schema.sql'):
            db.execute(Path(__file__).with_name(script).read_text('utf-8'))
        db.execute('INSERT INTO backend_version VALUES (%s)', (VERSION,))
        if populate:
            populate(db)
    # Never expose a partially populated schema to the server.
    try:
        with marker.open('x', encoding='ascii') as out:
            os.fchmod(out.fileno(), 0o600)
            out.write(name + '\n')
    except OSError:
        drop_schema(name)
        raise


def drop_schema(name):
    """Only for disposable test schemas or failed, unpublished setup."""
    if not SCHEMA.fullmatch(name):
        raise ValueError('Invalid schema name.')
    with connect() as db:
        db.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(name)))
