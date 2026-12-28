"""Local group encryption, authenticated media packets and private search."""
from base64 import b64decode, b64encode
from collections import OrderedDict
from hashlib import sha256
import json
import re
from struct import pack

from client_keys import IdentityError, NAME


def _post_context(space, nonce, item):
    if not isinstance(nonce, str) or not re.fullmatch('[0-9a-f-]{36}', nonce):
        raise IdentityError('Invalid post identifier')
    return f'room:{space}:{nonce}:{item}'


class SecureSpaces:
    def __init__(self, connection):
        self.connection = connection
        self.keys = connection.keys
        self._sent = OrderedDict()
        self._photos = OrderedDict()
        self._approved = {}

    async def _request(self, action, **fields):
        command = json.dumps(dict(action=action, **fields), separators=(',', ':'))
        return await self.connection.request('spaces', command=command)

    async def members(self, space):
        data = await self._request('members', id=space)
        if 'error' in data:
            return data
        names, directory = data.get('members'), data.pop('keys', None)
        if (not isinstance(names, list) or not isinstance(directory, dict)
                or not 1 <= len(names) <= 256 or self.keys.username not in names
                or len(names) != len(directory) or any(not isinstance(n, str) for n in names)
                or set(names) != set(directory)):
            raise IdentityError('Unexpected member list')
        for name in names:
            self.keys.pin(name, directory[name])
        return data

    async def _post(self, space, args):
        nonce, text = args['nonce'], args['text']
        context = _post_context(space, nonce, 'text')
        if not isinstance(text, str) or len(text) > 4096 or '\x00' in text:
            return {'error': 'invalid'}
        image = b64decode(args.get('image', ''), validate=True)
        if image and (len(image) > 524288 or not image.startswith(b'\xff\xd8\xff')):
            return {'error': 'invalid_image'}
        if not text.strip() and not image:
            return {'error': 'invalid'}
        body = bytes([bool(image)]) + text.encode()
        signature = (space, sha256(body).digest(), sha256(image).digest())
        cached = self._sent.get(nonce)
        if cached:
            if cached[0] != signature:
                return {'error': 'conflict'}
            content, photo = cached[1:]
        else:
            roster = await self.members(space)
            if 'error' in roster:
                return roster
            names = roster['members']
            recipients = sorted(names)
            if len(names) > 1 and self._approved.get(space) != recipients:
                if args.get('approved') != recipients:
                    return {'confirm': recipients}
            self._approved[space] = recipients
            content = self.keys.seal(context, body, names)
            photo = self.keys.seal(_post_context(space, nonce, 'photo'), image, names) if image else ''
            self._sent[nonce] = (signature, content, photo)
            while len(self._sent) > 12:
                self._sent.popitem(last=False)
        result = await self._request('post', id=space, nonce=nonce, text=content, image=photo)
        if result.get('error') in ('conflict', 'denied'):
            self._sent.pop(nonce, None)
        return result

    def _decode(self, space, row):
        sender = row['sender']
        self.keys.pin(sender, row.pop('public'))
        nonce = row.pop('nonce')
        context = _post_context(space, nonce, 'text')
        try:
            body = self.keys.open(context, row['text'], sender)
            if not body or body[0] != int(row['image']):
                raise IdentityError('Attachment mismatch')
            row['text'] = body[1:].decode()
            if row['image']:
                self._photos[space, row['id']] = (sender, nonce)
                if len(self._photos) > 4096:
                    self._photos.popitem(last=False)
        except ValueError:
            row.update(text='[Unavailable or unauthenticated encrypted message]', image=False)

    async def _history(self, space, args):
        saved = args.get('saved', False)
        query = args.get('query', '')
        if type(saved) is not bool or not isinstance(query, str) or len(query) > 128:
            return {'error': 'invalid'}
        query = query.strip().casefold()
        cursor, matches = args['before'], []
        while True:
            page = (await self._request('search', id=space, before=cursor, saved=True) if saved
                    else await self._request('history', id=space, before=cursor))
            if 'error' in page:
                return page
            for row in reversed(page['posts']):
                if type(row['id']) is not int or row['id'] <= 0 or (cursor and row['id'] >= cursor):
                    raise ValueError('Invalid history cursor')
                cursor = row['id']
                self._decode(space, row)
                if not query or query in row['text'].casefold():
                    matches.append(row)
                    if len(matches) == 32:
                        more = page['more'] or cursor != page['posts'][0]['id']
                        return {'posts': matches[::-1], 'more': more}
            if not page['more'] or not page['posts']:
                return {'posts': matches[::-1], 'more': False}

    async def handle(self, args):
        action, space = args['action'], args.get('id', 0)
        if type(space) is not int or space < 0:
            return {'error': 'invalid'}
        if action == 'identities':
            if space:
                roster = await self.members(space)
                if 'error' in roster:
                    return roster
                names = roster['members']
            else:
                names = [self.keys.username, self.keys.peer]
            return {'fingerprints': self.keys.fingerprints(names)}
        if action == 'members':
            return await self.members(space)
        if action == 'post':
            return await self._post(space, args)
        if action in ('history', 'search'):
            return await self._history(space, args)
        if action == 'image':
            post = args['post']
            expected = self._photos.get((space, post))
            if not expected:
                return {'error': 'not_found'}
            reply = await self._request('image', id=space, post=post)
            if 'error' in reply:
                return reply
            if expected != (reply['sender'], reply['nonce']):
                raise IdentityError('Photo identity mismatch')
            self.keys.pin(reply['sender'], reply['public'])
            image = self.keys.open(_post_context(space, reply['nonce'], 'photo'),
                                   reply['image'], reply['sender'])
            if len(image) > 524288 or not image.startswith(b'\xff\xd8\xff'):
                return {'error': 'invalid_image'}
            return {'image': b64encode(image).decode('ascii')}
        if action not in ('list', 'create', 'join', 'leave', 'invite', 'remove',
                          'bookmark', 'mute', 'read') or set(args) & {'query', 'text', 'image'}:
            return {'error': 'invalid'}
        return await self._request(**args)


