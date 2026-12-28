"""In-memory call signalling and opaque media relay for pairs and private groups."""
import asyncio
from collections import deque
import json
import re
import secrets
from time import monotonic

from accounts import AccountError


FRAME_LIMIT = 131072
MEDIA_LIMITS = {'audio': 8192, 'video': 122880}
VIDEO_INTERVAL = 1 / 12
RING_TIMEOUT = 30
IDLE_TIMEOUT = 45
CHECK_INTERVAL = 5
FIELDS = {
    'dial': {'space', 'video'},
    'accept': {'id'},
    'decline': {'id'},
    'end': {'id'},
    'audio': {'id', 'data'},
    'video': {'id', 'data'},
    'ping': set(),
}


def _encode(event, **fields):
    return json.dumps(dict(event=event, **fields), separators=(',', ':')).encode() + b'\n'


def _unique(items):
    fields = dict(items)
    if len(fields) != len(items):
        raise ValueError()
    return fields


def _parse(line):
    fields = json.loads(line.decode('utf-8'), object_pairs_hook=_unique)
    if not isinstance(fields, dict):
        raise ValueError()
    action = fields.pop('action', None)
    if type(action) is not str or action not in FIELDS or fields.keys() != FIELDS[action]:
        raise ValueError()
    if action == 'dial' and (type(fields['video']) is not bool
                             or type(fields['space']) is not int
                             or not 0 <= fields['space'] < 1 << 63):
        raise ValueError()
    if 'id' in fields and (type(fields['id']) is not str
                           or not re.fullmatch('[0-9a-f]{32}', fields['id'])):
        raise ValueError()
    if action in MEDIA_LIMITS:
        data = fields['data']
        if (type(data) is not str or not 4 <= len(data) <= MEDIA_LIMITS[action]
                or len(data) % 4 or not re.fullmatch('[A-Za-z0-9+/]+={0,2}', data)):
            raise ValueError()
    return action, fields


async def _write(writer, data):
    writer.write(data)
    await asyncio.wait_for(writer.drain(), 1)


class _Device:
    def __init__(self, user, token):
        self.user = user
        self.name = user.username
        self.token = token
        self.last_seen = monotonic()
        self.control = deque()
        self.audio = deque(maxlen=40)
        self.video = {}
        self.camera = None
        self.timer = None
        self.next_frame = 0
        self.pending = asyncio.Event()
        self.stopped = False
        self.packet_times = deque()
        self.video_times = deque()
        self.control_times = deque()

    def clear_media(self):
        self.audio.clear()
        self.video.clear()
        self.camera = None
        if self.timer:
            self.timer.cancel()
            self.timer = None

    def stop(self, reason=None):
        if self.stopped:
            return
        self.stopped = True
        self.control.clear()
        self.clear_media()
        if reason:
            self.control.append(_encode('error', reason=reason))
        self.pending.set()

    def emit(self, event, **fields):
        if self.stopped:
            return
        if len(self.control) >= 24:
            self.stop('limit')
            return
        if event in ('ended', 'roster', 'connected'):
            self.clear_media()
        self.control.append(_encode(event, **fields))
        self.pending.set()

    def media(self, kind, sender, packet):
        if self.stopped:
            return
        if kind == 'audio':
            self.audio.append((monotonic(), packet))
        else:
            self.video[sender] = packet
        self.pending.set()

    def allowed(self, action):
        now = monotonic()
        if action == 'audio':
            times, limit = self.packet_times, 75
        elif action == 'video':
            times, limit = self.video_times, 24
        else:
            times, limit = self.control_times, 20
        while times and times[0] <= now - 1:
            times.popleft()
        if len(times) >= limit:
            return False
        times.append(now)
        self.last_seen = now
        return True

    async def send(self, writer):
        writer.transport.set_write_buffer_limits(high=16384, low=4096)
        while True:
            await self.pending.wait()
            if self.control:
                await _write(writer, self.control.popleft())
            elif self.audio:
                stamp, data = self.audio.popleft()
                if monotonic() - stamp < 0.2:
                    await _write(writer, data)
                del data
            elif self.video:
                await _write(writer, self.video.pop(next(iter(self.video))))
            elif self.stopped:
                return
            else:
                self.pending.clear()


