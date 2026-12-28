from binascii import unhexlify
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from struct import unpack_from
import subprocess
from tempfile import TemporaryDirectory
from threading import Timer
import unittest

import wire as w
from service import Lab
from test_bridge import COMMAND, STATE, frame, send
from test_dialogs import page, read


def difference(pts):
    return w.tag(w.DIFF) + w.ints(0, pts, 0, -1)


def history(actor, other, offset=0, add=0, limit=30):
    return (w.tag(w.GET_HISTORY) + w.input_peer(actor, other)
            + w.ints(offset, 0, add, limit, 0, 0) + w.long(0))


def text(actor, peer, msg, rid, flags=128):
    return w.tag(w.SEND) + w.ints(flags) + send(actor, peer, msg, rid)[8:]


def peer_dialogs(actor, peer):
    item = w.tag(w.INPUT_DIALOG_PEER) + w.input_peer(actor, peer)
    return w.tag(w.GET_PEER_DIALOGS) + w.vector([item])


class DesktopTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.database = Path(tmp.name).resolve() / 'local chat.sqlite'

    @contextmanager
    def launch(self, actor):
        command = COMMAND + ['--actor', str(actor), '--database', str(self.database)]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as child:
            watchdog = Timer(20, child.kill)
            watchdog.start()
            try:
                def call(body, as_actor=actor):
                    child.stdin.write(frame(as_actor, body))
                    child.stdin.flush()
                    line = child.stdout.readline()
                    if as_actor != actor:
                        self.assertEqual(line, b'ERR ACTOR\n')
                        return
                    self.assertTrue(line.startswith(b'OK ') and line.endswith(b'\n'), line[:40])
                    return unhexlify(line[3:-1])

                yield call
                child.stdin.close()
                self.assertEqual(child.wait(timeout=5), 0)
                self.assertEqual(child.stdout.read() + child.stderr.read(), b'')
            finally:
                watchdog.cancel()
                if child.poll() is None:
                    child.kill()

    def test_open_send_read_restart(self):
        request = text(101, 202, 'Hi Bo', 11)
        with self.launch(101) as ada, self.launch(202) as bo:
            ada(text(202, 101, 'wrong actor', 33), as_actor=202)
            self.assertIn(w.string('Welcome to the local chat.'), ada(page()))
            self.assertEqual(bo(STATE)[:8], w.tag(w.STATE) + w.ints(3))
            ack = ada(request)
            self.assertEqual(ack[:20], w.tag(w.SENT) + w.ints(2, 2, 4, 1))
            self.assertIn(w.string('Hi Bo'), bo(difference(3)))
            detail = bo(peer_dialogs(202, 101))
            self.assertEqual(detail[:4], w.tag(w.PEER_DIALOGS))
            self.assertEqual(detail[4:-24], bo(page())[4:])
            self.assertEqual(detail[-4:], w.ints(1))
            self.assertEqual(bo(read(202, 101, 2)), w.tag(w.AFFECTED) + w.ints(5, 1))
            self.assertIn(w.tag(w.OUTBOX) + w.peer(202) + w.ints(2, 5, 1), ada(difference(4)))
        with self.launch(202) as bo:
            self.assertEqual(bo(STATE)[-4:], w.ints(0))
            bo(text(202, 101, 'Back soon', 11))
        with self.launch(101) as ada:
            self.assertEqual(ada(request), ack)
            self.assertIn(w.string('Back soon'), ada(difference(5)))
            self.assertEqual(ada(difference(6))[:4], w.tag(w.EMPTY))
            self.assertEqual(ada(history(101, 202))[8:12], w.ints(3))

    def test_simultaneous_writers_and_restart(self):
        def burst(actor, other):
            with self.launch(actor) as call:
                return [unpack_from('<ii', call(text(actor, other, f'{actor}/{i}', i)), 8)
                        for i in range(16)]

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(burst, 101, 202)
            second = pool.submit(burst, 202, 101)
            pairs = first.result() + second.result()
        self.assertEqual(sorted(pairs), [(i, i + 2) for i in range(2, 34)])
        for actor in (101, 202):
            with self.launch(actor) as call:
                state = call(STATE)
                self.assertEqual(state[4:8], w.ints(35))
                self.assertEqual(state[-4:], w.ints(16))
                self.assertEqual(call(difference(3))[12:16], w.ints(32))

    def test_message_peer_is_always_the_other_participant(self):
        db = Lab(welcome=True)
        self.addCleanup(db.close)
        for mid, src, dst, pts in ((1, 202, 101, 1), (2, 101, 202, 3)):
            if mid == 2:
                db.call(src, text(src, dst, 'Hello', 11))
            for actor, other, flags in ((src, dst, 258), (dst, src, 256)):
                prefix = (w.tag(0x7600B9D3) + w.ints(flags, 0, mid)
                          + w.peer(src) + w.peer(other))
                for request in (page(), peer_dialogs(actor, other), difference(pts),
                                history(actor, other)):
                    self.assertIn(prefix, db.call(actor, request))

    def test_require_paired_options_and_absolute_path(self):
        for args in (['--actor', '101'], ['--database', str(self.database)],
                     ['--actor', '303', '--database', str(self.database)],
                     ['--actor', '101', '--database', 'relative.sqlite']):
            result = subprocess.run(COMMAND + args, input=b'', capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 2)
            self.assertFalse(self.database.exists())

    def test_users_contacts_and_resolve(self):
        db = Lab()
        self.addCleanup(db.close)
        for actor, peer in ((101, 202), (202, 101)):
            user = w.tag(w.INPUT_USER) + w.long(peer) + w.long(w.PEER_REFS[actor, peer])
            req = w.tag(w.GET_USERS) + w.vector([w.tag(w.INPUT_USER_SELF), user])
            self.assertEqual(db.call(actor, req), w.users(actor, [actor, peer]))
            self.assertEqual(db.call(actor, w.tag(w.GET_FULL_USER) + user)[:4], w.tag(w.USER_FULL))
            contacts = db.call(actor, w.tag(w.GET_CONTACTS) + w.long(0))
            self.assertIn(w.tag(w.CONTACT) + w.long(peer) + w.tag(w.TRUE), contacts)
            self.assertIn(w.tag(0xB1B8CC83) + w.ints(0x180B, 16) + w.long(peer), contacts)
            alias = w.string('@' + w.USERNAMES[peer].upper())
            result = db.call(actor, w.tag(w.RESOLVE_USERNAME) + w.ints(0) + alias)
            self.assertEqual(result, w.tag(w.RESOLVED_PEER) + w.peer(peer) + w.vector() + w.users(actor, [peer]))
            search = db.call(actor, w.tag(w.SEARCH_CONTACTS) + w.ints(0) + alias + w.ints(10))
            self.assertIn(w.peer(peer), search)
            with self.assertRaises(PermissionError):
                db.call(actor, req[:-8] + w.long(0))
            with self.assertRaises(PermissionError):
                db.call(actor, w.tag(w.RESOLVE_USERNAME) + w.ints(0) + w.string('unknown'))

    def test_centered_history_and_silent_text(self):
        db = Lab()
        self.addCleanup(db.close)
        for i in range(1, 10):
            db.call(101, text(101, 202, f'm{i}', i, 0xE2))
        for offset, add, expected in ((5, -2, [6, 5, 4, 3]), (8, -4, [9, 8]), (10, -4, [])):
            result = db.call(202, history(202, 101, offset, add, 4))
            self.assertEqual(result[16:20], w.ints(len(expected)))
            self.assertEqual([i for i in range(9, 0, -1) if w.string(f'm{i}') in result], expected)
        self.assertIn(w.tag(0x7600B9D3) + w.ints(0x2100, 0, 9), db.call(202, difference(1)))


if __name__ == '__main__':
    unittest.main()
