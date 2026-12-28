"""Offline PostgreSQL snapshot and replacement invitation regressions."""
from contextlib import redirect_stdout
from io import StringIO
import secrets
import unittest

from psycopg import sql

from accounts import AccountError, Accounts
from database import MARKER, drop_schema, schema_name, transaction
from hub import state_lock
from operations import backup, replace_invitation, restore
from pg_test import new_state
from snapshot import TABLES


def run_quietly(action, *args):
    output = StringIO()
    with redirect_stdout(output):
        action(*args)
    return output.getvalue().strip()


class OperationsTest(unittest.TestCase):
    def setUp(self):
        self.root = new_state(self)
        self.source = Accounts(self.root)
        self.snapshot = self.root.parent / 'snapshot'
        self.destination = self.root.parent / 'recovered'
        self.password = secrets.token_urlsafe(24)

    def recover(self):
        run_quietly(backup, self.root, self.snapshot)
        run_quietly(restore, self.snapshot, self.destination)
        self.addCleanup(drop_schema, schema_name(self.destination))
        return Accounts(self.destination)

    def test_backup_restores_durable_tables_only(self):
        a, b = self.source.new_pair()
        token = self.source.register(a, 'alice', self.password, secrets.token_hex(32))
        self.source.register(b, 'bravo', self.password, secrets.token_hex(32))
        pair = self.source.resolve(token).pair
        self.source.new_pair()
        # Exercise COPY text escaping and bytea round-trips independently
        # of the end-to-end encryption and transport tests.
        body = 'λ\tline\n\\N'
        with transaction(self.root, write=True) as db:
            db.execute("INSERT INTO attempts VALUES ('alice',1,2200000000)")
            db.execute("INSERT INTO spaces VALUES (37,'alice','Group','group','n',20)")
            db.execute("INSERT INTO space_members VALUES (37,'alice',91,1)")
            db.execute("INSERT INTO space_invites VALUES (%s,37,2200000000)",
                       (secrets.token_bytes(32),))
            db.execute("""
                INSERT INTO space_posts VALUES (91,37,'alice','p',%s,%s,2200000000)
            """, (body, bytes(range(256))))
            db.execute("INSERT INTO space_bookmarks VALUES (37,'alice',91)")
            db.execute("""
                INSERT INTO messages VALUES (%s,1,101,202,-9000000000000,%s,2200000000,1)
            """, (pair, body))
            db.execute("""
                INSERT INTO events VALUES (%s,101,2,'new',1,2200000000,0),
                                          (%s,202,2,'new',1,2200000000,1)
            """, (pair, pair))
            db.execute('UPDATE accounts SET pts=2,unread=(uid=202)::int WHERE pair=%s', (pair,))
        recovered = self.recover()
        self.assertNotEqual(schema_name(self.root), schema_name(self.destination))
        self.assertNotEqual((self.root / 'server.pem').read_bytes(),
                            (self.destination / 'server.pem').read_bytes())
        self.assertEqual({p.name for p in self.snapshot.iterdir()},
                         {t + '.copy' for t in TABLES} | {'manifest.json'})
        for path in [self.snapshot, *self.snapshot.iterdir()]:
            self.assertFalse(path.stat().st_mode & 0o077)
        with transaction(self.root) as src, transaction(self.destination) as dst:
            for name in TABLES:
                query = sql.SQL('SELECT * FROM {}').format(sql.Identifier(name))
                self.assertCountEqual(src.execute(query).fetchall(), dst.execute(query).fetchall())
            for name in ('sessions', 'attempts', 'invitations', 'space_invites'):
                query = sql.SQL('SELECT count(*) FROM {}').format(sql.Identifier(name))
                self.assertGreater(src.execute(query).fetchone()[0], 0)
                self.assertEqual(dst.execute(query).fetchone()[0], 0)
        self.assertEqual(self.source.resolve(token).username, 'alice')
        with self.assertRaises(AccountError):
            recovered.resolve(token)
        new = recovered.login('alice', self.password)
        self.assertEqual(recovered.resolve(new).other, 'bravo')
        with transaction(self.destination, write=True) as db:
            for table, column, expected in [('pairs', 'pair', 3), ('spaces', 'id', 38),
                                            ('space_posts', 'id', 92)]:
                result = db.execute('SELECT nextval(pg_get_serial_sequence(%s,%s))',
                                    (table, column)).fetchone()
                self.assertEqual(result, (expected,))

    def test_reissue_after_partial_pair_recovery(self):
        a, b = self.source.new_pair()
        self.source.register(b, 'bravo', self.password, secrets.token_hex(32))
        recovered = self.recover()
        issue = lambda: run_quietly(replace_invitation, self.destination, 'bravo')
        first, second = issue(), issue()
        for stale in (a, first):
            with self.assertRaises(AccountError):
                recovered.register(stale, 'alice', self.password, secrets.token_hex(32))
        token = recovered.register(second, 'alice', self.password, secrets.token_hex(32))
        self.assertEqual(recovered.resolve(token).other, 'bravo')
        self.assertEqual(recovered.resolve(token).actor, 101)
        for username in ('bravo', 'alice', 'absent'):
            with self.assertRaises(ValueError):
                run_quietly(replace_invitation, self.destination, username)

    def test_lock_integrity_and_privacy(self):
        with state_lock(self.root), self.assertRaises(RuntimeError):
            backup(self.root, self.snapshot)
        with self.assertRaises(ValueError):
            backup(self.root, self.root / 'nested')
        run_quietly(backup, self.root, self.snapshot)
        with self.assertRaises(FileExistsError):
            restore(self.snapshot, self.root)
        path = self.snapshot / 'pairs.copy'
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            restore(self.snapshot, self.destination)
        path.chmod(0o600)
        path.write_bytes(b'123\n')
        with self.assertRaisesRegex(ValueError, 'checksum'):
            restore(self.snapshot, self.destination)
        self.assertFalse((self.destination / MARKER).exists())
        self.source.new_pair()


if __name__ == '__main__':
    unittest.main()
