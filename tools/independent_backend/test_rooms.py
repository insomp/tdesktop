"""PostgreSQL pair isolation, locking and retry behavior across independent clients."""
from concurrent.futures import ThreadPoolExecutor
import secrets
from threading import Barrier
import unittest

from accounts import Accounts
from client_keys import ClientKeys
from database import transaction
from pg_test import new_state
from rooms import Room
import secure_direct
import wire as w


class RoomTest(unittest.TestCase):
    def setUp(self):
        self.root = new_state(self)
        store = Accounts(self.root)
        store.new_pair()
        store.new_pair()
        self.keys = {}
        for actor, user in [(101, 'first'), (202, 'other')]:
            self.keys[actor] = ClientKeys('fixture', user, secrets.token_urlsafe(24))
        for actor, key in self.keys.items():
            other = self.keys[303 - actor]
            key.pin(other.username, other.public)
            key.peer = other.username

    def message(self, actor, rid):
        raw = (w.tag(w.SEND) + w.ints(128) + w.input_peer(actor, 303 - actor)
               + w.string(f'text {rid}') + w.long(rid))
        return bytes.fromhex(secure_direct.outgoing(raw.hex(), actor, self.keys[actor]))

    def test_concurrent_idempotent_sends_are_isolated_per_pair(self):
        payload = self.message(101, -42)
        gate = Barrier(6)

        def send(pair):
            gate.wait(timeout=10)
            return Room(self.root, pair).call(101, payload)

        with ThreadPoolExecutor(max_workers=6) as pool:
            replies = list(pool.map(send, [1, 2] * 3))
        for group in (replies[::2], replies[1::2]):
            self.assertEqual(len(set(group)), 1)
            self.assertEqual(group[0][:20], w.tag(w.SENT) + w.ints(2, 1, 2, 1))
        with transaction(self.root) as db:
            self.assertEqual(db.execute('SELECT pair,mid FROM messages ORDER BY pair').fetchall(),
                             [(1, 1), (2, 1)])
            self.assertEqual(db.execute('SELECT count(*) FROM events').fetchone(), (4,))
        read = w.tag(w.READ) + w.input_peer(202, 101) + w.ints(1)
        Room(self.root, 2).call(202, read)
        with transaction(self.root) as db:
            rows = db.execute('SELECT pair,seen,unread FROM accounts WHERE uid=202 ORDER BY pair')
            self.assertEqual(rows.fetchall(), [(1, 0, 1), (2, 1, 0)])

    def test_simultaneous_both_directions_and_stable_history(self):
        frames = [(uid, self.message(uid, rid)) for rid in range(6) for uid in (101, 202)]
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda args: Room(self.root, 1).call(*args), frames))
        self.assertEqual(len(set(results)), len(frames))
        with transaction(self.root) as db:
            rows = db.execute('SELECT mid FROM messages WHERE pair=1 ORDER BY mid')
            self.assertEqual(rows.fetchall(), [(i,) for i in range(1, 13)])
            self.assertEqual(db.execute('SELECT pts,unread FROM accounts WHERE pair=1').fetchall(),
                             [(13, 6), (13, 6)])
            self.assertEqual(db.execute('SELECT count(*) FROM events WHERE pair=1').fetchone(), (24,))
        history = (w.tag(w.GET_HISTORY) + w.input_peer(202, 101)
                   + w.ints(0, 0, 0, 30, 0, 0) + w.long(0))
        raw = Room(self.root, 1).call(202, history)
        decrypted = secure_direct.incoming('OK ' + raw.hex(), 202, self.keys[202])
        self.assertEqual(bytes.fromhex(decrypted[3:])[8:12], w.ints(12))
