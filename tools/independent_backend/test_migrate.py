"""Exercise the offline SQLite importer with disposable client identities."""
from base64 import b64decode
from contextlib import closing
import fcntl
import os
from pathlib import Path
import secrets
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from accounts import AccountError, Accounts, _derive, _digest
from client_keys import ClientKeys
import database
from demo import history, send
from migrate import migrate
from rooms import Room
from secure_direct import incoming
from spaces import Spaces
import wire as w


# Preserve the legacy column layout independently of the PostgreSQL schema.
LEGACY = """
    CREATE TABLE pairs(pair INTEGER PRIMARY KEY);
    CREATE TABLE users(username TEXT PRIMARY KEY,pair,actor,salt,verifier);
    CREATE TABLE identities(username TEXT PRIMARY KEY,public);
    CREATE TABLE invitations(digest,pair,actor,expires);
    CREATE TABLE sessions(digest,username,expires);
    CREATE TABLE attempts(username,attempts,until);
    CREATE TABLE spaces(id INTEGER PRIMARY KEY,owner,title,kind,nonce,used);
    CREATE TABLE space_members(space,username,seen,muted);
    CREATE TABLE space_posts(id INTEGER PRIMARY KEY,space,sender,nonce,body,image,stamp);
    CREATE TABLE space_bookmarks(space,username,post);
    CREATE TABLE space_invites(digest,space,expires);
    INSERT INTO pairs VALUES (7),(24),(80);
"""


