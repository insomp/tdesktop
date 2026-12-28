"""Exercise the child process over real pipes. Run with python -B test_bridge.py."""
from binascii import hexlify, unhexlify
from pathlib import Path
import subprocess
import sys
from threading import Timer
import unittest

import wire as w
from bridge import MAX_LINE


COMMAND = [sys.executable, '-B', str(Path(__file__).with_name('bridge.py'))]
STATE = w.tag(w.GET_STATE)


def frame(actor, body):
    return str(actor).encode('ascii') + b' ' + hexlify(body) + b'\n'


def send(actor, dst, text, rid):
    return (w.tag(w.SEND) + w.ints(0) + w.input_peer(actor, dst)
            + w.string(text) + w.long(rid))


class BridgeTest(unittest.TestCase):
    def batch(self, data):
        result = subprocess.run(COMMAND, input=data, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b'')
        return result.stdout.splitlines(keepends=True)

    def test_two_way_sync_and_read_receipts(self):
        with subprocess.Popen(COMMAND, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as child:
            watchdog = Timer(10, child.kill)
            watchdog.start()
            try:
                def call(actor, body):
                    child.stdin.write(frame(actor, body))
                    child.stdin.flush()
                    line = child.stdout.readline()
                    self.assertTrue(line.startswith(b'OK ') and line.endswith(b'\n'))
                    return unhexlify(line[3:-1])

                self.assertEqual(call(202, STATE)[:12], w.tag(w.STATE) + w.ints(1, 0))
                msg = send(101, 202, 'Hi 👋', 7)
                ack = call(101, msg)
                self.assertEqual(ack[:20], w.tag(w.SENT) + w.ints(2, 1, 2, 1))
                self.assertEqual(call(101, msg), ack)
                diff = call(202, w.tag(w.DIFF_ANDROID) + w.ints(0, 1, 0, 0))
                self.assertEqual(diff[:16], w.tag(w.DIFFERENCE) + w.ints(0) + w.tag(w.VECTOR) + w.ints(1))
                self.assertIn(w.string('Hi 👋'), diff)
                read = w.tag(w.READ) + w.input_peer(202, 101) + w.ints(1)
                self.assertEqual(call(202, read), w.tag(w.AFFECTED) + w.ints(3, 1))
                sync = w.tag(w.DIFF) + w.ints(0, 2, 0, 0)
                self.assertIn(w.tag(w.INBOX) + w.ints(0) + w.peer(101) + w.ints(1, 0, 3, 1),
                              call(202, sync))
                self.assertIn(w.tag(w.OUTBOX) + w.peer(202) + w.ints(1, 3, 1), call(101, sync))
                call(202, send(202, 101, 'Hello', 7))
                self.assertIn(w.string('Hello'), call(101, w.tag(w.DIFF) + w.ints(0, 3, 0, 0)))
                child.stdin.close()
                self.assertEqual(child.wait(timeout=5), 0)
                self.assertEqual(child.stdout.read() + child.stderr.read(), b'')
            finally:
                watchdog.cancel()
                if child.poll() is None:
                    child.kill()

    def test_reject_and_recover(self):
        valid = frame(101, send(101, 202, 'test', 1))
        cases = [
            (b'\n', b'FORMAT'), (b'101 00 00\n', b'FORMAT'), (b'101 01f\n', b'FORMAT'),
            (b'101 \xff\n', b'FORMAT'), (frame(303, STATE), b'ACTOR'),
            (frame(101, b'\x00'), b'REQUEST'), (frame(101, STATE + b'X'), b'REQUEST'),
            (frame(202, send(101, 202, 'test', 1)), b'PEER'),
            (b'x' * (2 * MAX_LINE + 1) + valid, b'SIZE'),
            (b'x' * MAX_LINE + b'\n', b'SIZE'),
        ]
        probe = frame(202, STATE).upper().replace(b'\n', b'\r\n')
        replies = self.batch(b''.join(line for line, _ in cases) + probe + valid)
        self.assertEqual(replies[:-2], [b'ERR ' + code + b'\n' for _, code in cases])
        self.assertTrue(replies[-2].startswith(b'OK ' + hexlify(w.tag(w.STATE) + w.ints(1, 0))))
        self.assertTrue(replies[-1].startswith(b'OK ' + hexlify(w.tag(w.SENT) + w.ints(2, 1))))

    def test_eof_and_process_isolation(self):
        self.assertEqual(self.batch(b''), [])
        self.assertEqual(self.batch(frame(101, STATE)[:-1]), [b'ERR FORMAT\n'])
        self.assertEqual(self.batch(b'x' * (MAX_LINE + 1)), [b'ERR SIZE\n'])
        self.batch(frame(101, send(101, 202, 'temporary', 1)))
        state, = self.batch(frame(202, STATE))
        self.assertTrue(state.startswith(b'OK ' + hexlify(w.tag(w.STATE) + w.ints(1, 0))))


if __name__ == '__main__':
    unittest.main()
