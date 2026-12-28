"""Exercise Desktop's local sockets, client encryption, TLS and PostgreSQL together.

Media samples are opaque synthetic bytes. These checks do not access hardware.
"""
import asyncio
from base64 import b64decode, b64encode
import json
import os
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from nacl.signing import SigningKey

from client_keys import IdentityError
from desktop import Controller
from hub import Hub
from pg_test import new_state
import secure_direct
from signin import Connection
import wire as w


def encode(data):
    return b64encode(data).decode('ascii')


def payload(**fields):
    return json.dumps(fields, separators=(',', ':')).encode() + b'\n'


async def exchange(path, data):
    reader, writer = await asyncio.open_unix_connection(path, limit=7 * 1024 * 1024)
    try:
        writer.write(data)
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), 20)
        if not line.endswith(b'\n'):
            raise AssertionError('Controller closed before replying')
        return line[:-1]
    finally:
        writer.close()
        await writer.wait_closed()


async def ui(client, op, **fields):
    return json.loads(await exchange(client.login, payload(op=op, **fields)))


async def space(client, action, **fields):
    return await ui(client, 'spaces', command=json.dumps(dict(action=action, **fields)))


async def rpc(client, actor, request):
    data = f'{actor} {request.hex()}\n'.encode()
    return await exchange(client.endpoint, data)


class EncryptedDesktopTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = new_state(self)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        environment = patch.dict(os.environ, XDG_DATA_HOME=str(self.folder))
        environment.start()
        self.addCleanup(environment.stop)
        self.hub = Hub(self.root)
        self.server = await self.hub.start(0)
        self.addAsyncCleanup(self.stop)
        self.logins = {}
        self.alice, self.brian = await self.pair('alice', 'brian')

    async def stop(self):
        self.server.close()
        self.hub.disconnect()
        await self.server.wait_closed()

    async def device(self):
        folder = self.folder / uuid4().hex[:8]
        folder.mkdir(mode=0o700)
        port = self.server.sockets[0].getsockname()[1]
        device = Controller(Connection(self.root / 'server.pem', port), folder)
        await device.start()
        self.addAsyncCleanup(device.close)
        return device

    async def pair(self, first, second):
        left, right = await self.device(), await self.device()
        one, two = self.hub.accounts.new_pair()
        for name in (first, second):
            self.logins[name] = dict(username=name, password=secrets.token_urlsafe(24))
        start = await ui(left, 'register', invite=one, **self.logins[first])
        self.assertEqual(start['status'], 'waiting')
        result = await ui(right, 'register', invite=two, **self.logins[second])
        self.assertEqual(result['actor'], 202)
        self.assertEqual((await ui(left, 'poll'))['actor'], 101)
        return left, right

    async def test_direct_encryption_retry_fingerprints_and_sign_in(self):
        alice, brian = self.alice, self.brian
        fingerprints = await space(alice, 'identities')
        self.assertEqual(fingerprints, await space(brian, 'identities'))
        self.assertEqual(set(fingerprints['fingerprints']), {'alice', 'brian'})
        self.assertEqual(len(set(fingerprints['fingerprints'].values())), 2)

        text = 'Private message at the signed 64-bit boundary 🌿'
        request = (w.tag(w.SEND) + w.ints(128 | 32) + w.input_peer(101, 202)
                   + w.string(text) + w.long(-(1 << 63)))
        raw = await alice.connection.request('rpc', body=request.hex())
        self.assertEqual(raw['reply'], 'ERR REQUEST')
        ack = await rpc(alice, 101, request)
        self.assertTrue(ack.startswith(b'OK ' + w.tag(w.SENT).hex().encode()))
        self.assertEqual(await rpc(alice, 101, request), ack)
        with self.hub.accounts._db() as db:
            rows = db.execute('SELECT rid,body FROM messages').fetchall()
        self.assertEqual(len(rows), 1)
        rid, ciphertext = rows[0]
        self.assertEqual(rid, -(1 << 63))
        self.assertNotIn(text.encode(), b64decode(w.envelope(ciphertext)))

        history = (w.tag(w.GET_HISTORY) + w.input_peer(202, 101)
                   + w.ints(0, 0, 0, 30, 0, 0) + w.long(0))
        result = await brian.connection.request('rpc', body=history.hex())
        data = bytes.fromhex(result['reply'][3:])
        self.assertIn(w.string(ciphertext), data)
        self.assertNotIn(w.string(text), data)
        # A changed signature must fail even on a client's first history read.
        signature = bytearray(b64decode(w.envelope(ciphertext)))
        signature[0] ^= 1
        changed = data.replace(w.string(ciphertext), w.string(w.ENVELOPE_PREFIX + encode(signature)))
        with self.assertRaises(IdentityError):
            secure_direct.incoming('OK ' + changed.hex(), 202, brian.connection.keys)
        for client in (brian, await self.device()):
            if client is not brian:
                signed_in = await ui(client, 'login', **self.logins['brian'])
                self.assertEqual(signed_in['status'], 'ready')
            reply = await rpc(client, 202, history)
            self.assertIn(w.string(text), bytes.fromhex(reply[3:].decode()))
            self.assertEqual(await space(client, 'identities'), fingerprints)
        # New windows must respect the original contact pin before fetching a profile.
        new_key = bytes(SigningKey.generate().verify_key).hex()
        with patch.object(self.hub.accounts, 'identity', side_effect=lambda name:
                          new_key if name == 'alice' else brian.connection.keys.public):
            rejected = await ui(await self.device(), 'login', **self.logins['brian'])
        self.assertEqual(rejected, {'status': 'error', 'code': 'keys'})

    async def join(self, user, room):
        invite = await space(self.alice, 'invite', id=room)
        self.assertEqual(await space(user, 'join', **invite), {'id': room})
        self.assertEqual(await space(user, 'join', **invite), {'error': 'invalid_invite'})

    async def room(self, kind, *members):
        options = dict(nonce=str(uuid4()), kind=kind, title='Test conversation')
        created = await space(self.alice, 'create', **options)
        self.assertEqual(await space(self.alice, 'create', **options), created)
        for member in members:
            await self.join(member, created['id'])
        return created['id']

    async def stream(self, client, op):
        reader, writer = await asyncio.open_unix_connection(client.login, limit=131072)

        async def close():
            writer.close()
            await writer.wait_closed()

        self.addAsyncCleanup(close)
        writer.write(payload(op=op))
        await writer.drain()
        return reader, writer

    async def test_group_photos_bookmarks_notifications_and_membership(self):
        alice, brian = self.alice, self.brian
        chris, _ = await self.pair('chris', 'dana')
        room = await self.room('group', brian)
        watch, _ = await self.stream(brian, 'space_watch')
        for _ in range(200):
            if 'brian' in self.hub._space_watchers:
                break
            await asyncio.sleep(.01)
        self.assertIn('brian', self.hub._space_watchers)
        image = b'\xff\xd8\xff' + secrets.token_bytes(524283) + b'\xff\xd9'
        text = 'Private photo caption'
        post = dict(id=room, nonce=str(uuid4()), text=text, image=encode(image))
        self.assertEqual(await space(alice, 'post', **post), {'confirm': ['alice', 'brian']})
        post['approved'] = ['alice', 'brian']
        result = await space(alice, 'post', **post)
        mid = result['id']
        self.assertEqual(await asyncio.wait_for(watch.readline(), 5), b'changed\n')
        self.assertEqual(await space(alice, 'post', **post), result)
        post['text'] = 'Changed'
        self.assertEqual(await space(alice, 'post', **post), {'error': 'conflict'})
        with self.hub.accounts._db() as db:
            body, photo = db.execute('SELECT body,image FROM space_posts WHERE id=%s',
                                     (mid,)).fetchone()
        self.assertNotIn(text.encode(), b64decode(body))
        self.assertNotIn(image, photo)
        self.assertEqual(photo[64:68], b'DCE1')
        self.assertEqual((await space(brian, 'list'))['spaces'][0]['unread'], 1)
        self.assertTrue((await space(brian, 'read', id=room, through=mid))['ok'])
        self.assertTrue((await space(brian, 'mute', id=room, muted=True))['ok'])
        listing = (await space(brian, 'list'))['spaces'][0]
        self.assertTrue(listing['muted'])
        self.assertEqual(listing['unread'], 0)
        for _ in range(2):
            saved = await space(brian, 'bookmark', id=room, post=mid, saved=True)
            self.assertTrue(saved['saved'])
        search = dict(id=room, saved=True, before=0)
        hit = await space(brian, 'search', query='CAPTION', **search)
        self.assertEqual([p['text'] for p in hit['posts']], [text])
        self.assertFalse((await space(brian, 'search', query='absent', **search))['posts'])
        photo = await space(brian, 'image', id=room, post=mid)
        self.assertTrue(b64decode(photo['image']) == image)

        await self.join(chris, room)
        history = await space(chris, 'history', id=room, before=0)
        self.assertIn('Unavailable', history['posts'][0]['text'])
        self.assertFalse(history['posts'][0]['image'])
        retry = await space(alice, 'post', id=room, nonce=str(uuid4()), text='Review roster')
        self.assertEqual(retry, {'confirm': ['alice', 'brian', 'chris']})
        self.assertEqual(await space(alice, 'identities', id=room),
                         await space(chris, 'identities', id=room))
        self.assertTrue((await space(alice, 'remove', id=room, username='brian'))['ok'])
        self.assertEqual(await space(brian, 'history', id=room, before=0), {'error': 'denied'})
        with self.hub.accounts._db() as db:
            self.assertFalse(db.execute('SELECT 1 FROM space_bookmarks').fetchone())

    async def test_unicode_search_saved_pages_and_prejoin_photo_privacy(self):
        alice, brian = self.alice, self.brian
        room = await self.room('group', brian)
        options = dict(id=room, approved=['alice', 'brian'])
        for invalid in (b'wrong format', b'\xff\xd8\xff' + bytes(524286)):
            reply = await space(alice, 'post', **options, nonce=str(uuid4()),
                                text='Bad attachment', image=encode(invalid))
            self.assertEqual(reply, {'error': 'invalid_image'})
        self.assertFalse((await space(brian, 'history', id=room, before=0))['posts'])

        photo = encode(b'\xff\xd8\xff' + secrets.token_bytes(64) + b'\xff\xd9')
        expected, saved = [], []
        for index in range(36):
            # Nonmatching rows force a second server page to fill a client page.
            match = index not in (7, 25)
            text = f'Straße 🌿 {index}' if match else f'Other {index}'
            result = await space(alice, 'post', **options, nonce=str(uuid4()),
                                 text=text, image=photo if index == 0 else '')
            mid = result['id']
            if match:
                expected.append(mid)
            if index != 3:
                bookmark = await space(brian, 'bookmark', id=room, post=mid, saved=True)
                self.assertTrue(bookmark['saved'])
                if match:
                    saved.append(mid)

        for only_saved, ids in ((False, expected), (True, saved)):
            search = dict(id=room, saved=only_saved, query='  STRASSE 🌿  ')
            latest = await space(brian, 'search', before=0, **search)
            self.assertTrue(latest['more'])
            self.assertEqual([row['id'] for row in latest['posts']], ids[-32:])
            older = await space(brian, 'search', before=latest['posts'][0]['id'], **search)
            self.assertFalse(older['more'])
            self.assertEqual([row['id'] for row in older['posts']], ids[:-32])
            self.assertTrue(older['posts'][0]['image'])
        self.assertEqual(await space(brian, 'image', id=room, post=expected[0]), {'image': photo})
        own = await space(alice, 'search', id=room, before=0, saved=True, query='STRASSE')
        self.assertFalse(own['posts'])

        chris, _ = await self.pair('chris', 'dana')
        await self.join(chris, room)
        fresh = await space(alice, 'post', id=room, approved=['alice', 'brian', 'chris'],
                            nonce=str(uuid4()), text='Straße 🌿 for new members')
        visible = await space(chris, 'search', id=room, before=0, saved=False, query='strasse')
        self.assertEqual([row['id'] for row in visible['posts']], [fresh['id']])
        self.assertFalse(visible['more'])
        self.assertEqual(await space(chris, 'image', id=room, post=expected[0]),
                         {'error': 'not_found'})

    async def voice(self, client):
        channel = await self.stream(client, 'voice')
        await self.event(channel, 'ready')
        return channel

    async def action(self, channel, action, **fields):
        _, writer = channel
        writer.write(payload(action=action, **fields))
        await writer.drain()

    async def event(self, channel, event, **expected):
        reader, _ = channel
        received = json.loads(await asyncio.wait_for(reader.readline(), 8))
        self.assertEqual(received['event'], event)
        for key, value in expected.items():
            self.assertEqual(received[key], value)
        return received

    async def dial(self, caller, *others, room=0, video=True):
        await self.action(caller, 'dial', space=room, video=video)
        ringing = await self.event(caller, 'ringing', space=room, video=video)
        call = ringing['id']
        for peer in others:
            await self.event(peer, 'incoming', id=call, space=room, video=video)
        await self.action(others[0], 'accept', id=call)
        for peer in (caller, others[0]):
            await self.event(peer, 'connected', id=call, members=['alice', 'brian'])
        return call

    async def test_channel_permissions_and_direct_video(self):
        room = await self.room('channel', self.brian)
        options = dict(id=room, approved=['alice', 'brian'], text='Announcement')
        denied = await space(self.brian, 'post', nonce=str(uuid4()), **options)
        self.assertEqual(denied, {'error': 'read_only'})
        self.assertIn('id', await space(self.alice, 'post', nonce=str(uuid4()), **options))
        history = await space(self.brian, 'history', id=room, before=0)
        self.assertEqual(history['posts'][0]['text'], options['text'])
        a, b = await self.voice(self.alice), await self.voice(self.brian)
        await self.action(a, 'dial', space=room, video=True)
        await self.event(a, 'error', reason='not_group')
        call = await self.dial(a, b)
        video = encode(secrets.token_bytes(65536))
        audio = encode(secrets.token_bytes(1275))
        # Observe the actual media at the relay before the receiver opens it.
        active = self.hub.calls.active['alice']
        with patch.object(active, 'broadcast', wraps=active.broadcast) as relay:
            await self.action(a, 'video', id=call, data=video)
            await self.event(b, 'video', id=call, data=video, sender='alice')
            await self.action(b, 'audio', id=call, data=audio)
            await self.event(a, 'audio', id=call, data=audio, sender='brian')
        self.assertEqual(relay.call_count, 2)
        for observed, original in zip(relay.call_args_list, (video, audio)):
            _, kind, data = observed.args
            self.assertEqual(b64decode(data)[64:68], b'DCE1')
            self.assertNotEqual(data, original)
            # Replaying a valid packet must not produce a second sample.
            active.broadcast(*observed.args)
        for device in (a, b):
            await self.action(device, 'ping')
            await self.event(device, 'pong')
        await self.action(b, 'end', id=call)
        for device in (a, b):
            await self.event(device, 'ended', id=call)
        self.assertFalse(self.hub.calls.active)

    async def test_group_video_roster_pending_invite_and_voice_removal(self):
        chris, dana = await self.pair('chris', 'dana')
        room = await self.room('group', self.brian, chris, dana)
        a, b, c, d = [await self.voice(user) for user in (self.alice, self.brian, chris, dana)]
        call = await self.dial(a, b, c, d, room=room)
        await self.action(c, 'accept', id=call)
        for peer in (a, b, c):
            await self.event(peer, 'connected' if peer is c else 'roster', id=call,
                             members=['alice', 'brian', 'chris'])
        sample = encode(secrets.token_bytes(1024))
        await self.action(c, 'video', id=call, data=sample)
        for peer in (a, b):
            await self.event(peer, 'video', id=call, sender='chris', data=sample)
        await self.action(a, 'end', id=call)
        await self.event(a, 'ended', id=call)
        await self.event(d, 'ended', id=call, reason='cancelled')
        for peer in (b, c):
            await self.event(peer, 'roster', id=call, members=['brian', 'chris'])
        await self.action(b, 'audio', id=call, data=sample)
        await self.event(c, 'audio', id=call, sender='brian', data=sample)
        await self.action(c, 'end', id=call)
        for peer in (b, c):
            await self.event(peer, 'ended', id=call)
        call = await self.dial(a, b, c, d, room=room, video=False)
        await self.action(c, 'decline', id=call)
        await self.event(c, 'ended', reason='declined')
        self.assertTrue((await space(self.alice, 'remove', id=room, username='brian'))['ok'])
        for peer in (a, b, d):
            await self.event(peer, 'ended', id=call, reason='removed')
        self.assertFalse(self.hub.calls.groups)
        self.assertFalse(self.hub.calls.active)

    async def test_multidevice_decline_answer_and_revoke_active_call(self):
        other = await self.device()
        login = await ui(other, 'login', **self.logins['brian'])
        self.assertEqual(login['status'], 'ready')
        a, b, duplicate = [await self.voice(client) for client in (self.alice, self.brian, other)]
        await self.action(a, 'dial', space=0, video=False)
        first = (await self.event(a, 'ringing'))['id']
        for peer in (b, duplicate):
            await self.event(peer, 'incoming', id=first)
        await self.action(duplicate, 'decline', id=first)
        for peer in (a, b, duplicate):
            await self.event(peer, 'ended', id=first, reason='declined')

        call = await self.dial(a, b, duplicate)
        await self.event(duplicate, 'ended', id=call, reason='answered_elsewhere')
        sample = encode(secrets.token_bytes(64))
        await self.action(a, 'audio', id=call, data=sample)
        await self.event(b, 'audio', id=call, sender='alice', data=sample)
        await self.action(duplicate, 'ping')
        await self.event(duplicate, 'pong')
        revoke = await ui(await self.device(), 'logout_all', **self.logins['brian'])
        self.assertEqual(revoke, {'status': 'revoked'})
        await self.event(a, 'ended', id=call, reason='disconnected')
        for peer in (b, duplicate):
            await self.event(peer, 'error', reason='denied')
        self.assertFalse(self.hub.calls.active)
        self.assertNotIn('brian', self.hub.calls.devices)
        await self.action(a, 'dial', space=0, video=False)
        await self.event(a, 'error', reason='offline')


if __name__ == '__main__':
    unittest.main()