class _Call:
    def __init__(self, caller, ringing, space, title, video, expire):
        self.id = secrets.token_hex(16)
        self.space = space
        self.title = title
        self.video = video
        self.caller = caller.name
        self.joined = {caller.name: caller}
        self.ringing = ringing
        self.deadline = monotonic() + RING_TIMEOUT
        self.timer = asyncio.get_running_loop().call_later(RING_TIMEOUT, expire, self)

    def signal(self, device, event):
        names = self.joined.keys()
        if event in ('ringing', 'incoming'):
            names = names | self.ringing.keys()
        device.emit(event, id=self.id, space=self.space, video=self.video,
                    title=self.title, caller=self.caller, members=sorted(names))

    def answer(self, device):
        first = len(self.joined) == 1
        for other in self.ringing.pop(device.name) - {device}:
            other.emit('ended', id=self.id, reason='answered_elsewhere')
        self.joined[device.name] = device
        if not self.ringing:
            self.timer.cancel()
        for peer in self.joined.values():
            self.signal(peer, 'connected' if first or peer is device else 'roster')

    def broadcast(self, sender, kind, data):
        if sender.stopped or self.joined.get(sender.name) is not sender or len(self.joined) < 2:
            return
        packet = _encode(kind, id=self.id, sender=sender.name, data=data)
        for peer in self.joined.values():
            if peer is not sender:
                peer.media(kind, sender.name, packet)

    def flush_camera(self, device):
        device.timer = None
        data, device.camera = device.camera, None
        if data is not None:
            device.next_frame = monotonic() + VIDEO_INTERVAL
            self.broadcast(device, 'video', data)

    def camera_frame(self, device, data):
        device.camera = data
        if device.timer is None:
            delay = device.next_frame - monotonic()
            if delay <= 0:
                self.flush_camera(device)
            else:
                device.timer = asyncio.get_running_loop().call_later(delay, self.flush_camera, device)


