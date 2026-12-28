"""Exercise the local Linux socket service and relay without an SSH server."""
from binascii import hexlify, unhexlify
from pathlib import Path
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest

from bridge import MAX_LINE
import wire as w


HERE = Path(__file__).resolve().parent
STATE = w.tag(w.GET_STATE)


def frame(actor, request):
    return str(actor).encode('ascii') + b' ' + hexlify(request) + b'\n'


def send(actor, peer, text, rid):
    return (w.tag(w.SEND) + w.ints(0) + w.input_peer(actor, peer)
            + w.string(text) + w.long(rid))


def history(actor, peer):
    return (w.tag(w.GET_HISTORY) + w.input_peer(actor, peer)
            + w.ints(0, 0, 0, 20, 0, 0) + w.long(0))


@unittest.skipUnless(sys.platform.startswith('linux'), 'Linux Unix sockets required')
class SocketServiceTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir='/tmp')
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.database = self.folder / 'chat.sqlite3'

    def command(self, actor, script='serve.py'):
        result = [sys.executable, '-B', str(HERE / script), '--actor', str(actor),
                  '--socket', str(self.folder / f'{actor}.sock')]
        if script == 'serve.py':
            result += ['--database', str(self.database)]
        return result

    def stop(self, server, sig=signal.SIGTERM):
        if server.poll() is not None:
            return
        server.send_signal(sig)
        try:
            out, err = server.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
            server.communicate()
            self.fail('listener did not stop')
        self.assertEqual(server.returncode, 0, err)
        self.assertEqual(out + err, b'')

    def start(self, actor):
        server = subprocess.Popen(self.command(actor), stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
        self.addCleanup(self.stop, server)
        endpoint = self.folder / f'{actor}.sock'
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if server.poll() is not None:
                self.fail(server.communicate())
            connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            connection.settimeout(3)
            try:
                connection.connect(str(endpoint))
            except (FileNotFoundError, ConnectionRefusedError):
                connection.close()
                time.sleep(0.02)
                continue
            self.addCleanup(connection.close)
            reader = connection.makefile('rb')
            self.addCleanup(reader.close)
            self.assertEqual(stat.S_IMODE(endpoint.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(self.database.stat().st_mode), 0o600)

            def request(body):
                connection.sendall(frame(actor, body))
                line = reader.readline()
                self.assertTrue(line.startswith(b'OK ') and line.endswith(b'\n'), line)
                return unhexlify(line[3:-1])

            self.assertEqual(request(STATE)[:4], w.tag(w.STATE))
            return server, connection, reader, request
        self.fail('listener did not become ready')

    def test_two_listeners_restart_and_reconnect(self):
        first, _, _, ada = self.start(101)
        second, _, _, bo = self.start(202)
        message = send(101, 202, 'Ada to Bo', 311)
        ack = ada(message)
        self.assertEqual(ack[:4], w.tag(w.SENT))
        self.assertIn(w.string('Ada to Bo'), bo(history(202, 101)))
        self.assertEqual(bo(STATE)[-4:], w.ints(1))
        self.assertEqual(bo(send(202, 101, 'Bo to Ada', 311))[:4], w.tag(w.SENT))
        self.assertIn(w.string('Bo to Ada'), ada(history(101, 202)))
        self.stop(first)
        self.stop(second, signal.SIGINT)
        self.assertFalse(list(self.folder.glob('*.sock')))
        _, _, _, restarted = self.start(101)
        self.assertEqual(restarted(message), ack)
        messages = restarted(history(101, 202))
        self.assertEqual(messages.count(w.string('Ada to Bo')), 1)
        self.assertIn(w.string('Bo to Ada'), messages)

    def test_actor_and_frame_bounds(self):
        _, connection, reader, ada = self.start(101)
        other = frame(202, send(202, 101, 'Wrong actor', 7))
        connection.sendall(other + b'x' * (MAX_LINE * 2 + 1) + b'\n101 ff!\n')
        self.assertEqual(reader.readline(), b'ERR ACTOR\n')
        self.assertEqual(reader.readline(), b'ERR SIZE\n')
        self.assertEqual(reader.readline(), b'ERR FORMAT\n')
        self.assertNotIn(w.string('Wrong actor'), ada(history(101, 202)))
        connection.sendall(frame(101, STATE)[:-1])
        connection.shutdown(socket.SHUT_WR)
        self.assertEqual(reader.readline(), b'ERR FORMAT\n')
        self.assertEqual(reader.readline(), b'')

    def test_cli_relay(self):
        self.start(101)
        _, _, _, bo = self.start(202)
        request = send(101, 202, 'Through the relay', 391)
        result = subprocess.run(self.command(101, 'bridge.py'),
                                input=frame(202, STATE) + frame(101, request) + frame(101, STATE),
                                capture_output=True, timeout=8, check=True)
        rejected, sent, state = result.stdout.splitlines()
        self.assertEqual(rejected, b'ERR ACTOR')
        self.assertTrue(sent.startswith(b'OK ' + hexlify(w.tag(w.SENT))))
        self.assertTrue(state.startswith(b'OK ' + hexlify(w.tag(w.STATE))))
        self.assertIn(w.string('Through the relay'), bo(history(202, 101)))

    def test_existing_and_replaced_paths_survive(self):
        path = self.folder / '101.sock'
        path.write_text('keep', encoding='utf-8')
        failed = subprocess.run(self.command(101), capture_output=True, timeout=5)
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(path.read_text(encoding='utf-8'), 'keep')
        server, _, _, bo = self.start(202)
        endpoint = self.folder / '202.sock'
        failed = subprocess.run(self.command(202), capture_output=True, timeout=5)
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(bo(STATE)[:4], w.tag(w.STATE))
        endpoint.rename(self.folder / 'moved.sock')
        endpoint.write_text('replacement', encoding='utf-8')
        self.stop(server)
        self.assertEqual(endpoint.read_text(encoding='utf-8'), 'replacement')

    def test_insecure_or_linked_database_rejected(self):
        self.database.touch(mode=0o600)
        self.database.chmod(0o644)
        failed = subprocess.run(self.command(101), capture_output=True, timeout=5)
        self.assertNotEqual(failed.returncode, 0)
        self.database.chmod(0o600)
        target = self.database.rename(self.folder / 'original')
        self.database.symlink_to(target)
        failed = subprocess.run(self.command(101), capture_output=True, timeout=5)
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(target.read_bytes(), b'')
        self.assertFalse(list(self.folder.glob('*.sock')))


if __name__ == '__main__':
    unittest.main()