class CallMedia:
    def __init__(self, spaces):
        self.spaces = spaces
        self.keys = spaces.keys
        self.active = None
        self.participants = set()
        self.last = {}
        self.counter = 0
        self.pending = None

    async def outbound(self, frame):
        action = frame['action']
        if action == 'dial':
            self.pending = frame['space']
        if action in ('end', 'decline'):
            if self.active == frame['id']:
                self.active = None
            return frame
        if action not in ('audio', 'video'):
            return frame
        if self.active != frame['id']:
            return None
        self.counter += 1
        packet = pack('>Q', self.counter) + b64decode(frame['data'], validate=True)
        frame['data'] = self.keys.seal(self.context(action), packet, self.participants)
        return frame

    def context(self, kind):
        return f'call:{self.space}:{self.active}:{kind}'

    async def inbound(self, frame):
        kind = frame['event']
        if kind in ('incoming', 'ringing', 'connected', 'roster'):
            names, space = frame['members'], frame['space']
            if (not 2 <= len(names) <= 6 or len(names) != len(set(names))
                    or any(not NAME.fullmatch(n) for n in names)
                    or self.keys.username not in names):
                raise IdentityError('Unexpected participants')
            if kind == 'ringing' and self.pending != space:
                raise IdentityError('Call destination changed')
            if kind in ('incoming', 'ringing'):
                self.offer = (frame['id'], space)
                self.invited = set(names)
                self.last.clear()
                self.counter = 0
            if getattr(self, 'offer', None) != (frame['id'], space):
                raise IdentityError('Unknown call')
            if space:
                self.active = None
                roster = await self.spaces.members(space)
                if (roster.get('kind') != 'group' or not set(names) <= set(roster['members'])
                        or len(roster['members']) > 6):
                    raise IdentityError('Unknown group members')
                frame['title'] = roster['title']
            elif set(names) != {self.keys.username, self.keys.peer}:
                raise IdentityError('Call peer mismatch')
            if kind in ('incoming', 'ringing') and frame['caller'] not in names:
                raise IdentityError('Invalid caller')
            if kind in ('connected', 'roster'):
                if not set(names) <= self.invited or len(names) < 2:
                    raise IdentityError('Uninvited participant')
                self.participants = set(names)
                self.space, self.active = space, frame['id']
        elif kind == 'ended':
            if self.active == frame['id']:
                self.active = None
        elif kind in ('audio', 'video'):
            sender = frame['sender']
            if self.active != frame['id'] or sender not in self.participants or sender == self.keys.username:
                return None
            try:
                packet = self.keys.open(self.context(kind), frame['data'], sender)
            except IdentityError:
                # A queued frame may have been sent before this recipient joined.
                return None
            seq = int.from_bytes(packet[:8], 'big')
            if len(packet) < 8 or seq <= self.last.get((sender, kind), 0):
                return None
            self.last[sender, kind] = seq
            frame['data'] = b64encode(packet[8:]).decode('ascii')
        return frame
