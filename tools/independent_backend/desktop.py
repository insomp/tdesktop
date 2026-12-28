"""Launch one Desktop window with its native registration and sign-in dialog."""
import argparse
import asyncio
from contextlib import suppress
import json
import mmap
import os
from pathlib import Path
import re
import signal
import tempfile

from bridge import MAX_LINE
from chat import check_binary, desktop_env
from signin import Connection, Rejected, relay


FIELDS = {
    'login': {'username', 'password'},
    'register': {'username', 'password', 'invite'},
    'logout_all': {'username', 'password'},
    'poll': set(),
    'cancel': set(),
    'watch': set(),
}
NAME = re.compile('[a-z][a-z0-9_]{3,23}')
LOGIN_LIMIT = 4096


def error(code):
    return {'status': 'error', 'code': code}


def unique_fields(items):
    data = dict(items)
    if len(data) != len(items):
        raise ValueError()
    return data


def parse(line):
    if len(line) > LOGIN_LIMIT or not line.endswith(b'\n'):
        raise ValueError()
    data = json.loads(line.decode('utf-8'), object_pairs_hook=unique_fields)
    if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
        raise ValueError()
    op = data.pop('op', None)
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
        self._username = None
        self._lock = asyncio.Lock()
        self._active = asyncio.Event()
        self._stopping = False
        self._clients = set()

    async def start(self):
        self._auth = await asyncio.start_unix_server(self.client, self.login, limit=LOGIN_LIMIT)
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
        self._active.set()
        return {'status': 'ready', 'actor': actor, 'username': self._username, 'other': other}

    async def request(self, op, fields):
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
                    await self.connection.request('login' if op == 'logout_all' else op, **fields)
                    self._username = fields['username']
                    fields.clear()
                    if op == 'logout_all':
                        await self.connection.request('logout_all')
                        self._username = None
                        return {'status': 'revoked'}
                return await self.profile()
            except Rejected:
                code = 'expired' if self._username else 'denied'
                self._username = None
                return error(code)
            except (OSError, ValueError, KeyError, asyncio.TimeoutError):
                if op != 'poll':
                    self._username = None
                    await self.connection.finish()
                return error('unavailable')

    async def client(self, reader, writer):
        if self._stopping:
            writer.close()
            return
        task = asyncio.current_task()
        self._clients.add(task)
        try:
            try:
                op, fields = parse(await asyncio.wait_for(reader.readline(), 5))
            except (ValueError, RecursionError, asyncio.TimeoutError):
                response = error('invalid')
            else:
                if op == 'watch':
                    if self._active.is_set():
                        async for _ in self.connection.notifications():
                            writer.write(b'changed\n')
                            await asyncio.wait_for(writer.drain(), 2)
                        return
                    response = error('denied')
                else:
                    response = await self.request(op, fields)
                fields.clear()
            writer.write(json.dumps(response, separators=(',', ':')).encode() + b'\n')
            await asyncio.wait_for(writer.drain(), 5)
        except (OSError, asyncio.TimeoutError):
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
