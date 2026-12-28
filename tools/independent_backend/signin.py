"""Register or sign in to the paired Desktop test service."""
import argparse
import asyncio
from contextlib import suppress
import getpass
import json
import os
from pathlib import Path
import re
import socket
import ssl
import sys
import tempfile

from client_keys import ClientKeys, IdentityError
import secure_direct
from bridge import MAX_LINE
from chat import check_binary, desktop_env
import wire as w


SEND_PREFIX = w.tag(w.SEND).hex()
SUPPORTED = frozenset(w.tag(method).hex().encode() for method in (
    w.GET_STATE, w.GET_DIALOGS, w.GET_DIALOG_FILTERS, w.GET_PINNED_DIALOGS,
    w.GET_PEER_DIALOGS, w.GET_USERS, w.GET_FULL_USER, w.GET_PEER_SETTINGS,
    w.GET_CONTACTS, w.RESOLVE_USERNAME, w.SEARCH_CONTACTS, w.SEND,
    w.GET_HISTORY, w.LOOKUP, w.LOOKUP_ANDROID, w.READ, w.DIFF, w.DIFF_ANDROID,
))
RPC_TIMEOUT = 2.1  # Leave time for the Unix bridge's 2.5 s deadline.
SPACE_COMMAND_LIMIT = 1024 * 1024
SPACE_REPLY_LIMIT = 2 * 1024 * 1024
VOICE_LIMIT = 131072  # Includes the trailing newline.


class Rejected(Exception):
    pass


async def copy_stream(reader, writer):
    try:
        while chunk := await reader.read(65536):
            writer.write(chunk)
            await writer.drain()
    except OSError:
        pass
    finally:
        writer.close()


