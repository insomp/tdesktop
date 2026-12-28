"""Launch one Desktop window with its native registration and sign-in dialog."""
import argparse
import asyncio
from base64 import b64decode
from contextlib import aclosing, suppress
import json
import mmap
import os
from pathlib import Path
import re
import signal
import tempfile

from client_keys import IdentityError
from secure_spaces import SecureSpaces, CallMedia
from bridge import MAX_LINE
from chat import check_binary, desktop_env
from signin import Connection, Rejected, SPACE_COMMAND_LIMIT, SPACE_REPLY_LIMIT, VOICE_LIMIT, relay


FIELDS = {
    'login': {'username', 'password'},
    'register': {'username', 'password', 'invite'},
    'logout_all': {'username', 'password'},
    'poll': set(),
    'cancel': set(),
    'watch': set(),
    'space_watch': set(),
    'spaces': {'command'},
    'voice': set(),
}
NAME = re.compile('[a-z][a-z0-9_]{3,23}')
LOGIN_LIMIT = 4096
SPACE_FRAME_LIMIT = 2 * SPACE_COMMAND_LIMIT + 512
VOICE_ACTIONS = {
    'dial': {'space', 'video'}, 'ping': set(),
    'accept': {'id'}, 'decline': {'id'}, 'end': {'id'},
    'audio': {'id', 'data'}, 'video': {'id', 'data'},
}
VOICE_EVENTS = {
    'ready': {'peer'}, 'ended': {'id', 'reason'}, 'error': {'reason'}, 'pong': set(),
    'audio': {'id', 'sender', 'data'}, 'video': {'id', 'sender', 'data'},
    **{kind: {'id', 'space', 'video', 'caller', 'members', 'title'}
       for kind in ('ringing', 'incoming', 'connected', 'roster')},
}


class InvalidSpaceCommand(ValueError):
    pass


def error(code):
    return {'status': 'error', 'code': code}


def unique_fields(items):
    data = dict(items)
    if len(data) != len(items):
        raise ValueError()
    return data


def voice_frame(line, *, server):
    data = json.loads(line.decode('utf-8'), object_pairs_hook=unique_fields)
    if not isinstance(data, dict):
        raise ValueError()
    key, schema = ('event', VOICE_EVENTS) if server else ('action', VOICE_ACTIONS)
    kind = data.get(key)
    if not isinstance(kind, str) or kind not in schema or set(data) - {key} != schema[kind]:
        raise ValueError()
    if any(type(v) is not str for k, v in data.items() if k not in ('space', 'video', 'members')):
        raise ValueError()
    if 'id' in data and not re.fullmatch('[0-9a-f]{32}', data['id']):
        raise ValueError()
    if 'reason' in data and not re.fullmatch('[a-z_]{1,32}', data['reason']):
        raise ValueError()
    if 'space' in data and (type(data['space']) is not int or not 0 <= data['space'] < (1 << 31)
                            or type(data['video']) is not bool):
        raise ValueError()
    if 'members' in data and (not isinstance(data['members'], list) or len(data['title']) > 80
                              or not NAME.fullmatch(data['caller'])
                              or any(type(n) is not str for n in data['members'])):
        raise ValueError()
    if kind in ('audio', 'video'):
        if server:
            if not NAME.fullmatch(data['sender']) or not 0 < len(data['data']) <= (
                    8192 if kind == 'audio' else 122880):
                raise ValueError()
        else:
            size = len(b64decode(data['data'], validate=True))
            if not (1 <= size <= 1275 if kind == 'audio' else size <= 65536):
                raise ValueError()
    return data


async def voice_frames(reader, *, server):
    # login.sock also handles large image requests. After switching protocols,
    # never accumulate more than one small buffer, even for an unterminated line.
    pending = bytearray()
    loop = asyncio.get_running_loop()
    while True:
        deadline = loop.time() + 30
        while b'\n' not in pending:
            if len(pending) >= VOICE_LIMIT:
                raise ValueError()
            chunk = await asyncio.wait_for(
                reader.read(VOICE_LIMIT - len(pending)), deadline - loop.time())
            if not chunk:
                return
            pending.extend(chunk)
        end = pending.index(b'\n') + 1
        frame = voice_frame(pending[:end], server=server)
        del pending[:end]
        yield frame


async def write_voice(writer, frame):
    writer.write(json.dumps(frame, separators=(',', ':')).encode() + b'\n')
    await asyncio.wait_for(writer.drain(), 2)


