"""Exercise encrypted delivery through the authenticated client and PostgreSQL."""
import asyncio
import secrets
import unittest
from unittest.mock import patch

from hub import Hub
from pg_test import new_state
import secure_direct
from signin import Connection
from test_hub import history, send, sync
import wire as w


class DropReplyHub(Hub):
    def __init__(self, root):
        super().__init__(root)
        self.drop_next = False
        self.dropped = None
        self.packets = []

    async def request(self, data, room):
        body = data.get('body')
        if body is not None:
            self.packets.append(body)
        answer = await super().request(data, room)
        if body is not None and self.drop_next:
            self.drop_next = False
            self.dropped = answer
            self.disconnect()
        return answer


class DeliveryTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = new_state(self)
        await self.start(0)
        self.addAsyncCleanup(self.stop)
        cert = self.root / 'server.pem'
        self.sender = Connection(cert, self.port)
        self.reader = Connection(cert, self.port)
        invites = self.hub.accounts.new_pair()
        for client, invite, name in zip((self.sender, self.reader), invites, ('north', 'south')):
            self.addAsyncCleanup(client.finish)
            await client.request('register', invite=invite, username=name,
                                 password=secrets.token_urlsafe(24))
        for client, actor in ((self.sender, 101), (self.reader, 202)):
            self.assertEqual((await client.request('me'))['actor'], actor)

    async def start(self, port):
        self.hub = DropReplyHub(self.root)
        self.server = await self.hub.start(port)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self):
        self.server.close()
        self.hub.disconnect()
        await self.server.wait_closed()

    async def restart(self):
        await self.sender.close()
        await self.reader.close()
        await self.stop()
        await self.start(self.port)

    async def rpc(self, client, body):
        actor = 101 if client is self.sender else 202
        packet = secure_direct.outgoing(body.hex(), actor, client.keys)
        result = await client.request('rpc', body=packet)
        reply = secure_direct.incoming(result['reply'], actor, client.keys)
        self.assertTrue(reply.startswith('OK '), reply)
        return bytes.fromhex(reply[3:])

    async def test_lost_acknowledgement_returns_original_message(self):
        await self.reader.close()
        self.hub.drop_next = True
        body = send(101, 'One message', rid=1234567890123)
        ack = await self.rpc(self.sender, body)
        self.assertEqual(ack[:20], w.tag(w.SENT) + w.ints(2, 1, 2, 1))
        packet = secure_direct.outgoing(body.hex(), 101, self.sender.keys)
        self.assertNotEqual(packet, body.hex())
        self.assertEqual(self.hub.packets, [packet, packet])
        self.assertEqual(self.hub.dropped, {'reply': 'OK ' + ack.hex()})
        messages = await self.rpc(self.reader, history(202))
        self.assertEqual(messages[:12], w.tag(w.HISTORY) + w.tag(w.VECTOR) + w.ints(1))
        self.assertEqual(messages.count(w.string('One message')), 1)
        delta = await self.rpc(self.reader, sync(1))
        self.assertEqual(delta[12:16], w.ints(1))
        self.assertEqual(delta[-4:], w.ints(1))

    async def test_offline_delivery_and_receipt_survive_restarts(self):
        await self.rpc(self.sender, send(101, 'Online', rid=7))
        first = await self.rpc(self.reader, sync(1))
        self.assertIn(w.string('Online'), first)
        self.assertEqual(first[-24:-16], w.tag(w.STATE) + w.ints(2))
        await self.reader.close()
        ack = await self.rpc(self.sender, send(101, 'While offline', rid=8))
        self.assertEqual(ack[:20], w.tag(w.SENT) + w.ints(2, 2, 3, 1))
        await self.restart()
        delta = await self.rpc(self.reader, sync(2))
        self.assertEqual(delta[12:16], w.ints(1))
        self.assertNotIn(w.string('Online'), delta)
        self.assertIn(w.string('While offline'), delta)
        self.assertEqual(delta[-24:-16], w.tag(w.STATE) + w.ints(3))
        self.assertEqual(delta[-4:], w.ints(2))
        read = w.tag(w.READ) + w.input_peer(202, 101) + w.ints(2)
        self.assertEqual(await self.rpc(self.reader, read), w.tag(w.AFFECTED) + w.ints(4, 1))
        await self.restart()
        receipt = await self.rpc(self.sender, sync(3))
        self.assertIn(w.tag(w.OUTBOX) + w.peer(202) + w.ints(2, 4, 1), receipt)
        self.assertEqual((await self.rpc(self.sender, sync(4)))[:4], w.tag(w.EMPTY))
        self.assertEqual((await self.rpc(self.reader, w.tag(w.GET_STATE)))[-4:], w.ints(0))

    async def test_no_retry_on_rejection_or_other_method(self):
        wrong = secure_direct.outgoing(send(202, 'Wrong peer').hex(), 202, self.reader.keys)
        result = await self.sender.request('rpc', body=wrong)
        self.assertEqual(result, {'reply': 'ERR PEER'})
        with self.assertRaises(ConnectionError):
            await self.sender.request('rpc', body=wrong, extra='invalid')
        self.hub.drop_next = True
        state = w.tag(w.GET_STATE).hex()
        with self.assertRaises(ConnectionError):
            await self.sender.request('rpc', body=state)
        self.assertEqual(self.hub.packets, [wrong, wrong, state])

    async def test_stalled_attempts_share_one_deadline(self):
        async def stall(request):
            await asyncio.Future()

        packet = secure_direct.outgoing(send(101, 'Stalled').hex(), 101, self.sender.keys)
        with patch.object(self.sender, '_exchange', side_effect=stall) as exchange:
            start = asyncio.get_running_loop().time()
            with self.assertRaises(asyncio.TimeoutError):
                await self.sender.request('rpc', body=packet)
            self.assertLess(asyncio.get_running_loop().time() - start, 2.5)
            self.assertEqual(exchange.await_count, 2)
        self.assertEqual((await self.sender.request('me'))['actor'], 101)
