from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import secrets
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4

import psycopg

import accounts
from accounts import Accounts, AccountError, Principal
from pg_test import new_state
from spaces import Spaces


class AccountsTest(unittest.TestCase):
    def setUp(self):
        self.root = new_state(self)
        self.store = Accounts(self.root)
        self.password = secrets.token_urlsafe(24)

    def test_pair_membership_and_restart(self):
        a, b = self.store.new_pair()
        c, _ = self.store.new_pair()
        second = self.store.register(b, 'second_2', self.password)
        p = self.store.resolve(second)
        self.assertGreater(p.pair, 0)
        self.assertEqual(p, Principal(p.pair, 202, 'second_2', None))
        with self.store._db() as db:
            initial = db.execute("""
                SELECT uid,pts,seen,unread FROM accounts WHERE pair=%s ORDER BY uid
            """, (p.pair,)).fetchall()
            self.assertEqual(initial, [(101, 1, 0, 0), (202, 1, 0, 0)])
        first = self.store.register(a, 'first', self.password)
        other = self.store.register(c, 'elsewhere', self.password)
        reopened = Accounts(self.root)
        self.assertEqual(reopened.resolve(first), Principal(p.pair, 101, 'first', 'second_2'))
        self.assertEqual(reopened.resolve(second), Principal(p.pair, 202, 'second_2', 'first'))
        self.assertNotEqual(reopened.resolve(other).pair, p.pair)
        self.assertIsNone(reopened.resolve(other).other)

    def test_reuse_duplicate_and_invalid_are_generic(self):
        a, b = self.store.new_pair()
        self.store.register(a, 'taken', self.password)
        errors = set()
        for invite, name in ((a, 'another'), (b, 'taken'), ('bad', 'another'),
                             (b, 'name!'), (b, 'AaaA'), (b, 'éabc'), (b, 'x' * 25),
                             (b, 'abc'), (b, '1one'), (b, None)):
            with self.assertRaises(AccountError) as error:
                self.store.register(invite, name, self.password)
            errors.add(str(error.exception))
        for invalid in ('', 'x' * 14, 'y' * 129, None, '\ud800' * 15):
            with self.assertRaises(AccountError) as error:
                self.store.register(b, 'next', invalid)
            errors.add(str(error.exception))
        self.assertEqual(errors, {str(AccountError())})
        token = self.store.register(b, 'next', self.password)
        self.assertEqual(self.store.resolve(token).other, 'taken')

    def test_minimum_maximum_passwords_and_storage(self):
        a, b = self.store.new_pair()
        with self.store._db() as db:
            pending = set(db.execute('SELECT digest FROM invitations'))
            self.assertEqual(pending, {(sha256(i.encode()).digest(),) for i in (a, b)})
        minimum = secrets.token_urlsafe(16)[:15]
        maximum = 'λ' + secrets.token_urlsafe(96)[:127]
        first = self.store.register(a, 'four', minimum)
        second = self.store.register(b, 'y' * 24, maximum)
        with self.store._db() as db:
            stored = set(db.execute('SELECT digest FROM sessions'))
            self.assertEqual(stored, {(sha256(i.encode()).digest(),) for i in (first, second)})
            self.assertEqual(db.execute('SELECT count(*) FROM invitations').fetchone(), (0,))
            self.assertEqual(db.execute('SELECT count(DISTINCT salt) FROM users').fetchone(), (2,))
            rows = db.execute('SELECT salt,verifier FROM users').fetchall()
            self.assertEqual([(len(s), len(v)) for s, v in rows], [(16, 32), (16, 32)])
        data = b''.join(pair[0] for pair in stored | pending) + b''.join(s + v for s, v in rows)
        for secret in (a, b, first, second, minimum, maximum):
            self.assertNotIn(secret.encode(), data)
        self.store.login('four', minimum)
        self.store.login('y' * 24, maximum)

    def test_revocation_is_scoped(self):
        a, b = self.store.new_pair()
        first = self.store.register(a, 'first', self.password)
        other = self.store.register(b, 'other', self.password)
        second = self.store.login('first', self.password)
        self.assertNotEqual(first, second)
        self.store.revoke(first)
        with self.assertRaises(AccountError):
            self.store.revoke_all(first)
        self.assertEqual(self.store.resolve(second).username, 'first')
        third = self.store.login('first', self.password)
        self.store.revoke_all(second)
        for token in (first, second, third, a, None, 'invalid', secrets.token_urlsafe(32)):
            with self.assertRaises(AccountError):
                self.store.resolve(token)
        self.assertEqual(self.store.resolve(other).actor, 202)

    def test_expiration_is_enforced_without_cleanup(self):
        now = 2_200_000_000
        with patch('accounts.time', return_value=now) as clock:
            a, b = self.store.new_pair()
            token = self.store.register(a, 'first', self.password)
            clock.return_value = now + accounts.INVITE_TTL
            with self.assertRaises(AccountError):
                self.store.register(b, 'other', self.password)
            self.assertEqual(self.store.resolve(token).username, 'first')
            clock.return_value = now + accounts.SESSION_TTL
            for operation in (self.store.resolve, self.store.revoke, self.store.revoke_all):
                with self.assertRaises(AccountError):
                    operation(token)

    def test_durable_bounded_throttle(self):
        a, _ = self.store.new_pair()
        self.store.register(a, 'first', self.password)
        now = 1_800_000_000
        with patch('accounts.time', return_value=now) as clock:
            bad = secrets.token_urlsafe(24)
            for _ in range(accounts.LOGIN_LIMIT):
                with self.assertRaises(AccountError):
                    self.store.login('first', bad)
            reopened = Accounts(self.root)
            clock.return_value += accounts.LOGIN_WINDOW - 1
            with patch('accounts._derive', wraps=accounts._derive) as derive:
                with self.assertRaises(AccountError) as blocked:
                    reopened.login('first', self.password)
                derive.assert_not_called()
                with self.assertRaises(AccountError) as unknown:
                    reopened.login('absent', bad)
                self.assertEqual(str(blocked.exception), str(unknown.exception))
                derive.assert_called_once()
            clock.return_value += 1
            token = reopened.login('first', self.password)
            self.assertEqual(reopened.resolve(token).username, 'first')

    def test_concurrent_redemption(self):
        a, _ = self.store.new_pair()
        hashing = accounts._derive
        ready = Barrier(2)

        def synchronized(raw, salt):
            ready.wait(timeout=10)
            return hashing(raw, salt)

        def register(name):
            try:
                return self.store.register(a, name, self.password)
            except AccountError:
                return None

        with patch('accounts._derive', side_effect=synchronized):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(register, ('first', 'other')))
        self.assertEqual(results.count(None), 1)
        winner = next(token for token in results if token)
        self.assertEqual(self.store.resolve(winner).actor, 101)

    def test_reject_unsafe_state(self):
        folder = self.root / 'unsafe'
        folder.mkdir(mode=0o700)
        link = self.root / 'link'
        link.symlink_to(folder)
        with self.assertRaises(AccountError):
            Accounts(link)
        folder.chmod(0o755)
        with self.assertRaises(AccountError):
            Accounts(folder)

    def test_public_key_conflict_preserves_invitation(self):
        a, b = self.store.new_pair()
        public = secrets.token_hex(32)
        self.store.register(a, 'first', self.password, public)
        with self.assertRaises(AccountError):
            self.store.register(b, 'second', self.password, public)
        second = secrets.token_hex(32)
        self.store.register(b, 'second', self.password, second)
        self.assertEqual(self.store.identity('second'), second)

    def test_database_outage_is_not_session_denial(self):
        with patch('accounts.transaction', side_effect=psycopg.OperationalError('offline')):
            with self.assertRaises(OSError):
                self.store.resolve(secrets.token_urlsafe(32))

    def test_concurrent_group_invite_redemption(self):
        a, b = self.store.new_pair()
        c, _ = self.store.new_pair()
        for invite, name in ((a, 'owner'), (b, 'second'), (c, 'third')):
            self.store.register(invite, name, self.password, secrets.token_hex(32))
        spaces = Spaces(self.store)
        command = dict(action='create', title='Council', kind='group', nonce=str(uuid4()))
        group = spaces.request('owner', command)[0]['id']
        code = spaces.request('owner', dict(action='invite', id=group))[0]['code']
        ready = Barrier(2)

        def join(user):
            ready.wait(timeout=10)
            return spaces.request(user, dict(action='join', code=code))[0]

        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(join, ('second', 'third')))
        self.assertCountEqual(replies, [{'id': group}, {'error': 'invalid_invite'}])
        roster = spaces.request('owner', dict(action='members', id=group))[0]['members']
        self.assertEqual(len(roster), 2)

    def test_concurrent_group_quota_and_retry(self):
        a, _ = self.store.new_pair()
        self.store.register(a, 'owner', self.password, secrets.token_hex(32))
        spaces = Spaces(self.store)
        commands = [dict(action='create', title=t, kind='group', nonce=str(uuid4()))
                    for t in ('North', 'South')]
        ready = Barrier(2)

        def create(command):
            ready.wait(timeout=10)
            return spaces.request('owner', command)[0]

        with patch('spaces.MAX_SPACES', 1):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(create, commands))
            self.assertEqual(results.count({'error': 'limit'}), 1)
            winner = next(i for i, reply in enumerate(results) if 'id' in reply)
            self.assertEqual(spaces.request('owner', commands[winner]), (results[winner], set()))
        self.assertEqual(len(spaces.request('owner', {'action': 'list'})[0]['spaces']), 1)


if __name__ == '__main__':
    unittest.main()
