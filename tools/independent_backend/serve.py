"""Serve one synthetic chat actor on a Linux Unix-domain socket.

Use only on trusted test machines. Create a private directory (mode 0700)
and run one listener per actor, each with its own socket and the same SQLite
file. Anyone who can connect to a socket can act as that fixture. A user
can forward the socket with SSH. This process opens no Internet listener
and provides no authentication. Use only test messages.
"""
import argparse
import asyncio
from contextlib import closing, suppress
import os
from pathlib import Path
import signal
import socket
import sqlite3
import stat
import sys

from bridge import MAX_LINE, dispatch
from service import Lab


async def client(reader, writer, lab, actor):
    oversized = False
    try:
        while True:
            try:
                line = await reader.readuntil()
            except asyncio.LimitOverrunError as error:
                await reader.readexactly(error.consumed)
                oversized = True
                continue
            except asyncio.IncompleteReadError as error:
                line = error.partial
                if not line and not oversized:
                    return
            if oversized or len(line) > MAX_LINE:
                reply = b'ERR SIZE'
            else:
                reply = dispatch(lab, line, actor)
            oversized = False
            writer.write(reply + b'\n')
            await writer.drain()
            if not line.endswith(b'\n'):
                return
    except ConnectionError:
        pass
    finally:
        writer.close()
        with suppress(ConnectionError):
            await writer.wait_closed()


async def listen(listener, lab, actor):
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    options = {'cleanup_socket': False} if sys.version_info >= (3, 13) else {}
    server = await asyncio.start_unix_server(
        lambda r, w: client(r, w, lab, actor), sock=listener, limit=MAX_LINE, **options)
    try:
        await stop.wait()
    finally:
        server.close()


def serve(database, endpoint, actor):
    try:
        info = database.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError('use a private SQLite file owned by the current user')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(os.fspath(endpoint))
        original = endpoint.lstat()
        try:
            endpoint.chmod(0o600)
            with closing(Lab(database, welcome=True)) as lab:
                asyncio.run(listen(listener, lab, actor))
        finally:
            with suppress(FileNotFoundError):
                current = endpoint.lstat()
                if stat.S_ISSOCK(current.st_mode) and os.path.samestat(original, current):
                    endpoint.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--database', required=True, type=Path)
    parser.add_argument('--socket', required=True, type=Path)
    parser.add_argument('--actor', required=True, type=int, choices=(101, 202))
    args = parser.parse_args()
    if not sys.platform.startswith('linux'):
        parser.error('this test service requires Linux')
    if not args.database.is_absolute() or not args.socket.is_absolute():
        parser.error('use absolute paths for the database and socket')
    if args.database == args.socket:
        parser.error('use separate paths for the database and socket')
    os.umask(0o077)
    try:
        serve(args.database, args.socket, args.actor)
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f'Could not serve actor {args.actor} — {error}\n')


if __name__ == '__main__':
    main()
