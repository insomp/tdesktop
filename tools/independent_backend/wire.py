"""Narrow TL body codec for two synthetic accounts. No sockets or MTProto session."""
from dataclasses import dataclass
from struct import pack, unpack

GET_STATE = 0xEDD4882A
GET_DIALOGS = 0xA0F4CB4F
GET_DIALOG_FILTERS = 0xEFD48C89
GET_PINNED_DIALOGS = 0xD6B94DF2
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

PEOPLE = {101: 'Ada', 202: 'Bo'}
PEER_REFS = {(101, 202): 90000000001, (202, 101): 90000000002}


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
    return tag(0x59511722) + long(uid)


def input_peer(actor, uid):
    return tag(INPUT_PEER) + long(uid) + long(PEER_REFS[actor, uid])


def users(actor):
    def user(uid):
        flags = 2 | (1024 if uid == actor else 1)
        ref = b'' if uid == actor else long(PEER_REFS[actor, uid])
        return tag(0xB1B8CC83) + ints(flags, 0) + long(uid) + ref + string(PEOPLE[uid])
    return vector(user(uid) for uid in PEOPLE)


def message(actor, row):
    flags = 256 | (2 if actor == row['src'] else 0)
    return (tag(0x7600B9D3) + ints(flags, 0, row['mid']) + peer(row['src'])
            + peer(row['dst']) + ints(row['stamp']) + string(row['body']))


def state(pts, date, unread):
    return tag(STATE) + ints(pts, 0, date, 0, unread)


def dialogs(actor, other, top, inbox, outbox, unread):
    entry = (tag(DIALOG) + ints(0) + peer(other)
             + ints(top['mid'], inbox, outbox, unread, 0, 0, 0)
             + tag(NOTIFY_SETTINGS) + ints(0))
    return (tag(DIALOGS) + ints(0) + vector([entry]) + vector([message(actor, top)])
            + vector() + users(actor))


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

    def text(self):
        n = self.take(1)[0]
        if n == 255:
            raise ValueError('bad TL length prefix')
        if n == 254:
            n = int.from_bytes(self.take(3), 'little')
            if n < 254:
                raise ValueError('non-canonical TL length')
        if n > 16384:
            raise ValueError('fixture payload too large')
        result = self.take(n).decode('utf-8')
        if any(self.take(-self.pos % 4)):
            raise ValueError('bad TL padding')
        return result

    def other(self, actor):
        if self.u32() != INPUT_PEER:
            raise ValueError('only inputPeerUser is supported')
        uid, ref = self.i64(), self.i64()
        if PEER_REFS.get((actor, uid)) != ref:
            raise PermissionError('unknown fixture peer')
        return uid

    def finish(self):
        if self.pos != len(self.data):
            raise ValueError('trailing TL data')


def check_dialogs(reader):
    flags = reader.u32()
    if flags & ~3 or (flags & 2 and reader.i32() != 0):
        raise ValueError('only the main folder is supported')
    if reader.i32() or reader.i32() or reader.u32() != INPUT_PEER_EMPTY:
        raise ValueError('only the first dialog page is supported')
    if not 1 <= reader.i32() <= 100 or reader.i64():
        raise ValueError('invalid dialog limit or hash')
    reader.finish()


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
    if qts != 0 or (qts_limit is not None and qts_limit < 1):
        raise ValueError('only the ordinary message stream is supported')
    return Cursor(pts, min(limit, 100), total, date)