class Calls:
    def __init__(self, accounts, activity):
        self.accounts = accounts
        self.activity = activity
        self.devices = {}
        self.active = {}
        self.groups = {}
        self.attempts = deque()

    def _release(self, call, name, reason):
        if self.active.get(name) is not call:
            return
        del self.active[name]
        device = call.joined.pop(name, None)
        if device:
            device.emit('ended', id=call.id, reason=reason)
        for other in call.ringing.pop(name, ()):
            other.emit('ended', id=call.id, reason=reason)

    def _end(self, call, reason):
        call.timer.cancel()
        if self.groups.get(call.space) is call:
            del self.groups[call.space]
        for name in call.joined.keys() | call.ringing.keys():
            self._release(call, name, reason)

    def _drop(self, call, names, reason):
        changed = not names.isdisjoint(call.joined)
        for name in names:
            self._release(call, name, reason)
        if call.caller not in call.joined:
            for invitee in tuple(call.ringing):
                self._release(call, invitee, 'cancelled')
        if not call.ringing:
            call.timer.cancel()
        if len(call.joined) < 2 and (changed or not call.ringing):
            self._end(call, reason)
        elif changed:
            for peer in call.joined.values():
                call.signal(peer, 'roster')

    def _expire(self, call):
        self._drop(call, set(call.ringing), 'timeout')

    def _group(self, space, member=None):
        try:
            with self.accounts._db() as db:
                db.execute("SET LOCAL lock_timeout = '100ms'")
                rows = db.execute("""
                    SELECT s.title,s.kind,m.username
                    FROM spaces s JOIN space_members m ON m.space=s.id
                    WHERE s.id=%s AND (%s::text IS NULL OR EXISTS (
                        SELECT 1 FROM space_members WHERE space=s.id AND username=%s))
                    LIMIT 7
                """, (space, member, member)).fetchall()
        except (AccountError, OSError):
            return '', set(), 'unavailable'
        if not rows or rows[0][1] != 'group':
            return '', set(), 'not_group'
        if not 2 <= len(rows) <= 6:
            return '', set(), 'group_size'
        return rows[0][0][:80], {row[2] for row in rows}, None

    def membership_changed(self, space):
        call = self.groups.get(space)
        if call is None:
            return
        title, members, error = self._group(space)
        if error:
            self._end(call, 'disconnected' if error == 'unavailable' else 'removed')
            return
        call.title = title
        removed = (call.joined.keys() | call.ringing.keys()) - members
        if removed:
            self._drop(call, removed, 'removed')

    def _remove(self, device):
        device.stop()
        group = self.devices.get(device.user.username)
        if not group or device not in group:
            return
        group.remove(device)
        if not group:
            del self.devices[device.user.username]
        call = self.active.get(device.name)
        if call is None:
            return
        if call.joined.get(device.name) is device:
            self._drop(call, {device.name}, 'disconnected')
        elif device in call.ringing.get(device.name, ()):
            call.ringing[device.name].remove(device)
            if not call.ringing[device.name]:
                self._drop(call, {device.name}, 'disconnected')

    def revoke(self, username, token=None):
        for device in tuple(self.devices.get(username, ())):
            if token is None or device.token == token:
                device.stop('denied')
                self._remove(device)

    def shutdown(self):
        for group in tuple(self.devices.values()):
            for device in tuple(group):
                self._remove(device)

    def _valid(self, device):
        try:
            if self.accounts.resolve(device.token) == device.user:
                return True
        except AccountError:
            pass
        except OSError:
            device.stop('unavailable')
            self._remove(device)
            return False
        device.stop('denied')
        self._remove(device)
        return False

    def _dial(self, caller, space, video):
        user = caller.user
        now = monotonic()
        while self.attempts and self.attempts[0][0] <= now - 60:
            self.attempts.popleft()
        if (len(self.attempts) >= 4096
                or sum(name == user.username for _, name in self.attempts) >= 10):
            caller.emit('error', reason='limit')
            return
        self.attempts.append((now, user.username))
        if caller.name in self.active:
            caller.emit('error', reason='busy')
            return
        if not self._valid(caller):
            return
        if space:
            title, members, error = self._group(space, caller.name)
            if error:
                caller.emit('error', reason=error)
                return
            if space in self.groups:
                caller.emit('error', reason='busy')
                return
        else:
            title, members = '', {caller.name, user.other}
        targets = members - {caller.name}
        peers = {}
        for name in targets - self.active.keys():
            devices = {d for d in self.devices.get(name, ())
                       if not d.stopped and (space or d.user.pair == user.pair)}
            if devices:
                peers[name] = devices
        if not peers:
            caller.emit('error', reason='busy' if targets & self.active.keys() else 'offline')
            return
        call = _Call(caller, peers, space, title, video, self._expire)
        if space:
            self.groups[space] = call
        self.active[caller.name] = call
        call.signal(caller, 'ringing')
        for name, devices in peers.items():
            self.active[name] = call
            for peer in devices:
                call.signal(peer, 'incoming')

    def _handle(self, device, action, fields):
        if action == 'ping':
            device.emit('pong')
            return
        if action == 'dial':
            self._dial(device, fields['space'], fields['video'])
            return
        call = self.active.get(device.name)
        if call is None or call.id != fields['id']:
            return
        if device in call.ringing.get(device.name, ()):
            if action == 'accept' and self._valid(device):
                if call.space:
                    self.membership_changed(call.space)
                if monotonic() >= call.deadline:
                    self._expire(call)
                elif device in call.ringing.get(device.name, ()):
                    call.answer(device)
            elif action == 'decline':
                self._drop(call, {device.name}, 'declined')
        elif call.joined.get(device.name) is device:
            if action == 'end':
                reason = 'ended' if len(call.joined) >= 2 else 'cancelled'
                self._drop(call, {device.name}, reason)
            elif len(call.joined) >= 2:
                if action == 'audio':
                    call.broadcast(device, action, fields['data'])
                elif action == 'video':
                    call.camera_frame(device, fields['data'])

    async def _receive(self, device, reader):
        buffer = bytearray()
        try:
            while not device.stopped:
                offset = len(buffer)
                chunk = await reader.read(FRAME_LIMIT - len(buffer))
                if not chunk:
                    return
                buffer.extend(chunk)
                del chunk
                while not device.stopped and (end := buffer.find(b'\n', offset)) >= 0:
                    action, fields = _parse(buffer[:end])
                    del buffer[:end + 1]
                    offset = 0
                    if not device.allowed(action):
                        device.stop('limit')
                        return
                    self._handle(device, action, fields)
                    del fields
                if len(buffer) >= FRAME_LIMIT:
                    device.stop('limit')
                    return
        except (ValueError, RecursionError):
            device.stop('invalid')

    async def _check(self, device):
        while not device.stopped:
            await asyncio.sleep(CHECK_INTERVAL)
            if monotonic() - device.last_seen >= IDLE_TIMEOUT:
                device.stop()
                return
            try:
                user = await asyncio.wait_for(
                    asyncio.to_thread(self.accounts.resolve, device.token), 3)
                if user != device.user:
                    raise AccountError()
            except AccountError:
                device.stop('denied')
                return
            except (asyncio.TimeoutError, OSError):
                device.stop('unavailable')
                return
            call = self.active.get(device.name)
            if call and call.space and device is next(iter(call.joined.values()), None):
                self.membership_changed(call.space)
            self.activity()

    async def serve(self, reader, writer, hello, *, first, size):
        if size > FRAME_LIMIT:
            await _write(writer, _encode('error', reason='limit'))
            return
        if (not first or set(hello) != {'op', 'token', 'e2ee'} or hello['op'] != 'voice'
                or hello['e2ee'] != '1' or not isinstance(hello['token'], str)):
            await _write(writer, _encode('error', reason='invalid'))
            return
        token = hello['token']
        try:
            user = self.accounts.resolve(token)
        except AccountError:
            await _write(writer, _encode('error', reason='denied'))
            return
        except OSError:
            await _write(writer, _encode('error', reason='unavailable'))
            return
        if not user.other:
            await _write(writer, _encode('error', reason='unavailable'))
            return
        group = self.devices.setdefault(user.username, set())
        if len(group) >= 8:
            await _write(writer, _encode('error', reason='limit'))
            return
        self.activity()
        device = _Device(user, token)
        group.add(device)
        device.emit('ready', peer=user.other)
        call = self.active.get(device.name)
        if call and device.name in call.ringing:
            if call.space:
                self.membership_changed(call.space)
            if monotonic() >= call.deadline:
                self._expire(call)
            elif device.name in call.ringing:
                call.ringing[device.name].add(device)
                call.signal(device, 'incoming')
        sender = asyncio.create_task(device.send(writer))
        receiver = asyncio.create_task(self._receive(device, reader))
        checker = asyncio.create_task(self._check(device))
        try:
            await asyncio.wait((sender, receiver, checker), return_when=asyncio.FIRST_COMPLETED)
        finally:
            self._remove(device)
            receiver.cancel()
            checker.cancel()
            await asyncio.wait((sender,), timeout=1)
            sender.cancel()
            await asyncio.gather(sender, receiver, checker, return_exceptions=True)