def parse(line):
    if len(line) > SPACE_FRAME_LIMIT or not line.endswith(b'\n'):
        raise ValueError()
    data = json.loads(line.decode('utf-8'), object_pairs_hook=unique_fields)
    if not isinstance(data, dict):
        raise ValueError()
    op = data.pop('op', None)
    if op == 'spaces':
        command = data.get('command')
        if set(data) != FIELDS[op] or not isinstance(command, str):
            raise InvalidSpaceCommand()
        try:
            if not 0 < len(command.encode('utf-8')) <= SPACE_COMMAND_LIMIT:
                raise InvalidSpaceCommand()
        except UnicodeEncodeError:
            raise InvalidSpaceCommand() from None
        return op, data
    if (len(line) > LOGIN_LIMIT or not isinstance(op, str)
            or not all(isinstance(v, str) for v in data.values())):
        raise ValueError()
    if op not in FIELDS or set(data) != FIELDS[op]:
        raise ValueError()
    if 'username' in data:
        if not NAME.fullmatch(data['username']) or not 15 <= len(data['password']) <= 128:
            raise ValueError()
        data['password'].encode('utf-8')
    if op == 'register' and not re.fullmatch('[A-Za-z0-9_-]{43}', data['invite']):
        raise ValueError()
    return op, data


