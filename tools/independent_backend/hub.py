"""Run the invitation-only Desktop test service on loopback."""
import argparse
import asyncio
from collections import deque
from contextlib import contextmanager, suppress
import fcntl
import json
import os
from pathlib import Path
import signal
import socket
import psycopg
import ssl
import stat
import subprocess
import sys
import time

from accounts import Accounts, AccountError
from bridge import MAX_LINE, dispatch
from calls import Calls
from database import MARKER, create_schema, transaction
from rooms import Room
from spaces import Spaces
from wire import READ, SEND, profiles, tag


PORT = 17443
SPACE_COMMAND_LIMIT = 1024 * 1024
SPACE_REPLY_LIMIT = 2 * 1024 * 1024
# The outer JSON string escapes quotes and backslashes in the command.
SPACE_FRAME_LIMIT = 2 * SPACE_COMMAND_LIMIT + 512
FEATURES = {'service': 'desktop-chat', 'spaces': 2, 'voice': 2, 'e2ee': 1}
FIELDS = {
    'status': set(),
    'features': set(),
    'health': set(),
    'register': {'username', 'password', 'invite', 'public'},
    'login': {'username', 'password'},
    'me': {'token'},
    'logout': {'token'},
    'logout_all': {'token'},
    'rpc': {'token', 'body'},
    'watch': {'token'},
    'spaces': {'token', 'command'},
    'space_watch': {'token'},
}


def unique_fields(items):
    data = dict(items)
    if len(data) != len(items):
        raise ValueError()
    return data


