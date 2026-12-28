"""TL bodies for a single direct conversation."""
from base64 import b64decode, b64encode
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from struct import pack, unpack

GET_STATE = 0xEDD4882A
GET_DIALOGS = 0xA0F4CB4F
GET_DIALOG_FILTERS = 0xEFD48C89
GET_PINNED_DIALOGS = 0xD6B94DF2
GET_PEER_DIALOGS = 0xE470BCFD
GET_USERS = 0x0D91A548
GET_FULL_USER = 0xB60F5918
GET_PEER_SETTINGS = 0xEFD9A6A2
GET_CONTACTS = 0x5DD69E12
RESOLVE_USERNAME = 0x725AFBBC
SEARCH_CONTACTS = 0x05F58D0F
SEND = 0xFEF48F62
GET_HISTORY = 0x4423E6C5
LOOKUP = 0x63C66506
LOOKUP_ANDROID = 0x4222FA74
READ = 0x0E306D3A
DIFF = 0x19C2F763
DIFF_ANDROID = 0x25939651

STATE = 0xA56C2A3E
DIALOGS = 0x2DFDD993
DIALOG = 0xFC89F7F3
NOTIFY_SETTINGS = 0x99622C0C
DIALOG_FILTERS = 0x2AD93719
DEFAULT_FILTER = 0x363293AE
PEER_DIALOGS = 0xA749F3E5
INPUT_PEER_EMPTY = 0x7F3B18EA
INPUT_PEER_SELF = 0x7DA07EC9
INPUT_DIALOG_PEER = 0xFCAAFEB7
INPUT_USER = 0xF21158C6
INPUT_USER_SELF = 0xF7C1B13F
CONTACTS = 0xEAE87E42
CONTACT = 0x145ADE0B
RESOLVED_PEER = 0x7F077AD9
FOUND = 0xB3134D9D
USER_FULL = 0x3B6D152E
FULL = 0x12C774AD
PEER_SETTINGS = 0x6880B94D
SETTINGS = 0x2441C84B
TRUE = 0x997275B5
SENT = 0x9015E101
HISTORY = 0x1D73E7EA
PAGE = 0x5F206716
AFFECTED = 0x84D19185
DIFFERENCE = 0xB78FCA40
SLICE = 0x07C52F53
EMPTY = 0x5D75A138
TOO_LONG = 0x4AFE8F6D
INBOX = 0x9E84BC99
OUTBOX = 0x2F2F21BF
INPUT_PEER = 0xDDE8A54C
INPUT_MESSAGE_ID = 0xA676A322
VECTOR = 0x1CB5C415
PEER_USER = 0x59511722
USER = 0xB1B8CC83
MESSAGE = 0x7600B9D3
EMPTY_MESSAGE = 0x90A6CA84

TEXT_LIMIT = 4096
# Leaves room for the TL headers, random_id, actor and hex encoding in a 64 KiB line.
ENVELOPE_LIMIT = 32720
ENVELOPE_PREFIX = 'E1.'

PEOPLE = {101: 'Ada', 202: 'Bo'}
USERNAMES = {101: 'local_ada', 202: 'local_bo'}
PEER_REFS = {(101, 202): 90000000001, (202, 101): 90000000002}
_profiles = ContextVar('profiles', default=(PEOPLE, USERNAMES))


@contextmanager
def profiles(actor, username, other):
    handles = {actor: username, 303 - actor: other}
    names = {i: handle.replace('_', ' ').title() for i, handle in handles.items()}
    previous = _profiles.set((names, handles))
    try:
        yield
    finally:
        _profiles.reset(previous)


def tag(value):
    return pack('<I', value)


def ints(*values):
    return pack('<' + 'i' * len(values), *values)


def long(value):
    return pack('<q', value)


def string(value):
    raw = value.encode('utf-8')
    n = len(raw)
    header = bytes([n]) if n < 254 else b'\xfe' + n.to_bytes(3, 'little')
    return header + raw + bytes(-(n + len(header)) % 4)


def vector(items=()):
    items = tuple(items)
    return tag(VECTOR) + ints(len(items)) + b''.join(items)


def peer(uid):
    return tag(PEER_USER) + long(uid)


def input_peer(actor, uid):
    return tag(INPUT_PEER) + long(uid) + long(PEER_REFS[actor, uid])


