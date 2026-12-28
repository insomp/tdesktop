import asyncio
from pathlib import Path
import secrets
import tempfile
import unittest
from unittest.mock import AsyncMock

import wire as w
from hub import Hub, initialize
from signin import Connection, Rejected, relay


class ClientTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        initialize(self.root)
        self.cert = self.root / 'server.pem'
        self.hub = Hub(self.root)
        self.server = await self.hub.start(0)
        self.port = self.server.sockets[0].getsockname()[1]
        self.addAsyncCleanup(self.stop)

    async def stop(self):
        self.hub.disconnect()
        self.server.close()
        await self.server.wait_closed()

    def connect(self):
        client = Connection(self.cert, self.port)
        self.addAsyncCleanup(client.finish)
        return client

    async def register(self):
        invites = self.hub.accounts.new_pair()
        self.password = secrets.token_urlsafe(24)
        clients = (self.connect(), self.connect())
        for client, invite, name in zip(clients, invites, ('east_lab', 'west_lab')):
            await client.request('register', username=name, invite=invite, password=self.password)
        return clients

    async def test_client_reconnect_and_revocation(self):
        first, second = await self.register()
        await first.close()
        self.assertEqual((await first.request('me'))['other'], 'west_lab')
        device = self.connect()
        await device.request('login', username='east_lab', password=self.password)
        await device.request('logout_all')
        with self.assertRaises(Rejected):
            await first.request('me')
        self.assertTrue(first.revoked.is_set())
        self.assertEqual((await second.request('me'))['other'], 'east_lab')
        await first.request('login', username='east_lab', password=self.password)
        self.assertFalse(first.revoked.is_set())
        await first.finish()
        with self.assertRaises(Rejected):
            await first.request('me')

    async def test_local_relay_pins_identity(self):
        first, _ = await self.register()
        endpoint = self.root / 'a.sock'
        server = await asyncio.start_unix_server(
            lambda r, w: relay(first, 101, r, w), path=endpoint)
        async with server:
            reader, writer = await asyncio.open_unix_connection(endpoint)
            try:
                frame = w.tag(w.GET_STATE).hex().encode() + b'\n'
                writer.write(b'202 ' + frame + b'101 ' + frame)
                await writer.drain()
                self.assertEqual(await reader.readline(), b'ERR ACTOR\n')
                self.assertTrue((await reader.readline()).startswith(
                    b'OK ' + w.tag(w.STATE).hex().encode()))
            finally:
                writer.close()
                await writer.wait_closed()

    async def test_unsupported_calls_do_not_queue_on_the_remote_connection(self):
        first, _ = await self.register()
        first.request = AsyncMock(wraps=first.request)
        endpoint = self.root / 'relay.sock'
        server = await asyncio.start_unix_server(
            lambda r, w: relay(first, 101, r, w), path=endpoint)
        async with server:
            reader, writer = await asyncio.open_unix_connection(endpoint)
            try:
                valid = w.tag(w.GET_STATE).hex().upper()
                writer.write(b'101 ffffffff\n' * 30 + b'101 ' + valid.encode() + b'\n')
                await writer.drain()
                for _ in range(30):
                    self.assertEqual(await reader.readline(), b'ERR REQUEST\n')
                self.assertTrue((await reader.readline()).startswith(b'OK '))
                first.request.assert_awaited_once_with('rpc', body=valid)
            finally:
                writer.close()
                await writer.wait_closed()

    async def test_reject_ssh_options_as_host(self):
        with self.assertRaises(ValueError):
            Connection(self.cert, self.port, ssh='-V')

    async def test_missing_account_database_does_not_reinitialize(self):
        (self.root / 'accounts.sqlite3').rename(self.root / 'saved.sqlite3')
        with self.assertRaises(ValueError):
            Hub(self.root)
        with self.assertRaises(FileExistsError):
            initialize(self.root)
        self.assertFalse((self.root / 'accounts.sqlite3').exists())