def private_directory(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError('Choose a private directory owned by this user with mode 0700.')


def initialize(root, populate=None):
    private_directory(root)
    cert, key = root / 'server.pem', root / 'server.key'
    if any(root.iterdir()):
        raise FileExistsError('Initialize the service in an empty private directory.')
    subprocess.run([
        'openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256',
        '-nodes', '-sha256', '-days', '365', '-subj', '/CN=localhost',
        '-addext', 'subjectAltName=DNS:localhost,IP:127.0.0.1',
        '-addext', 'basicConstraints=critical,CA:FALSE',
        '-addext', 'keyUsage=critical,digitalSignature',
        '-addext', 'extendedKeyUsage=serverAuth',
        '-out', str(cert), '-keyout', str(key),
    ], check=True, stderr=subprocess.PIPE)
    key.chmod(0o600)
    create_schema(root, populate)


class Hub:
    def __init__(self, root):
        private_directory(root)
        if not (root / MARKER).is_file():
            raise ValueError('Missing account database. Restore the complete service state.')
        with transaction(root) as db:
            db.execute('SELECT 1 FROM users, messages, accounts, events, space_bookmarks LIMIT 0')
        self.root = root
        self.accounts = Accounts(root)
        self.spaces = Spaces(self.accounts)
        self.calls = Calls(self.accounts, self._activity)
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_3
        self.context.load_cert_chain(root / 'server.pem', root / 'server.key')
        self._authentication = asyncio.Semaphore(2)
        self._attempts = deque()
        self._clients = set()
        self._watchers = {}
        self._space_watchers = {}
        self.last_activity = time.monotonic()

    def _activity(self):
        self.last_activity = time.monotonic()

    async def start(self, port=PORT):
        return await asyncio.start_server(
            self.client, '127.0.0.1', port, ssl=self.context, ssl_handshake_timeout=5,
            limit=SPACE_FRAME_LIMIT)

    async def authenticate(self, op, fields):
        now = time.monotonic()
        while self._attempts and self._attempts[0] < now - 60:
            self._attempts.popleft()
        if len(self._attempts) >= 30:
            raise AccountError()
        self._attempts.append(now)
        action = self.accounts.login if op == 'login' else self.accounts.register
        async with self._authentication:
            token = await asyncio.to_thread(action, **fields)
        return {'token': token, 'public': self.accounts.identity(fields['username'])}

    async def watch(self, token, key, *, spaces=False):
        watchers = self._space_watchers if spaces else self._watchers
        event = asyncio.Event()
        group = watchers.setdefault(key, set())
        group.add(event)
        try:
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(event.wait(), 10)
            self.accounts.resolve(token)
            return {'changed': event.is_set()}
        finally:
            group.discard(event)
            if not group:
                del watchers[key]

    async def space_request(self, token, username, command):
        try:
            if not 0 < len(command.encode('utf-8')) <= SPACE_COMMAND_LIMIT:
                raise ValueError()
            payload = json.loads(command, object_pairs_hook=unique_fields)
            if not isinstance(payload, dict):
                raise ValueError()
        except (ValueError, RecursionError):
            return {'result': {'error': 'invalid'}}
        try:
            result, recipients = await asyncio.to_thread(self.spaces.request, username, payload)
            if 'error' not in result and payload.get('action') in ('join', 'leave', 'remove'):
                self.calls.membership_changed(result.get('id') or payload.get('id'))
            for recipient in recipients:
                for event in self._space_watchers.get(recipient, ()):
                    event.set()
            if not isinstance(result, dict):
                raise ValueError()
            encoded = json.dumps(result, ensure_ascii=False, separators=(',', ':')).encode()
            if len(encoded) > SPACE_REPLY_LIMIT:
                result = {'error': 'limit'}
        except Exception:
            # Never expose command contents, database errors or image data.
            return {'error': 'unavailable'}
        self.accounts.resolve(token)
        # A room permission error must never revoke the account session.
        return {'result': result}

    async def request(self, data, room):
        if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
            raise ValueError()
        op = data.pop('op', None)
        if op not in FIELDS or set(data) != FIELDS[op]:
            raise ValueError()
        if op in ('status', 'features'):
            self._activity()
            return FEATURES.copy() if op == 'features' else {'service': 'desktop-chat'}
        if op == 'health':
            try:
                with self.accounts._db() as db:
                    db.execute('SELECT 1 FROM users, messages, events, accounts, space_bookmarks LIMIT 0')
            except (AccountError, OSError, ValueError):
                return {'ready': False}
            return {'ready': True, **FEATURES}
        if op in ('register', 'login'):
            return await self.authenticate(op, data)
        token = data['token']
        user = self.accounts.resolve(token)
        if op in ('logout', 'logout_all'):
            if op == 'logout_all':
                self.accounts.revoke_all(token)
                self.calls.revoke(user.username)
            else:
                self.accounts.revoke(token)
                self.calls.revoke(user.username, token)
            return {'ok': True}
        self._activity()
        if op == 'me':
            return {'actor': user.actor, 'username': user.username, 'other': user.other,
                    'peer_key': self.accounts.identity(user.other) if user.other else None}
        if not user.other:
            return {'error': 'waiting'}
        if op == 'watch':
            return await self.watch(token, user.pair)
        if op == 'space_watch':
            return await self.watch(token, user.username, spaces=True)
        if op == 'spaces':
            return await self.space_request(token, user.username, data['command'])
        body = data['body'].encode('ascii')
        if not 0 < len(body) <= MAX_LINE - 5:
            raise ValueError()
        if user.pair not in room:
            while room:
                room.popitem()[1].close()
            room[user.pair] = Room(self.root, user.pair)
        with profiles(user.actor, user.username, user.other):
            reply = dispatch(room[user.pair], str(user.actor).encode() + b' ' + body + b'\n',
                             selected=user.actor)
        if reply.startswith(b'OK ') and body[:8].lower() in (
                tag(SEND).hex().encode(), tag(READ).hex().encode()):
            for event in self._watchers.get(user.pair, ()):
                event.set()
        return {'reply': reply.decode('ascii')}

    async def poll_until_closed(self, data, room, closed):
        # A disconnected listener should free its slot without waiting for the
        # long poll to expire. Leave the reader untouched for the next request.
        poll = asyncio.create_task(self.request(data, room))
        try:
            await asyncio.wait((poll, closed), return_when=asyncio.FIRST_COMPLETED)
            if not closed.done():
                return poll.result()
        finally:
            poll.cancel()
            await asyncio.gather(poll, return_exceptions=True)

    async def client(self, reader, writer):
        room = {}
        closed = asyncio.create_task(writer.wait_closed())
        try:
            if len(self._clients) >= 64:
                return
            self._clients.add(writer)
            first = True
            while line := await asyncio.wait_for(reader.readline(), timeout=90):
                if not line.endswith(b'\n'):
                    break
                try:
                    data = json.loads(line.decode('utf-8'), object_pairs_hook=unique_fields)
                    if isinstance(data, dict) and data.get('op') == 'voice':
                        with suppress(OSError, asyncio.TimeoutError):
                            await self.calls.serve(reader, writer, data, first=first, size=len(line))
                        return
                    if len(line) > MAX_LINE + 512 and (
                            not isinstance(data, dict) or data.get('op') != 'spaces'):
                        raise ValueError()
                    if isinstance(data, dict) and data.get('op') in ('watch', 'space_watch'):
                        answer = await self.poll_until_closed(data, room, closed)
                    else:
                        answer = await self.request(data, room)
                except AccountError:
                    answer = {'error': 'denied'}
                except (ValueError, RecursionError):
                    answer = {'error': 'format'}
                except (psycopg.Error, OSError):
                    answer = {'error': 'unavailable'}
                finally:
                    # Do not retain credentials or uploads while a connection is idle.
                    line = data = None
                    first = False
                if answer is None or writer.is_closing() or reader.at_eof():
                    break
                writer.write(json.dumps(answer, ensure_ascii=False, separators=(',', ':')).encode()
                             + b'\n')
                del answer
                await asyncio.wait_for(writer.drain(), timeout=5)
        except (OSError, asyncio.TimeoutError, ValueError):
            pass
        finally:
            for lab in room.values():
                lab.close()
            self._clients.discard(writer)
            writer.close()
            with suppress(OSError, asyncio.TimeoutError):
                await asyncio.wait_for(closed, timeout=2)

    def disconnect(self):
        self.calls.shutdown()
        for watchers in (self._watchers, self._space_watchers):
            for group in watchers.values():
                for event in group:
                    event.set()
        for writer in self._clients:
            writer.close()


async def serve(hub, port, idle=0):
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    async with await hub.start(port) as server:
        print(f'Listening on 127.0.0.1:{server.sockets[0].getsockname()[1]}', flush=True)
        while not stop.is_set():
            if idle:
                remaining = idle - (time.monotonic() - hub.last_activity)
                if remaining <= 0:
                    break
            else:
                remaining = None
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), remaining)
        hub.disconnect()