def write_room(path, body, *, read):
    path.touch(mode=0o600)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE accounts(uid INTEGER PRIMARY KEY,pts,seen,unread);
            CREATE TABLE messages(mid INTEGER PRIMARY KEY,src,dst,rid,body,stamp,silent);
            CREATE TABLE events(uid,pts,kind,mid,stamp,unread);
            INSERT INTO accounts VALUES (101,2,0,0),(202,2,0,1);
            INSERT INTO events VALUES (101,2,'new',1,1800000000,0),(202,2,'new',1,1800000000,1);
        """)
        db.execute('INSERT INTO messages VALUES (1,101,202,99,?,1800000000,0)', (body,))
        if read:
            db.executescript("""
                UPDATE accounts SET pts=3,seen=(uid=202),unread=0;
                INSERT INTO events VALUES (101,3,'out',1,1800000001,0),(202,3,'in',1,1800000001,0);
            """)


class MigrationTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        env = patch.dict(os.environ, XDG_DATA_HOME=str(base / 'keys'))
        env.start()
        self.addCleanup(env.stop)
        self.old, self.new = base / 'sqlite', base / 'postgres'
        self.old.mkdir(mode=0o700)
        (self.old / 'rooms').mkdir(mode=0o700)
        self.file = self.old / 'accounts.sqlite3'
        self.file.touch(mode=0o600)
        with closing(sqlite3.connect(self.file)) as db:
            db.executescript(LEGACY)

    def source_files(self):
        return {p: p.read_bytes() for p in self.old.rglob('*') if p.is_file()}

    def test_encrypted_history_and_sign_in(self):
        password = secrets.token_urlsafe(24)
        token, invite, join = (secrets.token_urlsafe(32) for _ in range(3))
        pairs = [(7, 'alice', 'bravo'), (24, 'chris', 'dana')]
        nonce = str(uuid4())
        photo = b'\xff\xd8\xff\x00' + bytes(range(256))
        with closing(sqlite3.connect(self.file)) as db, db:
            for pair, left, right in pairs:
                keys = {}
                for name, actor in ((left, 101), (right, 202)):
                    keys[name] = ClientKeys('test', name, password)
                    salt = secrets.token_bytes(16)
                    db.execute('INSERT INTO users VALUES (?,?,?,?,?)',
                               (name, pair, actor, salt, _derive(password.encode(), salt)))
                    db.execute('INSERT INTO identities VALUES (?,?)', (name, keys[name].public))
                sender = keys[left]
                sender.pin(right, keys[right].public)
                raw = w.string(right) + send('From ' + left, 99)
                body = w.ENVELOPE_PREFIX + sender.seal('direct', raw, [right])
                write_room(self.old / 'rooms' / f'{pair}.sqlite3', body, read=pair == 7)
                if left == 'alice':
                    caption = sender.seal(f'room:41:{nonce}:text', b'\x01caption', [right])
                    image = b64decode(sender.seal(f'room:41:{nonce}:photo', photo, [right]))
            db.execute("INSERT INTO sessions VALUES (?,'alice',2200000000)", (_digest(token),))
            db.execute("INSERT INTO attempts VALUES ('alice',2,2200000000)")
            db.execute('INSERT INTO invitations VALUES (?,80,101,2200000000)', (_digest(invite),))
            db.execute("INSERT INTO spaces VALUES (41,'alice','Group','group',?,?)",
                       (str(uuid4()), len(caption) + len(image)))
            db.execute("INSERT INTO space_members VALUES (41,'alice',0,0),(41,'bravo',64,1)")
            db.execute("INSERT INTO space_posts VALUES (64,41,'alice',?,?,?,1800000000)",
                       (nonce, caption, image))
            db.execute("INSERT INTO space_bookmarks VALUES (41,'bravo',64)")
            db.execute('INSERT INTO space_invites VALUES (?,41,2200000000)', (_digest(join),))

        before = self.source_files()
        counts = migrate(self.old, self.new)
        self.addCleanup(database.drop_schema, database.schema_name(self.new))
        self.assertEqual(self.source_files(), before)
        self.assertEqual((counts['accounts'], counts['messages'], counts['events']), (6, 2, 6))
        accounts = Accounts(self.new)
        with self.assertRaises(AccountError):
            accounts.resolve(token)
        with database.transaction(self.new) as db:
            rows = db.execute('SELECT pair,seen,unread FROM accounts WHERE uid=202 ORDER BY pair')
            self.assertEqual(rows.fetchall(), [(7, 1, 0), (24, 0, 1), (80, 0, 0)])
            self.assertEqual(db.execute('SELECT attempts FROM attempts').fetchone(), (2,))
            self.assertEqual(db.execute('SELECT image FROM space_posts').fetchone(), (image,))
        for pair, left, right in pairs:
            user = accounts.resolve(accounts.login(right, password))
            self.assertEqual((user.pair, user.other), (pair, left))
            client = ClientKeys('test', right, password, accounts.identity(right))
            client.peer = left
            client.pin(left, accounts.identity(left))
            reply = Room(self.new, pair).call(202, history())
            plain = incoming('OK ' + reply.hex(), 202, client)
            self.assertIn(w.string('From ' + left), bytes.fromhex(plain[3:]))
            if right == 'bravo':
                result = Spaces(accounts).request(right, dict(action='history', id=41, before=0))[0]
                self.assertTrue(result['posts'][0]['saved'])
                self.assertEqual(result['posts'][0]['text'], caption)
                picture = Spaces(accounts).request(right, dict(action='image', id=41, post=64))[0]
                self.assertEqual(client.open(f'room:41:{nonce}:photo', picture['image'], left), photo)
        self.assertEqual(Spaces(accounts).request('chris', dict(action='join', code=join))[0],
                         {'id': 41})
        new_key = ClientKeys('test', 'ellen', password)
        new_token = accounts.register(invite, 'ellen', password, new_key.public)
        self.assertEqual(accounts.resolve(new_token).pair, 80)
        accounts.new_pair()
        with database.transaction(self.new) as db:
            self.assertEqual(db.execute('SELECT max(pair) FROM pairs').fetchone(), (81,))

    def test_live_source_is_locked(self):
        with self.file.open('rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            with self.assertRaises(BlockingIOError):
                migrate(self.old, self.new)
        self.assertFalse(self.new.exists())

    def test_plaintext_rejection_rolls_back_new_schema(self):
        write_room(self.old / 'rooms' / '7.sqlite3', 'plaintext', read=False)
        before = self.source_files()
        suffix = secrets.token_hex(16)
        with patch('database.secrets.token_hex', return_value=suffix):
            with self.assertRaises(ValueError):
                migrate(self.old, self.new)
        self.assertFalse((self.new / database.MARKER).exists())
        with database.connect() as db:
            created = db.execute('SELECT 1 FROM pg_namespace WHERE nspname=%s', ('chat_' + suffix,))
            self.assertIsNone(created.fetchone())
        self.assertEqual(self.source_files(), before)


if __name__ == '__main__':
    unittest.main()
