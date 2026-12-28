"""Seal paired text before it leaves the client and open complete TL replies."""
from binascii import unhexlify
from collections import OrderedDict
from hashlib import sha256

import wire as w


_DIALOGS = (w.DIALOGS, w.PEER_DIALOGS)
_UPDATES = (w.DIFFERENCE, w.SLICE)
_METADATA = {
    w.STATE, w.SENT, w.AFFECTED, w.EMPTY, w.TOO_LONG, w.DIALOG_FILTERS,
    w.VECTOR, w.CONTACTS, w.USER_FULL, w.PEER_SETTINGS, w.RESOLVED_PEER, w.FOUND,
}


def _require(condition):
    if not condition:
        raise ValueError('invalid direct message')


def _remember(cache, key, value):
    cache[key] = value
    cache.move_to_end(key)
    if len(cache) > 128:
        cache.popitem(last=False)


def _send(reader, actor):
    try:
        return w.decode_send(reader, actor)
    except PermissionError:
        raise ValueError('invalid message destination') from None


def outgoing(body: str, actor: int, keys) -> str:
    _require(actor in w.PEOPLE and len(body) <= 65531)
    raw = unhexlify(body)
    reader = w.Reader(raw)
    if reader.u32() != w.SEND:
        return body
    flags, other, _, rid = _send(reader, actor)
    _require(keys.username and keys.peer and keys.peer != keys.username)
    # Protect the destination username and the entire original request, including
    # its signed 64-bit random_id, the two peer references and the send flags.
    payload = w.string(keys.peer) + raw
    if not hasattr(keys, '_direct_sends'):
        keys._direct_sends = OrderedDict()
    recent = keys._direct_sends
    key = (keys.username, keys.peer, actor, rid)
    if key in recent:
        sealed = recent[key]
        _require(keys.open('direct', sealed, keys.username) == payload)
    else:
        sealed = keys.seal('direct', payload, [keys.peer])
    envelope = w.ENVELOPE_PREFIX + sealed
    w.envelope(envelope)
    # Retain only ciphertext. A retry must reuse the same randomized envelope.
    _remember(recent, key, sealed)
    return (w.tag(w.SEND) + w.ints(flags) + w.input_peer(actor, other)
            + w.string(envelope) + w.long(rid)).hex()


def _dialog(reader, other):
    _require(reader.u32() == 0)
    if not reader.count(1):
        return None
    _require(reader.u32() == w.DIALOG and reader.u32() in (0, 4))
    _require(reader.take(12) == w.peer(other))
    top = reader.i32()
    _require(top >= 0 and all(reader.i32() >= 0 for _ in range(6)))
    _require(reader.u32() == w.NOTIFY_SETTINGS and reader.u32() == 0)
    return top


def _message(reader, actor, keys, seen, *, allow_empty, top):
    start = reader.pos
    kind = reader.u32()
    if kind == w.EMPTY_MESSAGE and allow_empty:
        _require(reader.u32() == 0 and reader.i32() > 0)
        return reader.data[start:reader.pos]
    _require(kind == w.MESSAGE)
    flags = reader.u32()
    _require(flags & ~(2 | 8192) == 256 and reader.u32() == 0)
    mid = reader.i32()
    _require(mid > 0 and (top is None or mid == top))
    outgoing = bool(flags & 2)
    other = 303 - actor
    source = actor if outgoing else other
    _require(reader.take(12) == w.peer(source) and reader.take(12) == w.peer(other))
    _require(reader.i32() >= 0)
    prefix = reader.data[start:reader.pos]
    sealed = w.envelope(reader.text(w.ENVELOPE_LIMIT))
    sender, recipient = (keys.username, keys.peer) if outgoing else (keys.peer, keys.username)
    clear = w.Reader(keys.open('direct', sealed, sender))
    _require(clear.text(24) == recipient and clear.u32() == w.SEND)
    original_flags, target, text, rid = _send(clear, source)
    _require(target == 303 - source and bool(original_flags & 32) == bool(flags & 8192))
    # Repeated lookups are legal. A different message under the same sender's
    # random_id is not, even when it arrives through a different RPC.
    key = (sender, rid)
    identity = (mid, sha256(sealed.encode('ascii')).digest())
    _require(key not in seen or seen[key] == identity)
    _remember(seen, key, identity)
    return prefix + w.string(text)


def _receipts(reader, other, remaining):
    reader.count(0)
    for _ in range(reader.count(remaining)):
        kind = reader.u32()
        _require(kind in (w.INBOX, w.OUTBOX))
        if kind == w.INBOX:
            _require(reader.u32() == 0)
        _require(reader.take(12) == w.peer(other) and reader.i32() > 0)
        if kind == w.INBOX:
            _require(reader.i32() >= 0)
        _require(reader.i32() > 0 and reader.i32() == 1)


def _users(reader, actor, expected):
    _require(reader.count(2) == expected)
    remaining = set(w.PEOPLE)
    for _ in range(expected):
        _require(reader.u32() == w.USER)
        flags, extra, uid = reader.u32(), reader.u32(), reader.i64()
        _require(uid in remaining and extra == 0x10)
        remaining.remove(uid)
        if uid == actor:
            _require(flags == 0x40A)
        else:
            _require(flags == 0x180B and reader.i64() == w.PEER_REFS[actor, uid])
        reader.text(128)
        reader.text(24)


def _state(reader):
    _require(reader.u32() == w.STATE and reader.i32() > 0 and reader.u32() == 0)
    _require(reader.i32() >= 0 and reader.u32() == 0 and reader.i32() >= 0)


def incoming(reply: str, actor: int, keys) -> str:
    if reply.startswith('ERR '):
        _require(len(reply) <= 64 and reply.isascii() and reply.isprintable())
        return reply
    _require(actor in w.PEOPLE and reply.startswith('OK ') and len(reply) <= 7 * 1024 * 1024)
    data = unhexlify(reply[3:])
    reader = w.Reader(data)
    kind = reader.u32()
    if kind in _METADATA:
        return reply
    top = total = None
    users = 2
    if kind in _DIALOGS:
        top = _dialog(reader, 303 - actor)
        if top is None:
            users = 0
    elif kind == w.PAGE:
        _require(reader.u32() == 0)
        total = reader.i32()
    elif kind in _UPDATES:
        _require(reader.u32() == 0)
    else:
        _require(kind == w.HISTORY)

    start = reader.pos
    count = reader.count(100)
    if kind in _DIALOGS:
        _require(count == int(bool(top)))
    if total is not None:
        _require(total >= count)
    seen = getattr(keys, '_direct_seen', OrderedDict()).copy()
    messages = [_message(reader, actor, keys, seen, allow_empty=kind == w.HISTORY, top=top)
                for _ in range(count)]
    end = reader.pos
    if kind in _UPDATES:
        _receipts(reader, 303 - actor, 100 - count)
    elif kind in (w.HISTORY, w.PAGE):
        reader.count(0)
    reader.count(0)
    _users(reader, actor, users)
    if kind == w.PEER_DIALOGS or kind in _UPDATES:
        _state(reader)
    reader.finish()
    # Commit replay checks and release plaintext only after validating the full reply.
    keys._direct_seen = seen
    return 'OK ' + (data[:start] + w.vector(messages) + data[end:]).hex()
