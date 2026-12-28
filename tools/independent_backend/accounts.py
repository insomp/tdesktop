from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import scrypt, sha256
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
from time import time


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


def _private(info):
    return info.st_uid == os.geteuid() and not info.st_mode & 0o077


class Accounts:
    def __init__(self, path: Path):
        self._path = Path(path).absolute()
        try:
            parent = self._path.parent.lstat()
            if not stat.S_ISDIR(parent.st_mode) or not _private(parent):
                raise AccountError()
            fd = os.open(self._path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            try:
                file = os.fstat(fd)
                if not stat.S_ISREG(file.st_mode) or file.st_nlink != 1 or not _private(file):
                    raise AccountError()
            finally:
                os.close(fd)
        except OSError:
            raise AccountError() from None
        with self._db() as db:
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS pairs (pair INTEGER PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS invitations (
                    digest BLOB PRIMARY KEY, pair INTEGER NOT NULL REFERENCES pairs(pair),
                    actor INTEGER NOT NULL CHECK(actor IN (101,202)), expires INTEGER NOT NULL,
                    UNIQUE(pair,actor));
                CREATE TABLE IF NOT EXISTS users (
                    username TEXT PRIMARY KEY, pair INTEGER NOT NULL REFERENCES pairs(pair),
                    actor INTEGER NOT NULL CHECK(actor IN (101,202)),
                    salt BLOB NOT NULL, verifier BLOB NOT NULL, UNIQUE(pair,actor));
                CREATE TABLE IF NOT EXISTS identities (
                    username TEXT PRIMARY KEY REFERENCES users(username), public TEXT UNIQUE NOT NULL);
                CREATE TABLE IF NOT EXISTS sessions (
                    digest BLOB PRIMARY KEY, username TEXT NOT NULL REFERENCES users(username),
                    expires INTEGER NOT NULL);
                CREATE INDEX IF NOT EXISTS sessions_user ON sessions(username);
                CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions(expires);
                CREATE TABLE IF NOT EXISTS attempts (
                    username TEXT PRIMARY KEY, attempts INTEGER NOT NULL, until INTEGER NOT NULL);
                CREATE INDEX IF NOT EXISTS attempts_expiry ON attempts(until);
            """)

    @contextmanager
    def _db(self, write=False):
        try:
            with closing(sqlite3.connect(self._path)) as db, db:
                db.execute('PRAGMA foreign_keys=ON')
                if write:
                    db.execute('BEGIN IMMEDIATE')
                yield db
        except sqlite3.Error:
            raise AccountError() from None

    def new_pair(self) -> tuple[str, str]:
        invites = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with self._db(write=True) as db:
            now = int(time())
            db.execute('DELETE FROM invitations WHERE expires<=?', (now,))
            pair = db.execute('INSERT INTO pairs DEFAULT VALUES').lastrowid
            db.executemany('INSERT INTO invitations VALUES (?,?,?,?)', (
                (_digest(invite), pair, actor, now + INVITE_TTL)
                for actor, invite in zip((101, 202), invites)))
        return invites

    @staticmethod
    def _issue(db, username, now):
        token = secrets.token_urlsafe(32)
        db.execute('DELETE FROM sessions WHERE expires<=?', (now,))
        db.execute('INSERT INTO sessions VALUES (?,?,?)',
                   (_digest(token), username, now + SESSION_TTL))
        return token

    def identity(self, username):
        with self._db() as db:
            row = db.execute('SELECT public FROM identities WHERE username=?', (username,)).fetchone()
        if not row:
            raise AccountError()
        return row[0]

    def register(self, invite, username, password, public=None) -> str:
        if public is not None and (not isinstance(public, str)
                                   or not re.fullmatch('[0-9a-f]{64}', public)):
            raise AccountError()
        digest, name, raw = _digest(invite), _name(username), _password(password)
        with self._db() as db:
            slot = db.execute('SELECT pair,actor FROM invitations WHERE digest=? AND expires>?',
                              (digest, int(time()))).fetchone()
        if not slot:
            raise AccountError()
        salt = secrets.token_bytes(16)
        verifier = _derive(raw, salt)
        with self._db(write=True) as db:
            now = int(time())
            consumed = db.execute('DELETE FROM invitations WHERE digest=? AND expires>?',
                                  (digest, now))
            if consumed.rowcount != 1:
                raise AccountError()
            db.execute('INSERT INTO users VALUES (?,?,?,?,?)', (name, *slot, salt, verifier))
            if public is not None:
                db.execute('INSERT INTO identities VALUES (?,?)', (name, public))
            return self._issue(db, name, now)

    def login(self, username, password) -> str:
        name, raw = _name(username), _password(password)
        with self._db(write=True) as db:
            now = int(time())
            db.execute('DELETE FROM attempts WHERE until<=?', (now,))
            attempt = db.execute("""
                INSERT INTO attempts VALUES (?,1,?) ON CONFLICT(username)
                DO UPDATE SET attempts=attempts+1 WHERE attempts<?
            """, (name, now + LOGIN_WINDOW, LOGIN_LIMIT))
            if attempt.rowcount != 1:
                raise AccountError()
            record = db.execute('SELECT salt,verifier FROM users WHERE username=?',
                                (name,)).fetchone()
        salt, expected = record or (secrets.token_bytes(16), secrets.token_bytes(32))
        if not secrets.compare_digest(_derive(raw, salt), expected) or not record:
            raise AccountError()
        with self._db(write=True) as db:
            db.execute('DELETE FROM attempts WHERE username=?', (name,))
            return self._issue(db, name, int(time()))

    def resolve(self, token) -> Principal:
        digest = _digest(token)
        with self._db() as db:
            row = db.execute("""
                SELECT u.pair,u.actor,u.username,p.username
                FROM sessions s JOIN users u ON u.username=s.username
                LEFT JOIN users p ON p.pair=u.pair AND p.actor!=u.actor
                WHERE s.digest=? AND s.expires>?
            """, (digest, int(time()))).fetchone()
        if not row:
            raise AccountError()
        return Principal(*row)

    def revoke(self, token):
        digest = _digest(token)
        with self._db(write=True) as db:
            deleted = db.execute('DELETE FROM sessions WHERE digest=? AND expires>?',
                                 (digest, int(time())))
            if deleted.rowcount != 1:
                raise AccountError()

    def revoke_all(self, token):
        digest = _digest(token)
        with self._db(write=True) as db:
            deleted = db.execute("""
                DELETE FROM sessions WHERE username IN (
                    SELECT username FROM sessions WHERE digest=? AND expires>?)
            """, (digest, int(time())))
            if not deleted.rowcount:
                raise AccountError()
