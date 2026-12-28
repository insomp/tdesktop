from contextlib import closing
from pathlib import Path
from struct import unpack_from
from tempfile import TemporaryDirectory
import unittest

import wire as w
from service import Lab
from demo import ADA, BO, NOW, STATE_REQUEST, catch_up, history, lookup, read, send


class TestLab(unittest.TestCase):
    def setUp(self):
        self.db = Lab(clock=lambda: NOW)
        self.addCleanup(self.db.close)
        self.call = self.db.call

    def state(self, uid=BO):
        return unpack_from('<5i', self.call(uid, STATE_REQUEST), 4)

    def test_send_retry_after_restart(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'db.sqlite'
            first = send('Hello', -9223372036854775808)
            with closing(Lab(path, lambda: NOW)) as db:
                ack = db.call(ADA, first)
                db.call(ADA, send('Next', 7))
            with closing(Lab(path, lambda: NOW + 5)) as db:
                self.assertEqual(db.call(ADA, first), ack)
                self.assertEqual(db.call(BO, STATE_REQUEST), w.state(3, NOW + 5, 2))
                self.assertEqual(unpack_from('<i', db.call(BO, history()), 8)[0], 2)

    def test_same_id_different_payload_fails(self):
        self.call(ADA, send('One', 7))
        with self.assertRaises(ValueError):
            self.call(ADA, send('Two', 7))
        self.assertEqual(self.state(), (2, 0, NOW, 0, 1))

    def test_random_id_scoped_to_sender(self):
        self.call(ADA, send('One', 7))
        self.call(BO, send('Two', 7, BO, ADA))
        self.assertEqual(self.state(ADA), self.state(BO))
        self.assertEqual(self.state()[-1], 1)
        self.assertEqual(unpack_from('<i', self.call(BO, history()), 8)[0], 2)

    def test_tl_string_boundaries_and_non_ascii(self):
        for i, body in enumerate(['é', 'a'*253, 'b'*254, '🗂'*4096]):
            self.call(ADA, send(body, i+1))
            self.assertIn(w.string(body), self.call(BO, history()))

    def test_bad_requests_have_no_side_effect(self):
        req = send('ok', 1)
        for invalid in [req[:-1], req+b'X', req[:4]+w.ints(1)+req[8:],
                        w.tag(0x12345678), send('  ', 1), send('x'*4097, 1),
                        req[:28] + b'\xff' + req[29:], req[:31]+b'X'+req[32:]]:
            with self.assertRaises(ValueError):
                self.call(ADA, invalid)
        self.assertEqual(self.state(), (1, 0, NOW, 0, 0))

    def test_fixture_access_checks(self):
        with self.assertRaises(PermissionError):
            self.call(303, STATE_REQUEST)
        req = send('ok', 1)
        with self.assertRaises(PermissionError):
            self.call(BO, req)
        with self.assertRaises(PermissionError):
            self.call(ADA, req[:20] + w.long(0) + req[28:])
        self.assertEqual(self.state()[0], 1)

    def test_difference_formats(self):
        self.call(ADA, send('First', 2))
        android = bytes.fromhex('51969325 01000000 01000000 e8030000 00000000 00000000')
        other = bytes.fromhex('63f7c219 00000000 01000000 00000000 00000000')
        self.assertEqual(self.call(BO, android), self.call(BO, other))
        self.assertEqual(self.call(BO, android), self.call(BO, catch_up(1)))
        self.assertEqual(self.call(BO, catch_up(2)), w.tag(w.EMPTY) + w.ints(NOW, 0))

    def test_difference_page_snapshots(self):
        self.call(ADA, send('One', 1))
        self.call(ADA, send('Two', 2))
        self.call(BO, read(2))
        a = self.call(BO, catch_up(1, limit=1))
        self.assertEqual(a[:4], w.tag(w.SLICE))
        self.assertEqual(a[-24:], w.state(2, NOW, 1))
        b = self.call(BO, catch_up(2, limit=1))
        self.assertEqual(b[-24:], w.state(3, NOW, 2))
        c = self.call(BO, catch_up(3, limit=1))
        self.assertEqual(c[:4], w.tag(w.DIFFERENCE))
        self.assertEqual(c[-24:], w.state(4, NOW, 0))
        self.assertEqual(self.call(BO, catch_up(1, True, 2)), w.tag(w.TOO_LONG)+w.ints(4))

    def test_lookup_formats(self):
        self.call(ADA, send('One', 7))
        android = bytes.fromhex('74fa2242 15c4b51c 01000000 01000000')
        other = bytes.fromhex('0665c663 15c4b51c 01000000 22a376a6 01000000')
        self.assertEqual(self.call(BO, android), self.call(BO, other))
        self.assertIn(w.string('One'), self.call(BO, android))
        self.assertIn(w.tag(0x90A6CA84) + w.ints(0, 7), self.call(BO, lookup([7])))

    def test_reject_crossed_layouts(self):
        for bad in [w.tag(w.LOOKUP_ANDROID)+lookup([2])[4:],
                    w.tag(w.LOOKUP)+lookup([2], True)[4:],
                    w.tag(w.DIFF_ANDROID)+catch_up(1)[4:],
                    catch_up(1, limit=0), catch_up(2), history(limit=101), read(-1)]:
            with self.assertRaises(ValueError):
                self.call(BO, bad)

    def test_history_boundaries(self):
        self.call(ADA, send('First', 2))
        self.call(ADA, send('Second', 3))
        self.assertEqual(self.call(BO, history()), self.call(BO, lookup([2, 1])))
        self.assertEqual(self.call(BO, history(2, 1)), w.tag(w.PAGE) + w.ints(0, 2)
                         + self.call(BO, lookup([1]))[4:])
        self.assertEqual(unpack_from('<i', self.call(BO, history(1)), 16)[0], 0)

    def test_partial_and_duplicate_read_receipts(self):
        self.call(ADA, send('First', 2))
        self.call(ADA, send('Second', 3))
        self.assertEqual(self.call(BO, read(1)), w.tag(w.AFFECTED) + w.ints(4, 1))
        self.assertEqual(self.state()[-1], 1)
        self.assertEqual(self.call(BO, read(1)), w.tag(w.AFFECTED) + w.ints(4, 0))
        inbox = w.tag(w.INBOX) + w.ints(0) + w.peer(ADA) + w.ints(1, 1, 4, 1)
        outbox = w.tag(w.OUTBOX) + w.peer(BO) + w.ints(1, 4, 1)
        self.assertIn(inbox, self.call(BO, catch_up(3)))
        self.assertIn(outbox, self.call(ADA, catch_up(3)))
        self.call(BO, read(0))
        self.call(BO, read(1))
        self.assertEqual(self.state(), (5, 0, NOW, 0, 0))


if __name__ == '__main__':
    unittest.main()
