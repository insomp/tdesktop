"""Local test process. One ASCII '101 <TL hex>' or '202 <TL hex>' per line.

Each reply is 'OK <TL hex>' or 'ERR <code>'. Without arguments both actors
share a temporary lab. --actor and --database select a single fixture in a
local shared database. --socket relays requests to an actor-specific Unix
socket. Fixture selection provides no authentication.
"""
import argparse
from binascii import Error, hexlify, unhexlify
from contextlib import closing
from pathlib import Path
import sqlite3
import socket
import sys

from service import Lab


MAX_LINE = 65536


def dispatch(lab, line, selected=None):
    if not line.endswith(b'\n'):
        return b'ERR FORMAT'
    actor, _, payload = line[:-1].removesuffix(b'\r').partition(b' ')
    if not payload:
        return b'ERR FORMAT'
    if actor not in (b'101', b'202') or (selected is not None and int(actor) != selected):
        return b'ERR ACTOR'
    try:
        request = unhexlify(payload)
    except Error:
        return b'ERR FORMAT'
    try:
        return b'OK ' + hexlify(lab.call(int(actor), request))
    except PermissionError:
        return b'ERR PEER'
    except ValueError:
        return b'ERR REQUEST'
    except sqlite3.Error:
        return b'ERR DATABASE'


def process(exchange):
    source, sink = sys.stdin.buffer, sys.stdout.buffer
    while line := source.readline(MAX_LINE + 1):
        if len(line) > MAX_LINE:
            while line and not line.endswith(b'\n'):
                line = source.readline(MAX_LINE)
            reply = b'ERR SIZE'
        else:
            reply = exchange(line)
        sink.write(reply + b'\n')
        sink.flush()


def relay(path, actor):
    prefix = f'{actor} '.encode('ascii')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(2.5)
        connection.connect(str(path))
        with connection.makefile('rb') as responses:
            def exchange(line):
                if not line.startswith(prefix):
                    return b'ERR ACTOR'
                if not line.endswith(b'\n'):
                    return b'ERR FORMAT'
                connection.sendall(line)
                reply = responses.readline(4 * 1024 * 1024)
                if not reply.endswith(b'\n'):
                    raise ConnectionError('Incomplete backend response')
                return reply[:-1]
            process(exchange)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--actor', type=int, choices=(101, 202))
    target = parser.add_mutually_exclusive_group()
    target.add_argument('--database', type=Path)
    target.add_argument('--socket', type=Path)
    args = parser.parse_args()
    path = args.database or args.socket
    if (args.actor is None) != (path is None):
        parser.error('use --actor with --database or --socket')
    if path and not path.is_absolute():
        parser.error('the backend path must be absolute')
    if args.socket:
        try:
            return relay(args.socket, args.actor)
        except OSError as exc:
            parser.exit(1, f'Backend connection failed. {exc}\n')
    with closing(Lab(args.database or ':memory:', welcome=args.actor is not None)) as lab:
        process(lambda line: dispatch(lab, line, args.actor))


if __name__ == '__main__':
    main()
