import asyncio
from pg_test import new_state
import json
from pathlib import Path
import secrets
import secure_direct
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

from desktop import Controller, check_login_build, run_window
from hub import Hub
from signin import Connection
import wire as w


async def line(path, body):
    reader, writer = await asyncio.open_unix_connection(path)
    try:
        writer.write(body + b'\n')
        await writer.drain()
        result = await asyncio.wait_for(reader.readline(), 20)
        if not result.endswith(b'\n'):
            raise AssertionError('Missing response')
        return result[:-1]
    finally:
        writer.close()
        await writer.wait_closed()


class NativeSignInTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.root = new_state(self)
        self.hub = Hub(self.root)
        self.server = await self.hub.start(0)
        self.addAsyncCleanup(self.stop)
        self.cert = self.root / 'server.pem'
        self.port = self.server.sockets[0].getsockname()[1]
        self.one = self.controller('a')
        self.two = self.controller('b')
        await self.one.start()
        await self.two.start()
        self.credentials = dict(username='red_fox', password=secrets.token_urlsafe(24))

    def controller(self, name):
        folder = self.folder / name
        folder.mkdir(mode=0o700)
        return Controller(Connection(self.cert, self.port), folder)

    async def stop(self):
        await self.one.close()
        await self.two.close()
        self.server.close()
        self.hub.disconnect()
        await self.server.wait_closed()

    async def ui(self, controller, op, **fields):
        body = json.dumps(dict(op=op, **fields), separators=(',', ':')).encode()
        raw = await line(controller.login, body)
        data = json.loads(raw)
        self.assertFalse(set(data) - {'status', 'code', 'actor', 'username', 'other'})
        self.assertEqual(raw, json.dumps(data, separators=(',', ':')).encode())
        return data

    def sessions(self):
        with self.hub.accounts._db() as db:
            return db.execute('SELECT count(*) FROM sessions').fetchone()[0]

    async def pair(self):
        a, b = self.hub.accounts.new_pair()
        answer = await self.ui(self.one, 'register', invite=a, **self.credentials)
        self.assertEqual(answer, {'status': 'waiting', 'username': 'red_fox'})
        self.assertEqual(await self.ui(self.one, 'poll'), answer)
        self.assertFalse(self.one.endpoint.exists())
        answer = await self.ui(self.two, 'register', invite=b, username='blue_jay',
                               password=secrets.token_urlsafe(24))
        self.assertEqual(answer, dict(status='ready', actor=202, username='blue_jay', other='red_fox'))
        self.assertTrue(self.two.endpoint.is_socket())
        self.assertEqual(await self.ui(self.one, 'poll'),
                         dict(status='ready', actor=101, username='red_fox', other='blue_jay'))
        self.assertTrue(self.one.endpoint.is_socket())

    async def test_native_registration_to_message_relay(self):
        await self.pair()
        for path in (self.one.login, self.two.login, self.one.endpoint, self.two.endpoint):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        for op, fields in (('login', self.credentials), ('logout_all', self.credentials),
                           ('poll', {}), ('cancel', {})):
            self.assertEqual(await self.ui(self.one, op, **fields), dict(status='error', code='denied'))
        request = w.tag(w.SEND) + w.ints(128) + w.input_peer(101, 202) + w.string('Hello') + w.long(9)
        frame = request.hex().encode()
        self.assertEqual(await line(self.one.endpoint, b'202 ' + frame), b'ERR ACTOR')
        ack = await line(self.one.endpoint, b'101 ' + frame)
        self.assertTrue(ack.startswith(b'OK ' + w.tag(w.SENT).hex().encode()))
        difference = w.tag(w.DIFF) + w.ints(0, 1, 0, -1)
        response = await line(self.two.endpoint, b'202 ' + difference.hex().encode())
        self.assertIn(w.string('Hello'), bytes.fromhex(response[3:].decode()))
        self.assertEqual(self.sessions(), 2)
        await self.one.close()
        self.assertEqual(self.sessions(), 1)
        await self.two.close()
        self.assertEqual(self.sessions(), 0)

    async def test_live_notification_and_replay(self):
        self.assertEqual(await self.ui(self.one, 'watch'), dict(status='error', code='denied'))
        await self.pair()
        reader, writer = await asyncio.open_unix_connection(self.two.login)
        try:
            writer.write(b'{"op":"watch"}\n')
            await writer.drain()
            for _ in range(100):
                if self.hub._watchers:
                    break
                await asyncio.sleep(.03)
            self.assertTrue(self.hub._watchers)
            body = w.tag(w.SEND) + w.ints(0) + w.input_peer(101, 202) + w.string('Live') + w.long(9)
            await line(self.one.endpoint, b'101 ' + body.hex().encode())
            self.assertEqual(await asyncio.wait_for(reader.readline(), 2), b'changed\n')
            diff = w.tag(w.DIFF) + w.ints(0, 1, 0, -1)
            answer = await line(self.two.endpoint, b'202 ' + diff.hex().encode())
            self.assertIn(w.string('Live'), bytes.fromhex(answer[3:].decode()))
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_message_quota_keeps_retries_idempotent(self):
        await self.pair()
        async def send(n):
            body = w.tag(w.SEND) + w.ints(0) + w.input_peer(101, 202) + w.string('Rate') + w.long(n)
            encoded = secure_direct.outgoing(body.hex(), 101, self.one.connection.keys)
            return (await self.one.connection.request('rpc', body=encoded))['reply']
        first = await send(1)
        self.assertTrue(first.startswith('OK '))
        for n in range(2, 61):
            self.assertTrue((await send(n)).startswith('OK '))
        self.assertEqual(await send(61), 'ERR PEER')
        self.assertEqual(await send(1), first)

    async def test_cancel_login_expiration_and_sign_out_everywhere(self):
        invite, _ = self.hub.accounts.new_pair()
        await self.ui(self.one, 'register', invite=invite, **self.credentials)
        self.assertEqual(await self.ui(self.one, 'cancel'), {'status': 'cancelled'})
        self.assertEqual(self.sessions(), 0)
        bad = await self.ui(self.one, 'login', username='red_fox', password=secrets.token_urlsafe(24))
        self.assertEqual(bad, dict(status='error', code='denied'))
        again = await self.ui(self.one, 'login', **self.credentials)
        self.assertEqual(again, dict(status='waiting', username='red_fox'))
        self.assertEqual(await self.ui(self.two, 'logout_all', **self.credentials), {'status': 'revoked'})
        self.assertEqual(await self.ui(self.one, 'poll'), dict(status='error', code='expired'))
        self.assertFalse(self.one.endpoint.exists())
        self.assertEqual(self.sessions(), 0)

    async def test_revoke_active_window(self):
        await self.pair()
        watcher = asyncio.create_task(self.one.watch())
        device = self.controller('c')
        await device.start()
        self.addAsyncCleanup(device.close)
        self.assertEqual(await self.ui(device, 'logout_all', **self.credentials), {'status': 'revoked'})
        reader, writer = await asyncio.open_unix_connection(self.one.endpoint)
        try:
            writer.write(b'101 ' + w.tag(w.GET_STATE).hex().encode() + b'\n')
            await writer.drain()
            self.assertEqual(await asyncio.wait_for(reader.readline(), 5), b'')
            await asyncio.wait_for(watcher, 5)
        finally:
            writer.close()
            await writer.wait_closed()
        self.assertEqual(self.sessions(), 1)

    async def test_invalid_inputs_and_unavailable(self):
        for body in (b'[]', b'{', b'\xff', b'{"op":"cancel","op":"poll"}',
                     b'{"op":"login"}', b'{"op":"poll","actor":101}', b'X' * 4100):
            answer = await line(self.one.login, body)
            self.assertEqual(json.loads(answer), dict(status='error', code='invalid'))
        for override in ({'username': 'ab'}, {'password': 'x' * 14}, {'password': 'x' * 129},
                         {'invite': 'wrong'}, {'password': None}, {'token': 'injected'}):
            answer = await self.ui(self.one, 'login', **(self.credentials | override))
            self.assertEqual(answer, dict(status='error', code='invalid'))
        invalid = await self.ui(self.one, 'register', invite='bad', **self.credentials)
        self.assertEqual(invalid, dict(status='error', code='invalid'))
        self.server.close()
        await self.server.wait_closed()
        result = await self.ui(self.one, 'login', **self.credentials)
        self.assertEqual(result, dict(status='error', code='unavailable'))

    async def test_legacy_build_rejected_and_environment_is_unbound(self):
        binary = self.folder / 'binary-marker-fixture'
        binary.write_bytes(b'TDESKTOP_LAB_ACTOR TDESKTOP_LAB_BRIDGE TDESKTOP_LAB_DB')
        binary.chmod(0o700)
        with self.assertRaises(ValueError):
            check_login_build(binary)
        binary.write_bytes(binary.read_bytes() + b' TDESKTOP_LAB_LOGIN')
        check_login_build(binary)
        process = AsyncMock()
        process.wait.return_value = process.returncode = 0
        with patch('desktop.asyncio.create_subprocess_exec', return_value=process) as launch:
            await run_window(binary, self.one, self.one.login.parent)
        self.assertEqual(launch.call_args.args, (str(binary),))
        env = launch.call_args.kwargs['env']
        self.assertNotIn('TDESKTOP_LAB_ACTOR', env)
        self.assertEqual(env['TDESKTOP_LAB_LOGIN'], str(self.one.login))
        self.assertEqual(env['TDESKTOP_LAB_SOCKET'], str(self.one.endpoint))
        self.assertEqual(env['TMPDIR'], str(self.one.login.parent))
        self.assertFalse(self.one.endpoint.exists())


if __name__ == '__main__':
    unittest.main()
