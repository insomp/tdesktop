from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import scrypt, sha256
import os
from pathlib import Path
import re
import secrets
import stat
from time import time

import psycopg

from database import transaction


INVITE_TTL = 24 * 60 * 60
SESSION_TTL = 30 * 24 * 60 * 60
LOGIN_WINDOW = 60
LOGIN_LIMIT = 5


class AccountError(ValueError):
    def __init__(self):
        super().__init__('Account request rejected')


@dataclass(frozen=True)
class Principal:
    pair: int
    actor: int
    username: str
    other: str | None


def _name(value):
    if not isinstance(value, str) or not re.fullmatch('[a-z][a-z0-9_]{3,23}', value):
        raise AccountError()
    return value


def _password(value):
    if not isinstance(value, str) or not 15 <= len(value) <= 128:
        raise AccountError()
    try:
        return value.encode('utf-8')
    except UnicodeError:
        raise AccountError() from None


def _derive(password, salt):
    try:
        return scrypt(password, salt=salt, n=1 << 17, r=8, p=1, maxmem=256 << 20, dklen=32)
    except (ValueError, MemoryError):
        raise AccountError() from None


def _digest(value):
    if not isinstance(value, str) or not re.fullmatch('[A-Za-z0-9_-]{43}', value):
        raise AccountError()
    return sha256(value.encode('ascii')).digest()


class Accounts:
    def __init__(self, root: Path):
        self.root = Path(root).absolute()
        try:
            info = self.root.lstat()
        except OSError:
            raise AccountError() from None
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077):
            raise AccountError()

    @contextmanager
    def _db(self, write=False):
        try:
            with transaction(self.root, write=write) as db:
                yield db
        except psycopg.Error:
            # A storage failure must not be reported as an invalid session.
            raise OSError('Account storage unavailable') from None

    def new_pair(self) -> tuple[str, str]:
        invites = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with self._db(write=True) as db:
            now = int(time())
            db.execute('DELETE FROM invitations WHERE expires<=%s', (now,))
            pair = db.execute('INSERT INTO pairs DEFAULT VALUES RETURNING pair').fetchone()[0]
            db.execute("""
                INSERT INTO accounts(pair,uid,pts,seen,unread)
                VALUES (%s,101,1,0,0), (%s,202,1,0,0)
            """, (pair, pair))
            for actor, invite in zip((101, 202), invites):
                db.execute('INSERT INTO invitations VALUES (%s,%s,%s,%s)',
                           (_digest(invite), pair, actor, now + INVITE_TTL))
        return invites

    @staticmethod
    def _issue(db, username, now):
        token = secrets.token_urlsafe(32)
        db.execute('DELETE FROM sessions WHERE expires<=%s', (now,))
        db.execute('INSERT INTO sessions VALUES (%s,%s,%s)',
                   (_digest(token), username, now + SESSION_TTL))
        return token

    def identity(self, username):
        with self._db() as db:
            row = db.execute('SELECT public FROM identities WHERE username=%s', (username,)).fetchone()
        if not row:
            raise AccountError()
        return row[0]

    def register(self, invite, username, password, public=None) -> str:
        if public is not None and (not isinstance(public, str)
                                   or not re.fullmatch('[0-9a-f]{64}', public)):
            raise AccountError()
        digest, name, raw = _digest(invite), _name(username), _password(password)
        with self._db() as db:
            valid = db.execute('SELECT 1 FROM invitations WHERE digest=%s AND expires>%s',
                               (digest, int(time()))).fetchone()
        if not valid:
            raise AccountError()
        salt = secrets.token_bytes(16)
        verifier = _derive(raw, salt)
        with self._db(write=True) as db:
            now = int(time())
            slot = db.execute("""
                DELETE FROM invitations WHERE digest=%s AND expires>%s RETURNING pair,actor
            """, (digest, now)).fetchone()
            if not slot:
                raise AccountError()
            # A name or public-key conflict rolls back the invitation redemption.
            inserted = db.execute("""
                INSERT INTO users VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING
            """, (name, *slot, salt, verifier))
            if inserted.rowcount != 1:
                raise AccountError()
            if public is not None:
                key = db.execute('INSERT INTO identities VALUES (%s,%s) ON CONFLICT DO NOTHING',
                                 (name, public))
                if key.rowcount != 1:
                    raise AccountError()
            return self._issue(db, name, now)

    def login(self, username, password) -> str:
        name, raw = _name(username), _password(password)
        with self._db(write=True) as db:
            now = int(time())
            db.execute('DELETE FROM attempts WHERE until<=%s', (now,))
            attempt = db.execute("""
                INSERT INTO attempts AS a VALUES (%s,1,%s) ON CONFLICT(username)
                DO UPDATE SET attempts=a.attempts+1 WHERE a.attempts<%s
            """, (name, now + LOGIN_WINDOW, LOGIN_LIMIT))
            if attempt.rowcount != 1:
                raise AccountError()
            record = db.execute('SELECT salt,verifier FROM users WHERE username=%s',
                                (name,)).fetchone()
        salt, expected = record or (secrets.token_bytes(16), secrets.token_bytes(32))
        if not secrets.compare_digest(_derive(raw, salt), expected) or not record:
            raise AccountError()
        with self._db(write=True) as db:
            db.execute('DELETE FROM attempts WHERE username=%s', (name,))
            return self._issue(db, name, int(time()))

    def resolve(self, token) -> Principal:
        digest = _digest(token)
        with self._db() as db:
            row = db.execute("""
                SELECT u.pair,u.actor,u.username,p.username
                FROM sessions s JOIN users u ON u.username=s.username
                LEFT JOIN users p ON p.pair=u.pair AND p.actor!=u.actor
                WHERE s.digest=%s AND s.expires>%s
            """, (digest, int(time()))).fetchone()
        if not row:
            raise AccountError()
        return Principal(*row)

    def revoke(self, token):
        digest = _digest(token)
        with self._db(write=True) as db:
            deleted = db.execute('DELETE FROM sessions WHERE digest=%s AND expires>%s',
                                 (digest, int(time())))
            if deleted.rowcount != 1:
                raise AccountError()

    def revoke_all(self, token):
        digest = _digest(token)
        with self._db(write=True) as db:
            deleted = db.execute("""
                DELETE FROM sessions WHERE username IN (
                    SELECT username FROM sessions WHERE digest=%s AND expires>%s)
            """, (digest, int(time())))
            if not deleted.rowcount:
                raise AccountError()
