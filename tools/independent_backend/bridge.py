"""Local test process. One ASCII '101 <TL hex>' or '202 <TL hex>' per line.

Each reply is 'OK <TL hex>' or 'ERR <code>'. Both actors share one in-memory
lab until EOF. Actor numbers select fixtures and provide no authentication.
"""
from binascii import Error, hexlify, unhexlify
from contextlib import closing
import sys

from service import Lab


MAX_LINE = 65536


def dispatch(lab, line):
    if not line.endswith(b'\n'):
        return b'ERR FORMAT'
    actor, _, payload = line[:-1].removesuffix(b'\r').partition(b' ')
    if not payload:
        return b'ERR FORMAT'
    if actor not in (b'101', b'202'):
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


def main():
    source, sink = sys.stdin.buffer, sys.stdout.buffer
    with closing(Lab(':memory:')) as lab:
        while line := source.readline(MAX_LINE + 1):
            if len(line) > MAX_LINE:
                while line and not line.endswith(b'\n'):
                    line = source.readline(MAX_LINE)
                reply = b'ERR SIZE'
            else:
                reply = dispatch(lab, line)
            sink.write(reply + b'\n')
            sink.flush()


if __name__ == '__main__':
    main()