@contextmanager
def closing_fd(root):
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def state_lock(root, *, snapshot=False):
    fd = os.open(root / MARKER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise ValueError('Expected a private account database.')
        try:
            fcntl.flock(fd, (fcntl.LOCK_EX if snapshot else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Maintenance lock unavailable. Stop the service before backup.') from None
        yield
    finally:
        os.close(fd)


def ensure_running(root, port, idle):
    if not 1 <= port <= 65535 or idle < 60:
        raise ValueError('Use a fixed port and an idle timeout of at least 60 seconds.')
    private_directory(root)
    with closing_fd(root) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if not any(root.iterdir()):
            initialize(root)
        if not (root / MARKER).is_file():
            raise ValueError('Missing account database. Restore the complete service state.')
        context = ssl.create_default_context(cafile=str(root / 'server.pem'))
        context.minimum_version = ssl.TLSVersion.TLSv1_3

        def running():
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=3) as channel:
                    with context.wrap_socket(channel, server_hostname='localhost') as secured:
                        secured.sendall(b'{"op":"features"}\n')
                        with secured.makefile('rb') as reply:
                            if json.loads(reply.readline(128)) != FEATURES:
                                raise RuntimeError(
                                    'The running service is incompatible with spaces or voice calls. '
                                    'Close older clients and let the old service stop before retrying.')
                            return True
            except ConnectionRefusedError:
                return False

        if running():
            return
        child = subprocess.Popen(
            [sys.executable, '-B', str(Path(__file__).resolve()), 'serve',
             '--state', str(root), '--port', str(port), '--idle', str(idle)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True, close_fds=True)
        for _ in range(100):
            time.sleep(.05)
            if child.poll() is not None:
                break
            if running():
                return
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=5)
        raise RuntimeError('Service did not start.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('init', 'invite', 'serve', 'ensure'))
    parser.add_argument('--state', required=True, type=Path)
    parser.add_argument('--port', type=int, default=PORT)
    parser.add_argument('--idle', type=int, help='stop after this many idle seconds')
    args = parser.parse_args()
    root = args.state.absolute()
    os.umask(0o077)
    try:
        if args.action == 'init':
            initialize(root)
            print(f'Share only the public certificate at {root / "server.pem"}')
        elif args.action == 'ensure':
            ensure_running(root, args.port, args.idle if args.idle is not None else 1800)
        elif args.action == 'invite':
            if not (root / MARKER).is_file():
                parser.error('initialize the server first')
            with state_lock(root):
                for invite in Accounts(root).new_pair():
                    print(invite)
        else:
            with state_lock(root):
                hub = Hub(root)
                with (root / 'listener.lock').open('a') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    asyncio.run(serve(hub, args.port, args.idle or 0))
    except psycopg.Error:
        parser.exit(1, 'PostgreSQL unavailable or schema missing. Check server configuration.\n')
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
        parser.exit(1, f'Could not run the service. {error}\n')


if __name__ == '__main__':
    main()
