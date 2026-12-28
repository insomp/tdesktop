import asyncio
from contextlib import asynccontextmanager
import json
import secrets
import ssl
import unittest
from unittest.mock import patch

from client_keys import ClientKeys
from hub import Hub, ensure_running, serve
from pg_test import new_state
import secure_direct
import wire as w


STATE = w.tag(w.GET_STATE)
PINNED = w.tag(w.GET_PINNED_DIALOGS) + w.ints(0)
CONTACTS = w.tag(w.GET_CONTACTS) + w.long(0)


def send(actor, text, rid=11):
    return (w.tag(w.SEND) + w.ints(128) + w.input_peer(actor, 303 - actor)
            + w.string(text) + w.long(rid))


def history(actor):
    return (w.tag(w.GET_HISTORY) + w.input_peer(actor, 303 - actor)
            + w.ints(0, 0, 0, 30, 0, 0) + w.long(0))


def sync(pts):
    return w.tag(w.DIFF) + w.ints(0, pts, 0, -1)


class HubTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = new_state(self)
        self.keys = {}
        self.context = ssl.create_default_context(cafile=self.root / 'server.pem')
        await self.start()
        self.addAsyncCleanup(self.stop)

    async def start(self):
        self.hub = Hub(self.root)
        self.server = await self.hub.start(0)
        host, self.port = self.server.sockets[0].getsockname()
        self.assertEqual(host, '127.0.0.1')

    async def stop(self):
        self.server.close()
        self.hub.disconnect()
        await self.server.wait_closed()

    @asynccontextmanager
    async def connect(self, context=None):
        reader, writer = await asyncio.wait_for(asyncio.open_connection(
            '127.0.0.1', self.port, ssl=context or self.context,
            server_hostname='127.0.0.1', limit=4 * 1024 * 1024), 10)
        try:
            self.assertEqual(writer.get_extra_info('ssl_object').version(), 'TLSv1.3')

            async def call(op, **fields):
                writer.write(json.dumps(dict(op=op, **fields)).encode() + b'\n')
                await asyncio.wait_for(writer.drain(), 5)
                line = await asyncio.wait_for(reader.readline(), 15)
                self.assertTrue(line.endswith(b'\n'))
                return json.loads(line)

            yield call
        finally:
            writer.close()
            await asyncio.wait_for(writer.wait_closed(), 5)

    async def register(self, call, invite, name, password=None):
        password = password or secrets.token_urlsafe(24)
        keys = await asyncio.to_thread(ClientKeys, 'hub-tests', name, password)
        result = await call('register', invite=invite, username=name,
                            password=password, public=keys.public)
        self.assertEqual(set(result), {'token', 'public'})
        self.assertEqual(result['public'], keys.public)
        self.keys[name] = keys
        return result['token']

    async def prepare(self, call, token, body):
        profile = await call('me', token=token)
        actor = profile['actor']
        keys = self.keys[profile['username']]
        keys.pin(profile['other'], profile['peer_key'])
        keys.peer = profile['other']
        return actor, keys, secure_direct.outgoing(body.hex(), actor, keys)

    async def rpc(self, call, token, body):
        actor, keys, packet = await self.prepare(call, token, body)
        result = await call('rpc', token=token, body=packet)
        self.assertEqual(set(result), {'reply'})
        reply = secure_direct.incoming(result['reply'], actor, keys)
        self.assertTrue(reply.startswith('OK '), reply)
        return bytes.fromhex(reply[3:])

    async def test_ensure_reuses_running_service_and_invitations(self):
        first, _ = self.hub.accounts.new_pair()
        certificate = (self.root / 'server.pem').read_bytes()
        with patch('hub.subprocess.Popen') as start:
            await asyncio.gather(*(asyncio.to_thread(ensure_running, self.root, self.port, 60)
                                   for _ in range(2)))
            start.assert_not_called()
        self.assertEqual(certificate, (self.root / 'server.pem').read_bytes())
        async with self.connect() as call:
            self.assertEqual(await call('status'), {'service': 'desktop-chat'})
            self.assertEqual(await call('status', token='unexpected'), {'error': 'format'})
            await self.register(call, first, 'new_member')

    async def test_ensure_preserves_incomplete_state(self):
        partial = self.root / 'partial'
        partial.mkdir(mode=0o700)
        marker = partial / 'server.pem'
        marker.write_bytes(b'original')
        with self.assertRaises(ValueError):
            await asyncio.to_thread(ensure_running, partial, self.port, 60)
        self.assertEqual(marker.read_bytes(), b'original')
        self.assertEqual(list(partial.iterdir()), [marker])
        for port, idle in ((0, 60), (65536, 60), (self.port, 59)):
            with self.assertRaises(ValueError):
                ensure_running(self.root, port, idle)

    async def test_idle_service_closes_listener(self):
        await self.stop()
        try:
            await asyncio.wait_for(serve(Hub(self.root), self.port, idle=.15), timeout=5)
            with self.assertRaises(ConnectionRefusedError):
                await asyncio.open_connection('127.0.0.1', self.port)
        finally:
            await self.start()

    async def test_untrusted_certificate(self):
        other = new_state(self)
        wrong = ssl.create_default_context(cafile=other / 'server.pem')
        loop = asyncio.get_running_loop()
        previous = loop.get_exception_handler()

        def handshake_error(loop, context):
            if (context.get('message') == 'Error on transport creation for incoming connection'
                    and isinstance(context.get('exception'), ConnectionResetError)):
                return
            if previous:
                previous(loop, context)
            else:
                loop.default_exception_handler(context)

        loop.set_exception_handler(handshake_error)
        self.addCleanup(loop.set_exception_handler, previous)
        with self.assertRaises(ssl.SSLCertVerificationError):
            async with self.connect(wrong):
                self.fail('Untrusted certificate accepted')
        async with self.connect() as call:
            self.assertEqual(await call('me', token='invalid'), {'error': 'denied'})

    async def test_fields_identity_and_waiting(self):
        a, b = self.hub.accounts.new_pair()
        async with self.connect() as call:
            first = await self.register(call, a, 'red_fox')
            self.assertEqual(await call('me', token=first),
                             {'actor': 101, 'username': 'red_fox', 'other': None, 'peer_key': None})
            self.assertEqual(await call('rpc', token=first, body=STATE.hex()), {'error': 'waiting'})
            denied = await call('register', invite=a, username='second',
                                password=secrets.token_urlsafe(24), public=secrets.token_hex(32))
            self.assertEqual(denied.get('error'), 'denied')
            partner = await self.register(call, b, 'blue_jay')
            _, _, wrong = await self.prepare(call, partner, send(202, 'wrong'))
            for fields in ({'actor': '202'}, {'pair': '1'}, {'username': 'blue_jay'},
                           {'actor': 202}, {'unexpected': []}):
                result = await call('rpc', token=first, body=wrong, **fields)
                self.assertEqual(result, {'error': 'format'})
            self.assertEqual(await call('rpc', token=first), {'error': 'format'})
            self.assertEqual(await call('me', token=first, body='unused'), {'error': 'format'})
            self.assertEqual(await call('rpc', token=first, body=wrong),
                             {'reply': 'ERR PEER'})
            self.assertEqual(await call('rpc', token=first, body='202 ' + STATE.hex()),
                             {'reply': 'ERR FORMAT'})
            state = await self.rpc(call, first, STATE)
            self.assertEqual(state[:8], w.tag(w.STATE) + w.ints(1))
            pinned = await self.rpc(call, first, PINNED)
            self.assertIn(w.tag(w.DIALOG) + w.ints(4) + w.peer(202) + w.ints(0), pinned)
            self.assertIn(w.string('Blue Jay') + w.string('blue_jay'), pinned)

    async def test_room_switch_retry_delivery_and_restart(self):
        a, b = self.hub.accounts.new_pair()
        c, d = self.hub.accounts.new_pair()
        request = send(101, 'Only for Blue')
        async with self.connect() as left, self.connect() as right:
            red = await self.register(left, a, 'red_fox')
            blue = await self.register(right, b, 'blue_jay')
            green = await self.register(left, c, 'green_owl')
            gold = await self.register(right, d, 'gold_bee')
            ack = await self.rpc(left, red, request)
            self.assertEqual(ack[:20], w.tag(w.SENT) + w.ints(2, 1, 2, 1))
            self.assertEqual(await self.rpc(left, red, request), ack)
            self.assertEqual((await self.rpc(left, green, history(101)))[8:12], w.ints(0))
            await self.rpc(left, green, send(101, 'Only for Gold'))
            for token, author, text, hidden in ((blue, 'red_fox', 'Only for Blue', 'Only for Gold'),
                                                (gold, 'green_owl', 'Only for Gold', 'Only for Blue')):
                contacts = await self.rpc(right, token, CONTACTS)
                self.assertIn(w.string(author), contacts)
                delta = await self.rpc(right, token, sync(1))
                self.assertEqual(delta[12:16], w.ints(1))
                self.assertIn(w.peer(101) + w.peer(101), delta)
                self.assertIn(w.string(text), delta)
                self.assertNotIn(w.string(hidden), delta)
            resolve = w.tag(w.RESOLVE_USERNAME) + w.ints(0) + w.string('gold_bee')
            self.assertEqual(await left('rpc', token=red, body=resolve.hex()), {'reply': 'ERR PEER'})
            read = w.tag(w.READ) + w.input_peer(202, 101) + w.ints(1)
            await self.rpc(right, blue, read)
            self.assertIn(w.tag(w.OUTBOX) + w.peer(202), await self.rpc(left, red, sync(2)))
            self.assertEqual((await self.rpc(left, green, sync(2)))[:4], w.tag(w.EMPTY))
        await self.stop()
        await self.start()
        async with self.connect() as call:
            self.assertEqual(await self.rpc(call, red, request), ack)
            for token, text, hidden in ((blue, 'Only for Blue', 'Only for Gold'),
                                        (gold, 'Only for Gold', 'Only for Blue')):
                messages = await self.rpc(call, token, history(202))
                self.assertEqual(messages[8:12], w.ints(1))
                self.assertIn(w.string(text), messages)
                self.assertNotIn(w.string(hidden), messages)

    async def test_wakeup_does_not_cross_pairs_or_revoked_sessions(self):
        a, b = self.hub.accounts.new_pair()
        c, d = self.hub.accounts.new_pair()
        async with self.connect() as call, self.connect() as listen:
            sender = await self.register(call, a, 'pair_one')
            receiver = await self.register(call, b, 'contact_one')
            outsider = await self.register(call, c, 'pair_two')
            await self.register(call, d, 'contact_two')
            waiting = asyncio.create_task(listen('watch', token=receiver))
            for _ in range(100):
                if self.hub._watchers:
                    break
                await asyncio.sleep(.02)
            self.assertTrue(self.hub._watchers)
            await self.rpc(call, outsider, send(101, 'Unrelated'))
            await asyncio.sleep(.1)
            self.assertFalse(waiting.done())
            self.assertEqual(await call('logout', token=receiver), {'ok': True})
            await self.rpc(call, sender, send(101, 'After logout'))
            self.assertEqual(await asyncio.wait_for(waiting, 2), {'error': 'denied'})
            self.assertFalse(self.hub._watchers)

    async def test_enforce_revocation_on_open_connections(self):
        a, b = self.hub.accounts.new_pair()
        password = secrets.token_urlsafe(24)
        async with self.connect() as first, self.connect() as second:
            one = await self.register(first, a, 'red_fox', password)
            partner = await self.register(second, b, 'blue_jay')
            login = dict(username='red_fox', password=password)
            two = (await second('login', **login))['token']
            await self.rpc(first, one, STATE)
            await self.rpc(second, two, STATE)
            self.assertEqual(await second('logout', token=one), {'ok': True})
            self.assertEqual(await first('rpc', token=one, body=STATE.hex()), {'error': 'denied'})
            three = (await first('login', **login))['token']
            _, _, packet = await self.prepare(first, three, send(101, 'revoked'))
            self.assertEqual(await first('logout_all', token=three), {'ok': True})
            for token in (two, three):
                self.assertEqual(await second('me', token=token), {'error': 'denied'})
                result = await second('rpc', token=token, body=packet)
                self.assertEqual(result, {'error': 'denied'})
            self.assertEqual((await self.rpc(second, partner, history(202)))[8:12], w.ints(0))


if __name__ == '__main__':
    unittest.main()
