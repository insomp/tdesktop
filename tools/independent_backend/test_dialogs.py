import unittest

import wire as w
from service import Lab


NOW = 1_800_000_000
FILTERS = w.tag(w.GET_DIALOG_FILTERS)
PINNED = w.tag(w.GET_PINNED_DIALOGS) + w.ints(0)


def page(flags=3, folder=0, date=0, mid=0, peer=w.INPUT_PEER_EMPTY, limit=20, cache=0):
    return (w.tag(w.GET_DIALOGS) + w.ints(flags) + (w.ints(folder) if flags & 2 else b'')
            + w.ints(date, mid) + w.tag(peer) + w.ints(limit) + w.long(cache))


def send(src, dst, body, rid):
    return w.tag(w.SEND) + w.ints(0) + w.input_peer(src, dst) + w.string(body) + w.long(rid)


def read(src, dst, mid):
    return w.tag(w.READ) + w.input_peer(src, dst) + w.ints(mid)


class DialogTest(unittest.TestCase):
    def setUp(self):
        lab = Lab(clock=lambda: NOW)
        self.addCleanup(lab.close)
        self.call = lab.call

    def test_initial_screen(self):
        for flags in range(4):
            self.assertEqual(self.call(101, page(flags)), w.tag(w.DIALOGS) + w.ints(0) + w.vector() * 4)
        self.assertEqual(self.call(101, FILTERS),
                         w.tag(w.DIALOG_FILTERS) + w.ints(0) + w.vector([w.tag(w.DEFAULT_FILTER)]))
        self.assertEqual(self.call(101, PINNED),
                         w.tag(w.PEER_DIALOGS) + w.ints(0) + w.vector() * 4 + w.state(1, NOW, 0))

    def check_dialog(self, actor, message, inbox, outbox, unread):
        other = 202 if actor == 101 else 101
        entry = (w.tag(w.DIALOG) + w.ints(0) + w.peer(other)
                 + w.ints(message['mid'], inbox, outbox, unread, 0, 0, 0)
                 + w.tag(w.NOTIFY_SETTINGS) + w.ints(0))
        top = w.vector([w.message(actor, message)])
        expected = w.tag(w.DIALOGS) + w.ints(0) + w.vector([entry]) + top + w.vector() + w.users(actor)
        self.assertEqual(self.call(actor, page()), expected)

    def test_top_and_receipts_in_both_directions(self):
        one = dict(mid=1, src=101, dst=202, stamp=NOW, body='one')
        two = dict(mid=2, src=101, dst=202, stamp=NOW, body='two')
        reply = dict(mid=3, src=202, dst=101, stamp=NOW, body='reply')
        self.call(101, send(101, 202, 'one', 1))
        self.check_dialog(101, one, 0, 0, 0)
        self.check_dialog(202, one, 0, 0, 1)
        self.assertEqual(self.call(202, PINNED)[-24:], w.state(2, NOW, 1))
        self.call(101, send(101, 202, 'two', 2))
        self.call(202, read(202, 101, 1))
        self.check_dialog(202, two, 1, 0, 1)
        self.check_dialog(101, two, 0, 1, 0)
        self.call(202, send(202, 101, 'reply', 1))
        self.call(101, read(101, 202, 3))
        self.check_dialog(101, reply, 3, 1, 0)
        self.check_dialog(202, reply, 1, 3, 1)

    def test_reject_unsupported_and_malformed(self):
        for request in (page(flags=4), page(folder=1), page(date=1), page(mid=1),
                        page(peer=w.INPUT_PEER), page(limit=0), page(limit=101), page(cache=1),
                        page()[:-1], page() + b'x', PINNED[:-1], PINNED + b'x', FILTERS + b'x',
                        w.tag(w.GET_PINNED_DIALOGS) + w.ints(1)):
            with self.assertRaises(ValueError):
                self.call(101, request)


if __name__ == '__main__':
    unittest.main()
