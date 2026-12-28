"""Exercise native Desktop registration, delivery, recovery and logout on a private Xvfb."""
import argparse
import asyncio
from contextlib import closing, suppress
from pathlib import Path
import os
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time

from desktop import check_login_build
from accounts import AccountError
from hub import Hub, initialize
import wire as w


class ExerciseHub(Hub):
    def __init__(self, root):
        super().__init__(root)
        self.transports = {}
        self.sends = []
        self.attempts = []
        self.wakeups = set()
        self.revoked = False
        self.denied = False

    async def client(self, reader, writer):
        task = asyncio.current_task()
        self.transports[task] = writer.transport
        try:
            await super().client(reader, writer)
        finally:
            self.transports.pop(task)

    async def request(self, data, room):
        op = data.get('op')
        sending = op == 'rpc' and data['body'].startswith(w.tag(w.SEND).hex())
        if op in ('login', 'register', 'logout_all'):
            self.attempts.append(op)
        body = data.get('body', '')
        try:
            reply = await super().request(data, room)
        except AccountError:
            self.denied = True
            raise
        if sending and reply.get('reply', '').startswith('OK '):
            self.sends.append(body)
            if len(self.sends) == 1:
                self.transports[asyncio.current_task()].abort()
        if op == 'watch' and reply.get('changed') and self.sends:
            self.wakeups.add(self.accounts.resolve(data['token']).actor)
        if op == 'logout_all' and reply.get('ok'):
            self.revoked = True
        return reply


def require_virtual_display():
    display = os.environ.get('DISPLAY', '').encode()
    if display.startswith(b':') and os.environ.get('XAUTHORITY'):
        for path in Path('/proc').glob('[0-9]*/cmdline'):
            with suppress(OSError):
                args = path.read_bytes().split(b'\0')
                if (os.path.basename(args[0]) == b'Xvfb' and display in args
                        and b'-auth' in args and b'-ac' not in args):
                    return
    raise RuntimeError('Run in a fresh authenticated Xvfb with a 2000x1050 display.')


def xdo(*args, content=None, search=False):
    result = subprocess.run(['xdotool', *map(str, args)], input=content,
                            stdout=subprocess.PIPE, timeout=8)
    if not search or result.returncode not in (0, 1):
        result.check_returncode()
    return result.stdout.decode()


def find(name):
    ids = xdo('search', '--onlyvisible', '--name', name, search=True).splitlines()
    return ids[0] if len(ids) == 1 else None


def size(window):
    geometry = xdo('getwindowgeometry', '--shell', window)
    values = dict(line.split('=', 1) for line in geometry.splitlines())
    return int(values['WIDTH']), int(values['HEIGHT'])


async def until(get, label, seconds=18):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = get()
        if value:
            return value
        await asyncio.sleep(.1)
    raise AssertionError('Timed out waiting for ' + label)


async def click(window, x, y):
    xdo('windowfocus', window, 'mousemove', '--window', window, x, y, 'click', 1)
    await asyncio.sleep(.13)