class Controller:
    def __init__(self, connection, folder):
        self.connection = connection
        self.login = folder / 'login.sock'
        self.endpoint = folder / 'chat.sock'
        self._auth = self._bridge = None
        self._spaces = None
        self._secure = None
        self._username = None
        self._peer = None
        self._voice = False
        self._lock = asyncio.Lock()
        self._active = asyncio.Event()
        self._stopping = False
        self._clients = set()
        self._subscriptions = {}

    async def start(self):
        self._auth = await asyncio.start_unix_server(self.client, self.login, limit=SPACE_FRAME_LIMIT)
        self.login.chmod(0o600)

    async def close(self):
        self._stopping = True
        async with self._lock:
            servers = [s for s in (self._auth, self._bridge) if s]
            for server in servers:
                server.close()
            clients = list(self._clients)
            for task in clients:
                task.cancel()
            await asyncio.gather(*clients, return_exceptions=True)
            for server in servers:
                await server.wait_closed()
            if self._spaces is not None:
                await self._spaces.close()
                self._spaces = None
            await self.connection.finish()

    async def watch(self):
        await self._active.wait()
        while not self.connection.revoked.is_set():
            try:
                await asyncio.wait_for(self.connection.revoked.wait(), 15)
            except asyncio.TimeoutError:
                try:
                    await self.connection.request('me')
                except Rejected:
                    return
                except (OSError, ValueError, asyncio.TimeoutError):
                    pass

    async def forward(self, actor, reader, writer):
        if self._stopping or self.connection.revoked.is_set():
            writer.close()
            return
        task = asyncio.current_task()
        self._clients.add(task)
        try:
            await relay(self.connection, actor, reader, writer)
        finally:
            self._clients.discard(task)

    async def profile(self):
        data = await self.connection.request('me')
        actor, other = data['actor'], data['other']
        if type(actor) is not int or actor not in (101, 202) or data['username'] != self._username:
            raise ConnectionError()
        if other is None:
            return {'status': 'waiting', 'username': self._username}
        if not isinstance(other, str) or not NAME.fullmatch(other) or other == self._username:
            raise ConnectionError()
        self._bridge = await asyncio.start_unix_server(
            lambda r, w: self.forward(actor, r, w), self.endpoint, limit=MAX_LINE)
        self.endpoint.chmod(0o600)
        self._spaces = self.connection.session_channel()
        self._secure = SecureSpaces(self._spaces)
        self._peer = other
        self._active.set()
        return {'status': 'ready', 'actor': actor, 'username': self._username, 'other': other}

    async def request(self, op, fields):
        if op == 'spaces':
            if self._stopping or not self._active.is_set() or self.connection.revoked.is_set():
                return {'error': 'denied'}
            try:
                command = json.loads(fields['command'], object_pairs_hook=unique_fields)
                if not isinstance(command, dict):
                    raise ValueError()
                result = await asyncio.wait_for(self._secure.handle(command), 36)
                if self._stopping or self.connection.revoked.is_set():
                    return {'error': 'denied'}
                return result
            except IdentityError:
                return {'error': 'keys'}
            except (KeyError, TypeError):
                return {'error': 'invalid'}
            except Rejected:
                return {'error': 'denied'}
            except (OSError, ValueError, RecursionError, asyncio.TimeoutError):
                return {'error': 'unavailable'}
        async with self._lock:
            if self._stopping or self._active.is_set():
                return error('denied')
            if op == 'cancel':
                self._username = None
                await self.connection.finish()
                return {'status': 'cancelled'}
            if op == 'poll':
                if not self._username:
                    return error('expired')
            elif self._username:
                return error('denied')
            try:
                if op != 'poll':
                    if op == 'logout_all':
                        fields['_unlock'] = False
                    await self.connection.request('login' if op == 'logout_all' else op, **fields)
                    self._username = fields['username']
                    fields.clear()
                    if op == 'logout_all':
                        await self.connection.request('logout_all')
                        self._username = None
                        return {'status': 'revoked'}
                return await self.profile()
            except IdentityError:
                self._username = None
                await self.connection.finish()
                return error('keys')
            except Rejected:
                code = 'expired' if self._username else 'denied'
                self._username = None
                return error(code)
            except (OSError, ValueError, KeyError, asyncio.TimeoutError):
                if op != 'poll':
                    self._username = None
                    await self.connection.finish()
                return error('unavailable')

    async def notify(self, op, subscribers):
        async with aclosing(self.connection.notifications(op)) as stream:
            async for _ in stream:
                for event in subscribers:
                    event.set()

    async def subscribe(self, op, reader, writer):
        # Multiple views of one account share a single TLS long poll per topic.
        if op not in self._subscriptions:
            subscribers = set()
            listener = asyncio.create_task(self.notify(op, subscribers))
            self._subscriptions[op] = subscribers, listener
        subscribers, listener = self._subscriptions[op]
        changed = asyncio.Event()
        subscribers.add(changed)

        async def write_changes():
            while True:
                await changed.wait()
                if self._stopping or self.connection.revoked.is_set():
                    return
                changed.clear()
                writer.write(b'changed\n')
                await asyncio.wait_for(writer.drain(), 2)

        tasks = [asyncio.create_task(write_changes()), asyncio.create_task(reader.read(1))]
        try:
            done, _ = await asyncio.wait([*tasks, listener], return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            subscribers.discard(changed)
            if not subscribers:
                del self._subscriptions[op]
                tasks.append(listener)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def voice_session(self, channel, reader, writer):
        media = CallMedia(self._secure)
        ready = asyncio.get_running_loop().create_future()
        writer.transport.set_write_buffer_limits(high=4 * VOICE_LIMIT, low=VOICE_LIMIT)

        async def outbound():
            try:
                async for frame in voice_frames(reader, server=False):
                    remote = await ready
                    if self.connection.revoked.is_set():
                        return
                    frame = await media.outbound(frame)
                    if frame is not None:
                        await write_voice(remote, frame)
            except IdentityError:
                return {'event': 'error', 'reason': 'keys'}
            except (ValueError, RecursionError):
                return {'event': 'error', 'reason': 'invalid'}

        async def inbound():
            source, remote = await channel.open_voice()
            async for frame in voice_frames(source, server=True):
                if self.connection.revoked.is_set():
                    return
                kind = frame['event']
                if kind == 'error' and frame['reason'] == 'denied':
                    self.connection.revoked.set()
                    return frame
                if not ready.done():
                    if kind == 'error':
                        return frame
                    if kind != 'ready' or frame['peer'] != self._peer:
                        raise ValueError()
                    ready.set_result(remote)
                elif kind == 'ready':
                    raise ValueError()
                frame = await media.inbound(frame)
                if frame is not None:
                    await write_voice(writer, frame)
            if not ready.done():
                raise ConnectionError()

        # Never replay an action or an Opus packet after a lost connection.
        tasks = [asyncio.create_task(outbound()), asyncio.create_task(inbound()),
                 asyncio.create_task(self.connection.revoked.wait())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if self.connection.revoked.is_set():
                return {'event': 'error', 'reason': 'denied'}
            for task in done:
                result = task.result()
                if result:
                    return result
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def voice(self, reader, writer):
        if self._stopping or not self._active.is_set() or self.connection.revoked.is_set():
            return {'event': 'error', 'reason': 'denied'}
        if self._voice:
            return {'event': 'error', 'reason': 'busy'}
        self._voice = True
        try:
            channel = self.connection.session_channel()
            try:
                return await self.voice_session(channel, reader, writer)
            finally:
                # Let a final hangup reach the peer on an ordinary UI disconnect.
                await channel.close(abort=self._stopping or self.connection.revoked.is_set())
        except IdentityError:
            return {'event': 'error', 'reason': 'keys'}
        except Rejected:
            return {'event': 'error', 'reason': 'denied'}
        except (OSError, ValueError, RecursionError, asyncio.TimeoutError):
            return {'event': 'error', 'reason': 'unavailable'}
        finally:
            self._voice = False

    async def client(self, reader, writer):
        if self._stopping:
            writer.close()
            return
        task = asyncio.current_task()
        self._clients.add(task)
        try:
            try:
                op, fields = parse(await asyncio.wait_for(reader.readline(), 5))
            except InvalidSpaceCommand:
                response = {'error': 'invalid'}
            except (ValueError, RecursionError, asyncio.TimeoutError):
                response = error('invalid')
            else:
                if op == 'voice':
                    response = await self.voice(reader, writer)
                    if response is None:
                        return
                elif op in ('watch', 'space_watch'):
                    if self._active.is_set() and not self.connection.revoked.is_set():
                        await self.subscribe(op, reader, writer)
                        return
                    response = error('denied') if op == 'watch' else {'error': 'denied'}
                else:
                    response = await self.request(op, fields)
                fields.clear()
            payload = json.dumps(response, ensure_ascii=False, separators=(',', ':')).encode()
            if len(payload) > SPACE_REPLY_LIMIT:
                payload = b'{"error":"limit"}'
            writer.write(payload + b'\n')
            await asyncio.wait_for(writer.drain(), 5)
        except (OSError, Rejected, asyncio.TimeoutError):
            pass
        finally:
            self._clients.discard(task)
            writer.close()
            with suppress(OSError, asyncio.TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), 1)


def check_login_build(binary):
    check_binary(binary)
    with binary.open('rb') as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as image:
        if image.find(b'TDESKTOP_LAB_LOGIN') < 0:
            raise ValueError('Choose a Desktop build with native sign-in support.')


async def run_window(binary, controller, folder):
    env = desktop_env('', endpoint=controller.endpoint)
    env.pop('TDESKTOP_LAB_ACTOR', None)
    env.update(TDESKTOP_LAB_LOGIN=str(controller.login), TMPDIR=str(folder))
    if controller.connection._executable == 'ssh.exe':
        script = Path(__file__).with_name('windows_camera.ps1').resolve(strict=True)
        # A minimal WSL distribution may have the audio socket but no client libraries.
        # Prefer the system install. The private preview can supply the missing libraries.
        runtime = script.parent.parent / 'runtime' / 'lib'
        if (runtime / 'libpulse.so.0').is_file():
            paths = [env.get('LD_LIBRARY_PATH'), str(runtime)]
            env['LD_LIBRARY_PATH'] = os.pathsep.join(path for path in paths if path)
        convert = await asyncio.create_subprocess_exec(
            'wslpath', '-w', str(script), stdout=asyncio.subprocess.PIPE)
        path, _ = await convert.communicate()
        if convert.returncode == 0 and path.strip():
            env['TDESKTOP_LAB_CAMERA'] = path.decode().strip()
    child = await asyncio.create_subprocess_exec(str(binary), env=env)
    closed = asyncio.create_task(child.wait())
    revoked = asyncio.create_task(controller.watch())
    try:
        await asyncio.wait([closed, revoked], return_when=asyncio.FIRST_COMPLETED)
        if revoked.done():
            revoked.result()
            raise Rejected('Session expired. Sign in again.')
        if closed.result():
            raise RuntimeError('Desktop exited unexpectedly.')
    finally:
        revoked.cancel()
        await asyncio.gather(revoked, return_exceptions=True)
        if child.returncode is None:
            with suppress(ProcessLookupError):
                child.terminate()
            try:
                await asyncio.wait_for(asyncio.shield(closed), 4)
            except asyncio.TimeoutError:
                with suppress(ProcessLookupError):
                    child.kill()
                await closed


async def launch(args):
    binary = args.desktop.resolve()
    check_login_build(binary)
    connection = Connection(args.cert, args.port, ssh=args.ssh, windows_ssh=args.windows_ssh)
    base = tempfile.gettempdir()
    with tempfile.TemporaryDirectory(prefix='td-', dir=base if len(os.fsencode(base)) < 70 else '/tmp') as tmp:
        folder = Path(tmp).absolute()
        controller = Controller(connection, folder)
        try:
            await controller.start()
            await run_window(binary, controller, folder)
        finally:
            await controller.close()


async def run(args):
    task = asyncio.current_task()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, task.cancel)
    await launch(args)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--desktop', type=Path, required=True)
    parser.add_argument('--cert', type=Path, required=True)
    parser.add_argument('--port', type=int, default=17443)
    parser.add_argument('--ssh')
    parser.add_argument('--windows-ssh', action='store_true')
    args = parser.parse_args()
    if args.windows_ssh and not args.ssh:
        parser.error('--windows-ssh requires --ssh')
    os.umask(0o077)
    try:
        asyncio.run(run(args))
    except (KeyboardInterrupt, asyncio.CancelledError):
        parser.exit(130, 'Stopped.\n')
    except (OSError, ValueError, Rejected, RuntimeError, asyncio.TimeoutError):
        parser.exit(1, 'Could not keep the Desktop session open. Check the build and server.\n')


if __name__ == '__main__':
    main()