def user(actor, uid):
    names, handles = _profiles.get()
    flags = 0x40A if uid == actor else 0x180B
    ref = b'' if uid == actor else long(PEER_REFS[actor, uid])
    return (tag(USER) + ints(flags, 0x10) + long(uid) + ref
            + string(names[uid]) + string(handles[uid]))


def users(actor, ids=PEOPLE):
    return vector(user(actor, uid) for uid in ids)


def envelope(body):
    """Check the transport encoding only. Authentication belongs to the receiving client."""
    if not body.startswith(ENVELOPE_PREFIX) or len(body) > ENVELOPE_LIMIT:
        raise ValueError('expected an encrypted message')
    encoded = body[len(ENVELOPE_PREFIX):]
    raw = b64decode(encoded, validate=True)
    if (raw[64:70] != b'DCE1\x00\x02' or len(raw) <= 334
            or b64encode(raw).decode('ascii') != encoded):
        raise ValueError('invalid envelope encoding')
    return encoded


def message(actor, row, *, encrypted=False):
    if encrypted:
        envelope(row['body'])
    outgoing = actor == row['src']
    conversation = row['dst'] if outgoing else row['src']
    flags = 256 | (2 if outgoing else 0)
    if 'silent' in row.keys() and row['silent']:
        flags |= 1 << 13
    return (tag(MESSAGE) + ints(flags, 0, row['mid']) + peer(row['src'])
            + peer(conversation) + ints(row['stamp']) + string(row['body']))


def state(pts, date, unread):
    return tag(STATE) + ints(pts, 0, date, 0, unread)


def dialogs(actor, other, top, inbox, outbox, unread, *, pinned=False, encrypted=False):
    entry = (tag(DIALOG) + ints(4 if pinned else 0) + peer(other)
             + ints(top['mid'] if top else 0, inbox, outbox, unread, 0, 0, 0)
             + tag(NOTIFY_SETTINGS) + ints(0))
    messages = vector([message(actor, top, encrypted=encrypted)]) if top else vector()
    return vector([entry]) + messages + vector() + users(actor)


class Reader:
    def __init__(self, data):
        self.data = data
        self.pos = 0

    def take(self, n):
        if n < 0 or self.pos + n > len(self.data):
            raise ValueError('truncated TL body')
        self.pos += n
        return self.data[self.pos - n:self.pos]

    def u32(self):
        return unpack('<I', self.take(4))[0]

    def i32(self):
        return unpack('<i', self.take(4))[0]

    def i64(self):
        return unpack('<q', self.take(8))[0]

    def text(self, maximum=4 * TEXT_LIMIT):
        n = self.take(1)[0]
        if n == 255:
            raise ValueError('bad TL length prefix')
        if n == 254:
            n = int.from_bytes(self.take(3), 'little')
            if n < 254:
                raise ValueError('non-canonical TL length')
        if n > maximum:
            raise ValueError('fixture payload too large')
        result = self.take(n).decode('utf-8')
        if any(self.take(-self.pos % 4)):
            raise ValueError('bad TL padding')
        return result

    def count(self, maximum):
        if self.u32() != VECTOR:
            raise ValueError('expected a vector')
        count = self.i32()
        if not 0 <= count <= maximum:
            raise ValueError('invalid vector size')
        return count

    def identity(self, actor, user=False):
        kind = self.u32()
        if kind == (INPUT_USER_SELF if user else INPUT_PEER_SELF):
            return actor
        if kind != (INPUT_USER if user else INPUT_PEER):
            raise ValueError('expected a user reference')
        uid, ref = self.i64(), self.i64()
        if uid == actor and ref == 0:
            return actor
        if PEER_REFS.get((actor, uid)) != ref:
            raise PermissionError('unknown fixture peer')
        return uid

    def other(self, actor):
        uid = self.identity(actor)
        if uid == actor:
            raise PermissionError('expected the other account')
        return uid

    def finish(self):
        if self.pos != len(self.data):
            raise ValueError('trailing TL data')


def decode_send(reader, actor, *, encrypted=False):
    flags = reader.u32()
    if flags & ~0xE2:
        raise ValueError('unsupported send flags')
    other = reader.other(actor)
    body = reader.text(ENVELOPE_LIMIT if encrypted else 4 * TEXT_LIMIT)
    rid = reader.i64()
    reader.finish()
    if encrypted:
        envelope(body)
    elif not body.strip() or len(body) > TEXT_LIMIT:
        raise ValueError('unsupported text size')
    return flags, other, body, rid


