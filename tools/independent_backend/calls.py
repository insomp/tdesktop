"""In-memory voice signalling and Opus relay for an authenticated pair."""
import asyncio
from base64 import b64decode, b64encode
from collections import deque
import json
import re
import secrets
from time import monotonic

from accounts import AccountError


FRAME_LIMIT = 4096
RING_TIMEOUT = 30
IDLE_TIMEOUT = 45
CHECK_INTERVAL = 5
FIELDS = {
    'dial': set(),
    'accept': {'id'},
    'decline': {'id'},
    'end': {'id'},
    'audio': {'id', 'data'},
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
    if not isinstance(fields, dict) or not all(isinstance(v, str) for v in fields.values()):
        raise ValueError()
    action = fields.pop('action', None)
    if action not in FIELDS or fields.keys() != FIELDS[action]:
        raise ValueError()
    if 'id' in fields and not re.fullmatch('[0-9a-f]{32}', fields['id']):
        raise ValueError()
    return action, fields


def _opus(data):
    if not 4 <= len(data) <= 1700:
        raise ValueError()
    packet = b64decode(data, validate=True)
    if not 1 <= len(packet) <= 1275 or b64encode(packet).decode('ascii') != data:
        raise ValueError()
    toc = packet[0]
    config, code = toc >> 3, toc & 3
    if toc & 4 or (code in (2, 3) and len(packet) < 2):
        raise ValueError()
    if config < 12:
        ticks = (4, 8, 16, 24)[config & 3]
    elif config < 16:
        ticks = (4, 8)[config & 1]
    else:
        ticks = 1 << (config & 3)
    frames = (1, 2, 2)[code] if code < 3 else packet[1] & 63
    if frames * ticks != 8:
        raise ValueError()
    pos, end = 1, len(packet)
    variable = code == 2
    if code == 3:
        pos = 2
        variable = packet[1] & 128
        if packet[1] & 64:
            while True:
                if pos >= end:
                    raise ValueError()
                padding = packet[pos]
                pos += 1
                end -= 254 if padding == 255 else padding
                if padding != 255:
                    break
    if variable:
        for _ in range(frames - 1):
            if pos >= end:
                raise ValueError()
            size = packet[pos]
            pos += 1
            if size >= 252:
                if pos >= end:
                    raise ValueError()
                size += 4 * packet[pos]
                pos += 1
            end -= size
    if end < pos or (not variable and (end - pos) % frames):
        raise ValueError()


async def _write(writer, data):
    writer.write(data)
    await asyncio.wait_for(writer.drain(), 1)


class _Device:
    def __init__(self, user, token):
        self.user = user
        self.token = token
        self.last_seen = monotonic()
        self.control = deque()
        self.audio = deque(maxlen=8)
        self.pending = asyncio.Event()
        self.stopped = False
        self.packet_times = deque()
        self.control_times = deque()

    def stop(self, reason=None):
        if self.stopped:
            return
        self.stopped = True
        self.control.clear()
        self.audio.clear()
        if reason:
            self.control.append(_encode('error', reason=reason))
        self.pending.set()

    def emit(self, event, **fields):
        if self.stopped:
            return
        if event == 'audio':
            self.audio.append((monotonic(), _encode(event, **fields)))
        elif len(self.control) >= 24:
            self.stop('limit')
            return
        else:
            if event == 'ended':
                self.audio.clear()
            self.control.append(_encode(event, **fields))
        self.pending.set()

    def allowed(self, audio):
        now = monotonic()
        times, limit = (self.packet_times, 75) if audio else (self.control_times, 20)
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
            elif self.stopped:
                return
            else:
                self.pending.clear()


class _Call:
    def __init__(self, caller, ringing, expire):
        self.id = secrets.token_hex(16)
        self.caller = caller
        self.ringing = ringing
        self.callee = None
        self.timer = asyncio.get_running_loop().call_later(RING_TIMEOUT, expire, self, 'timeout')

    def answer(self, device):
        self.timer.cancel()
        self.callee = device
        self.caller.emit('connected', id=self.id)
        device.emit('connected', id=self.id)
        for other in self.ringing - {device}:
            other.emit('ended', id=self.id, reason='answered_elsewhere')
        self.ringing.clear()


class Calls:
    def __init__(self, accounts, activity):
        self.accounts = accounts
        self.activity = activity
        self.devices = {}
        self.active = {}
        self.attempts = deque()

    def _end(self, call, reason):
        pair = call.caller.user.pair
        if self.active.get(pair) is not call:
            return
        del self.active[pair]
        call.timer.cancel()
        for device in (call.caller, call.callee, *call.ringing):
            if device:
                device.emit('ended', id=call.id, reason=reason)

    def _remove(self, device):
        device.stop()
        group = self.devices.get(device.user.username)
        if not group or device not in group:
            return
        group.remove(device)
        if not group:
            del self.devices[device.user.username]
        call = self.active.get(device.user.pair)
        if call is None:
            return
        if device in (call.caller, call.callee):
            self._end(call, 'disconnected')
        elif device in call.ringing:
            call.ringing.remove(device)
            if not call.ringing:
                self._end(call, 'disconnected')

    def revoke(self, username, token=None):
        for device in tuple(self.devices.get(username, ())):
            if token is None or device.token == token:
                device.stop('denied')
                self._remove(device)

    def shutdown(self):
        for group in tuple(self.devices.values()):
            for device in tuple(group):
                self._remove(device)

    def _dial(self, caller):
        user = caller.user
        now = monotonic()
        while self.attempts and self.attempts[0][0] <= now - 60:
            self.attempts.popleft()
        if (len(self.attempts) >= 4096
                or sum(name == user.username for _, name in self.attempts) >= 10):
            caller.emit('error', reason='limit')
            return
        self.attempts.append((now, user.username))
        if user.pair in self.active:
            caller.emit('error', reason='busy')
            return
        peers = {d for d in self.devices.get(user.other, ())
                 if d.user.pair == user.pair and not d.stopped}
        if not peers:
            caller.emit('error', reason='offline')
            return
        call = _Call(caller, peers, self._end)
        self.active[user.pair] = call
        caller.emit('ringing', id=call.id)
        for peer in peers:
            peer.emit('incoming', id=call.id)

    def _handle(self, device, action, fields):
        if action == 'ping':
            device.emit('pong')
            return
        if action == 'dial':
            self._dial(device)
            return
        call = self.active.get(device.user.pair)
        if call is None or call.id != fields['id']:
            return
        if action == 'audio':
            if call.callee and device in (call.caller, call.callee):
                _opus(fields['data'])
                peer = call.callee if device is call.caller else call.caller
                peer.emit('audio', id=call.id, data=fields['data'])
        elif device in call.ringing and action == 'accept':
            call.answer(device)
        elif device in call.ringing and action == 'decline':
            self._end(call, 'declined')
        elif action == 'end' and device in (call.caller, call.callee):
            self._end(call, 'ended' if call.callee else 'cancelled')

    async def _receive(self, device, reader):
        buffer = bytearray()
        try:
            while not device.stopped:
                chunk = await reader.read(FRAME_LIMIT - len(buffer))
                if not chunk:
                    return
                buffer.extend(chunk)
                del chunk
                while not device.stopped and (end := buffer.find(b'\n')) >= 0:
                    action, fields = _parse(buffer[:end])
                    del buffer[:end + 1]
                    if not device.allowed(action == 'audio'):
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
            self.activity()

    async def serve(self, reader, writer, hello, *, first, size):
        if size > FRAME_LIMIT:
            await _write(writer, _encode('error', reason='limit'))
            return
        if not first or set(hello) != {'op', 'token'} or not isinstance(hello['token'], str):
            await _write(writer, _encode('error', reason='invalid'))
            return
        token = hello['token']
        try:
            user = self.accounts.resolve(token)
        except AccountError:
            await _write(writer, _encode('error', reason='denied'))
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
        call = self.active.get(user.pair)
        if call and not call.callee and user.username == call.caller.user.other:
            call.ringing.add(device)
            device.emit('incoming', id=call.id)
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