async def form(window, distance, text=None):
    width, height = size(window)
    await click(window, width // 2, height - distance)
    if text is not None:
        xdo('key', 'ctrl+a')
        xdo('type', '--clearmodifiers', '--delay', 8, '--file', '-', content=text.encode())
        await asyncio.sleep(.12)


def rows(path, query):
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        return db.execute(query).fetchall()


class Scenario:
    def __init__(self, root, binary, screenshots):
        self.root, self.binary, self.screenshots = root, binary, screenshots
        self.accounts = root / 'accounts.sqlite3'
        self.room = root / 'rooms/1.sqlite3'
        self.processes = []
        self.names = ('maya_lab', 'noah_lab')
        self.passphrases = (secrets.token_hex(14), secrets.token_hex(14))
        self.hub = ExerciseHub(root)

    def capture(self, label, window=None):
        if self.screenshots:
            target = ['-id', window] if window else ['-root']
            with (self.screenshots / (label + '.xwd')).open('wb') as output:
                subprocess.run(['xwd', '-silent', *target], stdout=output, check=True, timeout=8)

    def sessions(self):
        return rows(self.accounts, 'SELECT count(*) FROM sessions')[0][0]

    async def launch(self):
        proc = await asyncio.create_subprocess_exec(
            sys.executable, '-B', str(Path(__file__).resolve().with_name('desktop.py')),
            '--desktop', str(self.binary), '--cert', str(self.root / 'server.pem'),
            '--port', str(self.port), stdout=subprocess.DEVNULL,
            env=dict(os.environ, QT_QPA_PLATFORM='xcb', QT_QPA_PLATFORMTHEME=''))
        self.processes.append(proc)
        window = await until(lambda: find('^Desktop Chat$'), 'native sign-in form')
        await asyncio.sleep(.3)
        return proc, window

    async def register(self, index, code):
        proc, window = await self.launch()
        if not index:
            self.capture('login', window)
            await form(window, 125)
            await asyncio.sleep(.3)
            assert not self.hub.attempts and not self.sessions()
            self.capture('validation', window)
            await form(window, 289, self.names[index])
            await form(window, 213, secrets.token_hex(14))
            await form(window, 125)
            await until(lambda: self.hub.denied and self.hub.attempts == ['login'],
                        'invalid login rejection')
            await asyncio.sleep(.3)
            assert not self.sessions()
        await form(window, 74)
        await until(lambda: size(window)[1] >= 610, 'create account form')
        if not index:
            self.capture('registration', window)
        await form(window, 407, self.names[index])
        await form(window, 331, code)
        await form(window, 255, self.passphrases[index])
        if not index:
            await form(window, 179, 'mismatched confirmation')
            await form(window, 92)
            assert 'register' not in self.hub.attempts and not self.sessions()
        await form(window, 179, self.passphrases[index])
        await form(window, 92)
        await until(lambda: self.sessions() == index + 1, 'account creation')
        if not index:
            await until(lambda: size(window)[1] < 470, 'waiting for contact')
            self.capture('waiting', window)
        return proc, window

    async def open_chat(self, index, *, recovering=False):
        window = await until(lambda: find('@' + self.names[index]), 'authenticated account title')
        xdo('windowsize', window, 970, 880, 'windowmove', window, 20 + 990 * index, 70)
        await asyncio.sleep(1)
        if recovering and index == 1:
            assert self.receipts() == [(101, 2, 0), (202, 1, 1)]
            self.capture('unread')
        await click(window, 122, 115)
        await asyncio.sleep(.8)
        return window

    async def send(self, window, body, mid):
        await click(window, 480, 848)
        xdo('type', '--clearmodifiers', '--delay', 24, '--file', '-', content=body.encode())
        xdo('key', 'Return')
        await until(lambda: rows(self.room, 'SELECT body FROM messages ORDER BY mid')[-1:]
                    == [(body,)], 'message persistence')
        await asyncio.sleep(.6)
        assert rows(self.room, 'SELECT count(*) FROM messages') == [(mid,)]

    def receipts(self):
        return rows(self.room, 'SELECT uid,seen,unread FROM accounts ORDER BY uid')

    async def read(self, window, uid, mid):
        xdo('windowfocus', window)
        await until(lambda: rows(self.room, f'SELECT seen,unread FROM accounts WHERE uid={uid}')
                    == [(mid, 0)], 'read receipt')

    async def quit(self, proc, window):
        xdo('windowfocus', window, 'key', 'ctrl+q')
        assert await asyncio.wait_for(proc.wait(), 12) == 0

    async def run(self):
        codes = self.hub.accounts.new_pair()
        async with await self.hub.start(0) as server:
            self.port = server.sockets[0].getsockname()[1]
            first, _ = await self.register(0, codes[0])
            second, _ = await self.register(1, codes[1])
            a, b = await self.open_chat(0), await self.open_chat(1)
            print('PASS form validation, failed login, two registrations and pairing', flush=True)
            await until(lambda: sum(map(len, self.hub._watchers.values())) >= 2,
                        'both live channels')
            await self.send(a, 'Noah, did this arrive once?', 1)
            await until(lambda: 202 in self.hub.wakeups, 'live notification for the recipient')
            await self.read(b, 202, 1)
            assert len(self.hub.sends) == 2 and self.hub.sends[0] == self.hub.sends[1]
            await self.send(b, 'Yes, Maya. Just once.', 2)
            await self.read(a, 101, 2)
            await asyncio.sleep(.9)
            self.capture('conversation')
            print('PASS lost first reply, same-ID retry, no duplicate and bidirectional reads',
                  flush=True)
            await self.quit(second, b)
            await self.send(a, 'Here is one for later.', 3)
            assert self.receipts() == [(101, 2, 0), (202, 1, 1)]
            await self.quit(first, a)
            assert self.sessions() == 0
            self.hub.disconnect()
        self.hub = ExerciseHub(self.root)
        async with await self.hub.start(0) as server:
            self.port = server.sockets[0].getsockname()[1]
            restored = []
            for index in range(2):
                proc, window = await self.launch()
                await form(window, 289, self.names[index])
                await form(window, 213, self.passphrases[index])
                await form(window, 125)
                restored.append((proc, await self.open_chat(index, recovering=True)))
            await self.read(restored[1][1], 202, 3)
            assert self.receipts() == [(101, 2, 0), (202, 3, 0)]
            assert rows(self.room, 'SELECT mid FROM messages ORDER BY mid') == [(1,), (2,), (3,)]
            await asyncio.sleep(1)
            self.capture('recovered')
            print('PASS offline message, service restart, native login and catch-up', flush=True)
            proc, window = await self.launch()
            await form(window, 41)
            await form(window, 255, self.names[0])
            await form(window, 179, self.passphrases[0])
            await form(window, 93)
            assert await asyncio.wait_for(restored[0][0].wait(), 20) == 1
            assert self.hub.revoked and restored[1][0].returncode is None
            assert rows(self.accounts, 'SELECT username FROM sessions') == [(self.names[1],)]
            xdo('windowfocus', window, 'key', 'Escape')
            assert await asyncio.wait_for(proc.wait(), 8) == 0
            await self.quit(*restored[1])
            assert not self.sessions()
            self.hub.disconnect()
            print('PASS logout-all closes only the affected account', flush=True)

    async def cleanup(self):
        for proc in self.processes:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 5)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
        self.hub.disconnect()


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--desktop', type=Path, required=True)
    parser.add_argument('--screenshots', type=Path)
    args = parser.parse_args()
    if not __debug__:
        parser.error('run with Python assertions enabled')
    os.umask(0o077)
    check_login_build(args.desktop)
    require_virtual_display()
    if args.screenshots:
        args.screenshots.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / 'state'
        initialize(root)
        test = Scenario(root, args.desktop.resolve(), args.screenshots)
        try:
            await test.run()
        finally:
            await test.cleanup()


if __name__ == '__main__':
    asyncio.run(main())
