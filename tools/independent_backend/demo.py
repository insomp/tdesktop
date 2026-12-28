"""Run locally with python demo.py. Use --fixtures DIRECTORY to export sample bodies."""
import argparse
from pathlib import Path
from struct import unpack_from
from contextlib import closing

import wire as w
from service import Lab

ADA, BO = 101, 202
NOW = 1_800_000_000
STATE_REQUEST = w.tag(w.GET_STATE)


def send(body, rid, actor=ADA, dst=BO):
    return w.tag(w.SEND) + w.ints(0) + w.input_peer(actor, dst) + w.string(body) + w.long(rid)


def lookup(ids, android=False):
    op = w.LOOKUP_ANDROID if android else w.LOOKUP
    prefix = b'' if android else w.tag(w.INPUT_MESSAGE_ID)
    return w.tag(op) + w.vector(prefix + w.ints(i) for i in ids)


def history(offset=0, limit=20):
    return (w.tag(w.GET_HISTORY) + w.input_peer(BO, ADA)
            + w.ints(offset, 0, 0, limit, 0, 0) + w.long(0))


def read(mid):
    return w.tag(w.READ) + w.input_peer(BO, ADA) + w.ints(mid)


def catch_up(pts, android=False, total=1000, limit=50):
    if android:
        return w.tag(w.DIFF_ANDROID) + w.ints(1, pts, total, NOW, 0)
    return w.tag(w.DIFF) + w.ints(7, pts, limit, total, NOW, 0, 10)


def run(directory=None):
    if directory:
        directory.mkdir(parents=True, exist_ok=True)
    serial = 0

    def call(actor, name, request, expected):
        nonlocal serial
        body = chat.call(actor, request)
        tag, result = expected
        if body[:4] != w.tag(tag):
            raise RuntimeError(f'Unexpected response for {name}')
        for label, payload in [(name, request), (result, body)]:
            serial += 1
            if directory:
                (directory / f'{serial:02d}_{label}.bin').write_bytes(payload)
        return body

    with closing(Lab(clock=lambda: NOW)) as chat:
        state = call(BO, 'updates.getState', STATE_REQUEST, (w.STATE, 'updates.state'))
        base = unpack_from('<i', state, 4)[0]
        print(f'Bo goes offline at pts={base}.')
        first = send('Are you there?', 8101)
        ack = call(ADA, 'messages.sendMessage', first, (w.SENT, 'updateShortSentMessage'))
        retry = call(ADA, 'messages.sendMessage', first, (w.SENT, 'updateShortSentMessage'))
        if retry != ack:
            raise RuntimeError('Retry did not return the original acknowledgment')
        call(ADA, 'messages.sendMessage', send('Coffee at 10?', 8102), (w.SENT, 'updateShortSentMessage'))
        print('Ada sends twice and retries the first request. The retry returns the same ID.')
        call(BO, 'updates.getDifference', catch_up(base, total=1), (w.TOO_LONG, 'updates.differenceTooLong'))
        call(BO, 'updates.getDifference', catch_up(base, limit=1), (w.SLICE, 'updates.differenceSlice'))
        call(BO, 'updates.getDifference', catch_up(base + 1), (w.DIFFERENCE, 'updates.difference'))
        syncs = [call(BO, 'updates.getDifference', catch_up(base, a),
                      (w.DIFFERENCE, 'updates.difference')) for a in (True, False)]
        if syncs[0] != syncs[1] or unpack_from('<i', syncs[0], 12)[0] != 2:
            raise RuntimeError('Difference result mismatch')
        print('Bo reconnects. Both request formats recover the same two messages.')
        call(BO, 'updates.getDifference', catch_up(base + 2, True), (w.EMPTY, 'updates.differenceEmpty'))
        call(BO, 'messages.getHistory', history(limit=1), (w.PAGE, 'messages.messagesSlice'))
        call(BO, 'messages.getHistory', history(), (w.HISTORY, 'messages.messages'))
        calls = [call(BO, 'messages.getMessages', lookup([1, 2, 99], a),
                      (w.HISTORY, 'messages.messages')) for a in (True, False)]
        if calls[0] != calls[1]:
            raise RuntimeError('Lookup result mismatch')
        print('Both lookup formats return identical data, including a missing ID.')
        call(BO, 'messages.readHistory', read(2), (w.AFFECTED, 'messages.affectedMessages'))
        for actor in [ADA, BO]:
            call(actor, 'updates.getDifference', catch_up(base + 2), (w.DIFFERENCE, 'updates.difference'))
        end = call(BO, 'updates.getState', STATE_REQUEST, (w.STATE, 'updates.state'))
        if unpack_from('<i', end, 20)[0] != 0:
            raise RuntimeError('Read state did not clear')
        print('Bo marks the chat read. Both accounts receive receipts on sync. Unread count is zero.')
        if directory:
            print(f'Wrote {serial} TL bodies to {directory}.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixtures', type=Path)
    run(parser.parse_args().fixtures)
