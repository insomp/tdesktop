"""Run the invitation-only Desktop test service on loopback."""
import argparse
import asyncio
from collections import deque
from contextlib import suppress
import json
import os
from pathlib import Path
import signal
import sqlite3
import ssl
import stat
import subprocess
import time

from accounts import Accounts, AccountError
from bridge import MAX_LINE, dispatch
from service import Lab
from wire import profiles


PORT = 17443
FIELDS = {
    'register': {'username', 'password', 'invite'},
    'login': {'username', 'password'},
    'me': {'token'},
    'logout': {'token'},
    'logout_all': {'token'},
    'rpc': {'token', 'body'},
}


def private_directory(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError('Choose a private directory owned by this user with mode 0700.')


def initialize(root):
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
    Accounts(root / 'accounts.sqlite3')


class Hub:
    def __init__(self, root):
        private_directory(root)
        if not (root / 'accounts.sqlite3').is_file():
            raise ValueError('Missing account database. Restore the complete service state.')
        self.accounts = Accounts(root / 'accounts.sqlite3')
        self.rooms = root / 'rooms'
        private_directory(self.rooms)
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_3
        self.context.load_cert_chain(root / 'server.pem', root / 'server.key')
        self._authentication = asyncio.Semaphore(2)
        self._attempts = deque()
        self._clients = set()

    async def start(self, port=PORT):
        return await asyncio.start_server(
            self.client, '127.0.0.1', port, ssl=self.context, ssl_handshake_timeout=5,
            limit=MAX_LINE + 512)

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
        return {'token': token}

    async def request(self, data, room):
        if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
            raise ValueError()
        op = data.pop('op', None)
        if op not in FIELDS or set(data) != FIELDS[op]:
            raise ValueError()
        if op in ('register', 'login'):
            return await self.authenticate(op, data)
        token = data['token']
        if op in ('logout', 'logout_all'):
            if op == 'logout_all':
                self.accounts.revoke_all(token)
            else:
                self.accounts.revoke(token)
            return {'ok': True}
        user = self.accounts.resolve(token)
        if op == 'me':
            return {'actor': user.actor, 'username': user.username, 'other': user.other}
        if not user.other:
            return {'error': 'waiting'}
        body = data['body'].encode('ascii')
        if not 0 < len(body) <= MAX_LINE - 5:
            raise ValueError()
        if user.pair not in room:
            while room:
                room.popitem()[1].close()
            path = self.rooms / f'{user.pair}.sqlite3'
            room[user.pair] = Lab(path, pinned=True)
        with profiles(user.actor, user.username, user.other):
            reply = dispatch(room[user.pair], str(user.actor).encode() + b' ' + body + b'\n',
                             selected=user.actor)
        return {'reply': reply.decode('ascii')}

    async def client(self, reader, writer):
        room = {}
        try:
            if len(self._clients) >= 64:
                return
            self._clients.add(writer)
            while line := await asyncio.wait_for(reader.readline(), timeout=90):
                if not line.endswith(b'\n'):
                    break
                try:
                    answer = await self.request(json.loads(line), room)
                except AccountError:
                    answer = {'error': 'denied'}
                except (ValueError, RecursionError):
                    answer = {'error': 'format'}
                except (sqlite3.Error, OSError):
                    answer = {'error': 'unavailable'}
                writer.write(json.dumps(answer, separators=(',', ':')).encode() + b'\n')
                await asyncio.wait_for(writer.drain(), timeout=5)
        except (OSError, asyncio.TimeoutError, ValueError):
            pass
        finally:
            for lab in room.values():
                lab.close()
            self._clients.discard(writer)
            writer.close()
            with suppress(OSError, asyncio.TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), timeout=2)

    def disconnect(self):
        for writer in self._clients:
            writer.close()


async def serve(hub, port):
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    async with await hub.start(port) as server:
        print(f'Listening on 127.0.0.1:{server.sockets[0].getsockname()[1]}', flush=True)
        await stop.wait()
        hub.disconnect()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('init', 'invite', 'serve'))
    parser.add_argument('--state', required=True, type=Path)
    parser.add_argument('--port', type=int, default=PORT)
    args = parser.parse_args()
    root = args.state.absolute()
    os.umask(0o077)
    try:
        if args.action == 'init':
            initialize(root)
            print(f'Share only the public certificate at {root / "server.pem"}')
        elif args.action == 'invite':
            if not (root / 'accounts.sqlite3').is_file():
                parser.error('initialize the server first')
            for invite in Accounts(root / 'accounts.sqlite3').new_pair():
                print(invite)
        else:
            asyncio.run(serve(Hub(root), args.port))
    except (ValueError, OSError, subprocess.CalledProcessError, sqlite3.Error) as error:
        parser.exit(1, f'Could not run the service. {error}\n')


if __name__ == '__main__':
    main()
