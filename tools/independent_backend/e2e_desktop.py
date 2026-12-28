"""Exercise encrypted Desktop with disposable PostgreSQL data on a private Xvfb."""
import argparse
import asyncio
from contextlib import asynccontextmanager, suppress
from pathlib import Path
import os
import secrets
from struct import pack
import subprocess
import sys
import tempfile
import time
import zlib

from desktop import check_login_build
from accounts import AccountError
from client_keys import ClientKeys
from database import drop_schema, schema_name, transaction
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
    xdo('windowraise', window, 'windowfocus', window,
        'mousemove', '--window', window, x, y, 'click', 1)
    await asyncio.sleep(.13)


async def form(window, distance, text=None):
    width, height = size(window)
    await click(window, width // 2, height - distance)
    if text is not None:
        xdo('key', 'ctrl+a')
        xdo('type', '--clearmodifiers', '--delay', 8, '--file', '-', content=text.encode())
        await asyncio.sleep(.12)


def photo_fixture():
    """A small synthetic two-tone PNG for the native image picker."""
    def chunk(name, data):
        return pack('>I', len(data)) + name + data + pack('>I', zlib.crc32(name + data))

    row = bytes([0]) + bytes([50, 120, 220]) * 160 + bytes([65, 210, 160]) * 160
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', pack('>IIBBBBB', 320, 240, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(row * 240)) + chunk(b'IEND', b''))


class Scenario:
    def __init__(self, root, binary, screenshots):
        self.root, self.binary, self.screenshots = root, binary, screenshots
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
        return self.rows('SELECT count(*) FROM sessions')[0][0]

    @asynccontextmanager
    async def serving(self, port=0):
        async with await self.hub.start(port) as server:
            try:
                yield server
            finally:
                # A failed UI step can leave open TLS clients. Disconnect them
                # before asyncio waits for all transports at server shutdown.
                self.hub.disconnect()

    def rows(self, query, params=()):
        with transaction(self.root) as db:
            return db.execute(query, params).fetchall()

    async def launch(self):
        # The Desktop controller receives no libpq settings or credentials.
        env = {k: v for k, v in os.environ.items() if not k.startswith('PG')}
        env.update(QT_QPA_PLATFORM='xcb', QT_QPA_PLATFORMTHEME='')
        proc = await asyncio.create_subprocess_exec(
            sys.executable, '-B', str(Path(__file__).resolve().with_name('desktop.py')),
            '--desktop', str(self.binary), '--cert', str(self.root / 'server.pem'),
            '--port', str(self.port), stdout=subprocess.DEVNULL, env=env)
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
        saved = await until(lambda: self.rows(
            'SELECT src,dst,body,rid FROM messages WHERE pair=1 AND mid=%s', (mid,)),
            'encrypted message persistence')
        src, dst, stored, rid = saved[0]
        assert body not in stored and {src, dst} == {101, 202}
        # Check the recipient can authenticate and decrypt exactly what was typed.
        index = int(dst == 202)
        name, sender = self.names[index], self.names[1 - index]
        keys = ClientKeys(f'loopback:{self.port}', name, self.passphrases[index],
                          self.hub.accounts.identity(name))
        keys.pin(sender, self.hub.accounts.identity(sender))
        clear = w.Reader(keys.open('direct', w.envelope(stored), sender))
        assert clear.text(24) == name and clear.u32() == w.SEND
        assert w.decode_send(clear, src)[1:] == (dst, body, rid)
        await asyncio.sleep(.6)
        assert self.rows('SELECT count(*) FROM messages WHERE pair=1') == [(mid,)]

    def receipts(self):
        return self.rows('SELECT uid,seen,unread FROM accounts WHERE pair=1 ORDER BY uid')

    async def read(self, window, uid, mid):
        xdo('windowfocus', window)
        await until(lambda: self.rows(
            'SELECT seen,unread FROM accounts WHERE pair=1 AND uid=%s', (uid,))
                    == [(mid, 0)], 'read receipt')

    async def quit(self, proc, window):
        xdo('windowfocus', window, 'key', 'ctrl+q')
        assert await asyncio.wait_for(proc.wait(), 12) == 0

    async def dialog(self, title):
        window = await until(lambda: find('^' + title + '$'), title)
        xdo('windowraise', window, 'windowfocus', window)
        await asyncio.sleep(.3)
        return window

    async def ring(self, owner, space=0):
        # Decline before joining so automated tests never open a real capture device.
        await until(lambda: set(self.hub.calls.devices) == set(self.names), 'call listeners')
        if space:
            await click(owner, size(owner)[0] - 295, 33)
        else:
            xdo('windowfocus', owner, 'key', 'ctrl+shift+k')
        caller = await self.dialog('Calls .*@' + self.names[0])
        width, height = size(caller)
        await click(caller, width * (1 if space else 3) // 4, height - 46)
        incoming = await self.dialog('Calls .*@' + self.names[1])
        call = self.hub.calls.active[self.names[0]]
        assert call.space == space and call.video == (not space) and self.names[1] in call.ringing
        self.capture('incoming-group' if space else 'incoming-video', incoming)
        width, height = size(incoming)
        await click(incoming, width - 86, height - 46)
        await until(lambda: not self.hub.calls.active, 'declined call')
        for window in (caller, incoming):
            xdo('windowfocus', window, 'key', 'Escape')
        print('PASS native invitation and decline for',
              'group voice' if space else 'direct video', flush=True)

    async def conversation(self, first, second, kind):
        channel = kind == 'channel'
        title = 'Native QA ' + kind
        windows = []
        for i, main in enumerate((first, second)):
            xdo('windowfocus', main, 'key', 'ctrl+shift+g')
            window = await self.dialog('Groups and channels .*@' + self.names[i])
            xdo('windowmove', window, 20 + 990 * i, 100)
            windows.append(window)
        owner, peer = windows
        await click(owner, 53, size(owner)[1] - 31)
        xdo('key', 'Down', *(['Down'] if channel else []), 'Return')
        await self.dialog('New ' + kind)
        xdo('type', title)
        xdo('key', 'Return')
        created = await until(lambda: self.rows(
            'SELECT id FROM spaces WHERE title=%s AND kind=%s', (title, kind)), kind + ' creation')
        space = created[0][0]
        await asyncio.sleep(.6)
        self.capture(kind + '-created', owner)
        await click(owner, size(owner)[0] - 219, 33)
        invitation = await self.dialog('Invite to ' + title)
        width, height = size(invitation)
        await click(invitation, width - 145, height - 29)
        await click(invitation, width - 50, height - 29)
        await click(peer, 174, size(peer)[1] - 31)
        await self.dialog('Join with code')
        xdo('key', 'ctrl+v', 'Return')
        await until(lambda: self.rows(
            'SELECT username FROM space_members WHERE space=%s ORDER BY username', (space,))
            == [(name,) for name in self.names], kind + ' join with clipboard code')
        await asyncio.sleep(.7)
        if channel:
            image = self.root.parent / 'colors.png'
            image.write_bytes(photo_fixture())
            await click(owner, 310, size(owner)[1] - 39)
            await self.dialog('Choose a photo')
            xdo('key', 'ctrl+l')
            xdo('type', '--file', '-', content=os.fsencode(image))
            xdo('key', 'Return')
            await self.dialog('Photo preview')
            xdo('key', 'Return')
            await asyncio.sleep(.4)
        for index, window in enumerate([owner] if channel else windows):
            await click(window, 510, size(window)[1] - 42)
            text = kind.title() + ' message ' + str(index + 1)
            xdo('type', text)
            xdo('key', 'Return')
            await self.dialog('Confirm recipients')
            xdo('key', 'Left', 'Return')
            result = await until(lambda: self.rows(
                'SELECT body,image FROM space_posts WHERE space=%s AND sender=%s',
                (space, self.names[index])), 'encrypted ' + kind + ' post')
            assert len(result) == 1 and text not in result[0][0]
            assert bool(result[0][1]) == channel
            await asyncio.sleep(.5)
        self.capture(kind + '-owner', owner)
        self.capture(kind + '-member', peer)
        print('PASS native', kind, 'creation, Copy code, join, recipient confirmation and posting',
              flush=True)
        if channel:
            height = size(peer)[1]
            await click(peer, 399, height - 114)
            viewer = await self.dialog('Photo')
            self.capture('channel-photo', viewer)
            xdo('key', 'Escape')
            await asyncio.sleep(.3)
            await click(peer, 507, height - 148)
            await until(lambda: self.rows(
                'SELECT post FROM space_bookmarks WHERE space=%s AND username=%s',
                (space, self.names[1])), 'channel bookmark')
            print('PASS native photo upload, subscriber view and bookmark', flush=True)
        else:
            await self.ring(owner, space)
        for window in windows:
            xdo('windowfocus', window, 'key', 'Escape')
        await asyncio.sleep(.4)

    async def run(self):
        codes = self.hub.accounts.new_pair()
        async with self.serving() as server:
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
            await self.ring(a)
            await self.conversation(a, b, 'group')
            await self.conversation(a, b, 'channel')
            await self.quit(second, b)
            await self.send(a, 'Here is one for later.', 3)
            assert self.receipts() == [(101, 2, 0), (202, 1, 1)]
            await self.quit(first, a)
            assert self.sessions() == 0
        self.hub = ExerciseHub(self.root)
        # Local identities are bound to the service endpoint across restarts.
        async with self.serving(self.port):
            restored = []
            for index in range(2):
                proc, window = await self.launch()
                await form(window, 289, self.names[index])
                await form(window, 213, self.passphrases[index])
                await form(window, 125)
                restored.append((proc, await self.open_chat(index, recovering=True)))
            await self.read(restored[1][1], 202, 3)
            assert self.receipts() == [(101, 2, 0), (202, 3, 0)]
            assert self.rows('SELECT mid FROM messages WHERE pair=1 ORDER BY mid') == [(1,), (2,), (3,)]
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
            assert self.rows('SELECT username FROM sessions') == [(self.names[1],)]
            xdo('windowfocus', window, 'key', 'Escape')
            assert await asyncio.wait_for(proc.wait(), 8) == 0
            await self.quit(*restored[1])
            assert not self.sessions()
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
        os.environ['XDG_DATA_HOME'] = str(Path(directory).absolute() / 'identities')
        initialize(root)
        schema = schema_name(root)
        try:
            test = Scenario(root, args.desktop.resolve(), args.screenshots)
            try:
                await test.run()
            except Exception:
                test.capture('failure')
                raise
            finally:
                await test.cleanup()
        finally:
            drop_schema(schema)


if __name__ == '__main__':
    asyncio.run(main())