def check_dialogs(reader):
    flags = reader.u32()
    if flags & ~3 or (flags & 2 and reader.i32() != 0):
        raise ValueError('only the main folder is supported')
    if reader.i32() or reader.i32() or reader.u32() != INPUT_PEER_EMPTY:
        raise ValueError('only the first dialog page is supported')
    if not 1 <= reader.i32() <= 100 or reader.i64():
        raise ValueError('invalid dialog limit or hash')
    reader.finish()
    return bool(flags & 1)


def peer_dialogs(reader, actor):
    others = set()
    for _ in range(reader.count(100)):
        if reader.u32() != INPUT_DIALOG_PEER:
            raise ValueError('expected inputDialogPeer')
        others.add(reader.identity(actor))
    reader.finish()
    return others - {actor}


def directory(actor, op, reader):
    names, handles = _profiles.get()
    if op == GET_USERS:
        ids = [reader.identity(actor, user=True) for _ in range(reader.count(100))]
        result = users(actor, ids)
    elif op == GET_CONTACTS:
        reader.i64()
        ids = [uid for uid in PEOPLE if uid != actor]
        contacts = vector(tag(CONTACT) + long(uid) + tag(TRUE) for uid in ids)
        result = tag(CONTACTS) + contacts + ints(len(ids)) + users(actor, ids)
    elif op == GET_FULL_USER:
        uid = reader.identity(actor, user=True)
        full = (tag(FULL) + ints(0, 0) + long(uid) + tag(SETTINGS) + ints(0)
                + tag(NOTIFY_SETTINGS) + ints(0, 0))
        result = tag(USER_FULL) + full + vector() + users(actor, [uid])
    elif op == GET_PEER_SETTINGS:
        uid = reader.identity(actor)
        result = tag(PEER_SETTINGS) + tag(SETTINGS) + ints(0) + vector() + users(actor, [uid])
    elif op == RESOLVE_USERNAME:
        flags = reader.u32()
        if flags & ~1:
            raise ValueError('unsupported username flags')
        name = reader.text().removeprefix('@').casefold()
        if flags & 1:
            reader.text()
        uid = next((i for i in handles if handles[i] == name), None)
        if uid is None:
            raise PermissionError('unknown fixture username')
        result = tag(RESOLVED_PEER) + peer(uid) + vector() + users(actor, [uid])
    elif op == SEARCH_CONTACTS:
        flags, q, limit = reader.u32(), reader.text().removeprefix('@').casefold(), reader.i32()
        if flags & ~3 or limit < 1:
            raise ValueError('invalid contact search')
        ids = [uid for uid in handles if not flags and uid != actor
               and (q in names[uid].casefold() or q in handles[uid])][:limit]
        result = tag(FOUND) + vector(peer(i) for i in ids) + vector() * 2 + users(actor, ids)
    else:
        raise ValueError(f'unsupported RPC 0x{op:08x}')
    reader.finish()
    return result


@dataclass(frozen=True)
class Cursor:
    pts: int
    limit: int
    total: int | None
    date: int


def decode_ids(reader, constructor):
    if reader.u32() != VECTOR:
        raise ValueError('missing lookup vector')
    count = reader.i32()
    if not 1 <= count <= 100:
        raise ValueError('invalid number of IDs')
    ids = []
    for _ in range(count):
        if constructor == LOOKUP and reader.u32() != INPUT_MESSAGE_ID:
            raise ValueError('only inputMessageID supported')
        ids.append(reader.i32())
        if ids[-1] < 1:
            raise ValueError('invalid message ID')
    reader.finish()
    return ids


def decode_difference(reader, constructor):
    mask = {DIFF_ANDROID: 1, DIFF: 7}[constructor]
    flags = reader.u32()
    if flags & ~mask:
        raise ValueError('unsupported difference flags')
    pts = reader.i32()
    limit = reader.i32() if flags & 2 else 100
    total = reader.i32() if flags & 1 else None
    date, qts = reader.i32(), reader.i32()
    qts_limit = reader.i32() if flags & 4 else None
    reader.finish()
    if pts < 1 or limit < 1 or (total is not None and total < 0) or date < 0:
        raise ValueError('invalid difference cursor')
    if qts not in (-1, 0) or (qts_limit is not None and qts_limit < 1):
        raise ValueError('only the ordinary message stream is supported')
    return Cursor(pts, min(limit, 100), total, date)