class Connection:
    def __init__(self, certificate, port=17443, *, ssh=None, windows_ssh=False):
        if ssh and not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}', ssh):
            raise ValueError('Use a configured OpenSSH host alias.')
        if not 1 <= port <= 65535:
            raise ValueError('Invalid port.')
        self.port = port
        self.keys = None
        self._namespace = f"{ssh or 'loopback'}:{port}"
        self._certificate = certificate
        self.ssh = ssh
        self._executable = 'ssh.exe' if windows_ssh else 'ssh'
        self._process = None
        self._pipes = []
        self.context = ssl.create_default_context(cafile=str(certificate))
        self.context.minimum_version = ssl.TLSVersion.TLSv1_3
        self._reader = self._writer = None
        self._lock = asyncio.Lock()
        self._token = None
        self.revoked = asyncio.Event()

    async def close(self, *, abort=False):
        if self._writer is not None:
            writer = self._writer
            self._reader = self._writer = None
            if abort:
                writer.transport.abort()
            else:
                writer.close()
                with suppress(OSError, asyncio.TimeoutError):
                    await asyncio.wait_for(writer.wait_closed(), 0.5)
        for task in self._pipes:
            task.cancel()
        await asyncio.gather(*self._pipes, return_exceptions=True)
        self._pipes.clear()
        if self._process:
            process, self._process = self._process, None
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    if abort:
                        process.kill()
                    else:
                        process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 1)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()

    async def _open(self, *, limit=7 * 1024 * 1024 + 256):
        options = dict(ssl=self.context, server_hostname='localhost', limit=limit)
        if not self.ssh:
            return await asyncio.open_connection('127.0.0.1', self.port, **options)
        self._process = await asyncio.create_subprocess_exec(
            self._executable, '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8',
            '-o', 'StrictHostKeyChecking=yes', '-W', f'127.0.0.1:{self.port}', self.ssh,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        client, peer = socket.socketpair()
        try:
            reader, writer = await asyncio.open_connection(sock=peer)
            self._pipes = [
                asyncio.create_task(copy_stream(reader, self._process.stdin)),
                asyncio.create_task(copy_stream(self._process.stdout, writer)),
            ]
            return await asyncio.open_connection(sock=client, **options)
        except BaseException:
            client.close()
            peer.close()
            raise

    async def _exchange(self, request):
        if self._reader is None or self._reader.at_eof():
            await self.close()
            self._reader, self._writer = await self._open()
        self._writer.write(json.dumps(request, ensure_ascii=False,
                                      separators=(',', ':')).encode() + b'\n')
        await self._writer.drain()
        line = await self._reader.readline()
        if not line.endswith(b'\n'):
            raise ConnectionError('Incomplete server reply.')
        if request['op'] == 'spaces' and len(line) > SPACE_REPLY_LIMIT + 32:
            raise ValueError('Space response exceeds the size limit.')
        response = json.loads(line)
        if not isinstance(response, dict):
            raise ValueError('Unexpected server reply.')
        return response

    async def _send_message(self, request):
        # A committed send may lose its reply, so retry the same random_id.
        try:
            return await asyncio.wait_for(self._exchange(request), RPC_TIMEOUT / 2)
        except (ConnectionError, ssl.SSLEOFError, asyncio.TimeoutError):
            if self._writer is None:
                raise
            await self.close(abort=True)
            return await self._exchange(request)

    async def request(self, op, **fields):
        timeout = RPC_TIMEOUT if op == 'rpc' else 20
        return await asyncio.wait_for(self._request(op, fields), timeout)

    async def _request(self, op, fields):
        async with self._lock:
            if op not in ('login', 'register'):
                if not self._token or self.revoked.is_set():
                    raise Rejected('Sign in first.')
                fields['token'] = self._token
            candidate = None
            unlock = fields.pop('_unlock', True) if op == 'login' else True
            if op == 'register':
                candidate = await asyncio.to_thread(
                    ClientKeys, self._namespace, fields['username'], fields['password'])
                fields['public'] = candidate.public
            request = dict(op=op, **fields)
            try:
                if op == 'rpc' and fields.get('body', '')[:8].lower() == SEND_PREFIX:
                    response = await self._send_message(request)
                else:
                    response = await self._exchange(request)
            except (OSError, ValueError, RecursionError, asyncio.TimeoutError, asyncio.CancelledError):
                await self.close(abort=True)
                raise
            if response.get('error') == 'denied':
                if self._token:
                    self.revoked.set()
                    self._token = None
                    raise Rejected('Session ended. Sign in again.')
                raise Rejected('Sign-in rejected. Check your details or try again later.')
            if 'error' in response:
                raise ConnectionError('Service could not complete the request.')
            if op == 'me' and self.keys is not None:
                if self.keys.username != response.get('username'):
                    raise IdentityError('Unexpected account')
                if response.get('other'):
                    self.keys.pin(response['other'], response.get('peer_key'))
                    self.keys.peer = response['other']
            if op == 'spaces':
                result = response.get('result')
                if not isinstance(result, dict):
                    raise ValueError('Unexpected space response.')
                return result
            if op in ('login', 'register'):
                self.revoked.clear()
                self._token = response['token']
                self.keys = None
                if unlock:
                    public = response.get('public')
                    if not public:
                        raise IdentityError('The service does not support this identity')
                    self.keys = candidate or await asyncio.to_thread(
                        ClientKeys, self._namespace, fields['username'], fields['password'], public)
                    self.keys.pin(fields['username'], public)
                return {}
            if op in ('logout', 'logout_all'):
                self._token = None
                self.revoked.set()
            return response

    def session_channel(self):
        """Share revocation, but keep the TLS stream and request lock independent."""
        if not self._token or self.revoked.is_set():
            raise Rejected('Sign in first.')
        channel = Connection(self._certificate, self.port, ssh=self.ssh,
                             windows_ssh=self._executable == 'ssh.exe')
        channel._token = self._token
        channel.keys = self.keys
        channel.revoked = self.revoked
        return channel

    async def open_voice(self):
        """Authenticate a fresh session channel before passing through voice frames."""
        if not self._token or self.revoked.is_set():
            raise Rejected('Sign in first.')
        if self._writer is not None:
            raise ValueError('Voice requires a separate connection.')
        self._reader, self._writer = await asyncio.wait_for(self._open(limit=VOICE_LIMIT), 15)
        if self.revoked.is_set():
            raise Rejected('Session ended.')
        self._writer.transport.set_write_buffer_limits(high=4 * VOICE_LIMIT, low=VOICE_LIMIT)
        self._writer.write(json.dumps({'op': 'voice', 'token': self._token, 'e2ee': '1'},
                                      separators=(',', ':')).encode() + b'\n')
        await asyncio.wait_for(self._writer.drain(), 2)
        return self._reader, self._writer

    async def notifications(self, op='watch'):
        if op not in ('watch', 'space_watch'):
            raise ValueError('Unknown subscription.')
        listener = self.session_channel()
        loop = asyncio.get_running_loop()
        resync_at = loop.time() + 30
        try:
            while self._token and not self.revoked.is_set():
                try:
                    answer = await listener.request(op)
                except Rejected:
                    return
                except (OSError, ValueError, asyncio.TimeoutError):
                    resync_at = 0
                    await asyncio.sleep(2)
                    continue
                if self.revoked.is_set():
                    return
                # Recover events lost during reconnect or between long polls.
                if answer.get('changed') or (op == 'space_watch' and loop.time() >= resync_at):
                    resync_at = loop.time() + 30
                    yield True
        finally:
            await listener.close()

    async def finish(self):
        if self.revoked.is_set():
            self._token = None
        if self._token:
            try:
                await self.request('logout')
            except (OSError, Rejected, asyncio.TimeoutError, ValueError):
                print('Could not confirm sign-out. Use logout-all after reconnecting.',
                      file=sys.stderr)
                self._token = None
        self.keys = None
        await self.close()


async def relay(connection, actor, reader, writer):
    prefix = f'{actor} '.encode()
    try:
        while line := await reader.readline():
            if not line.endswith(b'\n') or len(line) > MAX_LINE:
                break
            if not line.startswith(prefix):
                reply = 'ERR ACTOR'
            elif line[len(prefix):len(prefix) + 8].lower() not in SUPPORTED:
                # Unsupported Desktop calls can otherwise queue ahead of chat on a slow link.
                reply = 'ERR REQUEST'
            else:
                try:
                    if connection.keys is None or not connection.keys.peer:
                        raise IdentityError('Missing direct chat identity')
                    body = secure_direct.outgoing(line[len(prefix):-1].decode('ascii'),
                                                  actor, connection.keys)
                    response = await connection.request('rpc', body=body)
                    reply = secure_direct.incoming(response['reply'], actor, connection.keys)
                except ValueError:
                    reply = 'ERR REQUEST'
            writer.write(reply.encode('ascii') + b'\n')
            await writer.drain()
    except (OSError, asyncio.TimeoutError, Rejected, ValueError):
        pass
    finally:
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()


async def open_desktop(connection, binary):
    check_binary(binary)
    profile = await connection.request('me')
    if not profile['other']:
        print('Waiting for the second invitation to be accepted. Press Ctrl+C to leave.',
              flush=True)
        while not profile['other']:
            await asyncio.sleep(2)
            profile = await connection.request('me')
    actor = profile['actor']
    label = 'Ada' if actor == 101 else 'Bo'
    print(f'Signed in as @{profile["username"]} in the {label} window. '
          f'Your contact is @{profile["other"]}.', flush=True)
    with tempfile.TemporaryDirectory(prefix='td-pair-') as folder:
        endpoint = Path(folder) / 'chat.sock'
        server = await asyncio.start_unix_server(
            lambda r, w: relay(connection, actor, r, w), path=endpoint, limit=MAX_LINE)
        endpoint.chmod(0o600)
        async with server:
            env = desktop_env(actor, endpoint=endpoint)
            env['TMPDIR'] = folder
            child = await asyncio.create_subprocess_exec(str(binary), env=env)
            closed = asyncio.create_task(child.wait())
            revoked = asyncio.create_task(connection.revoked.wait())
            try:
                await asyncio.wait([closed, revoked], return_when=asyncio.FIRST_COMPLETED)
                if revoked.done():
                    raise Rejected('Session ended. Sign in again.')
                if closed.result():
                    raise RuntimeError(f'Desktop exited with status {closed.result()}')
            finally:
                revoked.cancel()
                if child.returncode is None:
                    with suppress(ProcessLookupError):
                        child.terminate()
                    try:
                        await asyncio.wait_for(asyncio.shield(closed), 4)
                    except asyncio.TimeoutError:
                        child.kill()
                        await closed


async def launch(args):
    if args.action != 'logout-all':
        check_binary(args.desktop.resolve())
    connection = Connection(args.cert, args.port, ssh=args.ssh, windows_ssh=args.windows_ssh)
    try:
        username = input('Username (4–24 lowercase letters, digits or underscores) > ').strip()
        if args.action == 'register':
            invite = getpass.getpass('One-time invitation > ').strip()
            password = getpass.getpass('New test passphrase (15–128 characters) > ')
            if password != getpass.getpass('Confirm passphrase > '):
                raise ValueError('Passphrases did not match.')
            await connection.request('register', invite=invite, username=username, password=password)
            del invite, password
        else:
            await connection.request('login', username=username, _unlock=args.action != 'logout-all',
                                     password=getpass.getpass('Test passphrase > '))
        if args.action == 'logout-all':
            await connection.request('logout_all')
            print('All sessions for this account have been revoked.')
        else:
            await open_desktop(connection, args.desktop.resolve())
    finally:
        await connection.finish()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('register', 'login', 'logout-all'))
    parser.add_argument('--cert', required=True, type=Path)
    parser.add_argument('--port', type=int, default=17443)
    parser.add_argument('--desktop', type=Path)
    parser.add_argument('--ssh', help='use an existing OpenSSH alias for the server')
    parser.add_argument('--windows-ssh', action='store_true',
                        help='use the Windows OpenSSH client from WSL')
    args = parser.parse_args()
    if args.action != 'logout-all' and not args.desktop:
        parser.error('specify --desktop with the local-only build')
    if args.windows_ssh and not args.ssh:
        parser.error('--windows-ssh requires --ssh')
    if not sys.stdin.isatty():
        parser.error('sign in from a terminal')
    os.umask(0o077)
    try:
        asyncio.run(launch(args))
    except (KeyboardInterrupt, EOFError):
        parser.exit(130, 'Stopped.\n')
    except (OSError, Rejected, ValueError, RuntimeError, asyncio.TimeoutError) as exc:
        parser.exit(1, f'Could not complete the session. {exc or "Connection timed out."}\n')


if __name__ == '__main__':
    main()
