"""Persistent groups and channels for authenticated Desktop accounts."""
from base64 import b64decode, b64encode
from binascii import Error
from hashlib import sha256
import re
import secrets
from time import time

from accounts import AccountError, INVITE_TTL


PAGE_SIZE = 32
MAX_SPACES = 100
MAX_MEMBERS = 256
MAX_IMAGE = 512 * 1024
MAX_STORAGE = 64 * 1024 * 1024
NAME = re.compile('[a-z][a-z0-9_]{3,23}')
NONCE = re.compile('[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', re.ASCII | re.I)
FIELDS = {
    'list': set(),
    'create': {'kind', 'title', 'nonce'},
    'invite': {'id'},
    'join': {'code'},
    'history': {'id', 'before'},
    'search': {'id', 'before', 'query', 'saved'},
    'bookmark': {'id', 'post', 'saved'},
    'members': {'id'},
    'remove': {'id', 'username'},
    'leave': {'id'},
    'read': {'id', 'through'},
    'mute': {'id', 'muted'},
    'post': {'id', 'nonce', 'text', 'image'},
    'image': {'id', 'post'},
}


class _Rejected(Exception):
    pass


def _check(condition, code='invalid'):
    if not condition:
        raise _Rejected(code)


def _jpeg(data):
    def check(valid):
        _check(valid, 'invalid_image')

    check(data.startswith(b'\xff\xd8') and data.endswith(b'\xff\xd9'))
    pos = 2
    components, seen, quant, huffman = {}, set(), set(), set()
    progressive = False
    scans = 0
    for _ in range(4096):
        check(pos < len(data) and data[pos] == 255)
        while pos < len(data) and data[pos] == 255:
            pos += 1
        check(pos < len(data))
        marker = data[pos]
        pos += 1
        if marker == 0xd9:
            check(pos == len(data) and scans and seen == components.keys())
            return
        size = int.from_bytes(data[pos:pos + 2], 'big')
        check(size >= 2 and pos + size <= len(data))
        part = data[pos + 2:pos + size]
        pos += size
        if marker in (0xc0, 0xc2):
            check(not components and len(part) >= 6 and part[0] == 8)
            check(0 < int.from_bytes(part[1:3], 'big') <= 2048)
            check(0 < int.from_bytes(part[3:5], 'big') <= 2048)
            check(part[5] in (1, 3, 4) and len(part) == 6 + 3 * part[5])
            progressive = marker == 0xc2
            for i in range(6, len(part), 3):
                channel, sample, table = part[i:i + 3]
                check(channel not in components and table <= 3)
                check(1 <= sample >> 4 <= 4 and 1 <= sample & 15 <= 4)
                components[channel] = table
        elif marker in (0xdb, 0xc4):
            check(part)
            i = 0
            while i < len(part):
                table = part[i]
                check(table >> 4 <= 1 and table & 15 <= 3)
                if marker == 0xdb:
                    quant.add(table & 15)
                    i += 1 + (128 if table >> 4 else 64)
                else:
                    count = sum(part[i + 1:i + 17])
                    check(1 <= count <= 256)
                    huffman.add(table)
                    i += 17 + count
                check(i <= len(part))
        elif marker == 0xda:
            scans += 1
            check(scans <= 128 and part and 1 <= part[0] <= len(components))
            check(len(part) == 4 + 2 * part[0])
            start, end, approx = part[-3:]
            if progressive:
                check(0 <= start <= end <= 63 and (end == 0 if start == 0 else part[0] == 1))
                check(approx >> 4 <= 13 and approx & 15 <= 13)
            else:
                check((start, end, approx) == (0, 63, 0))
            selected = set()
            for i in range(1, 1 + 2 * part[0], 2):
                channel, tables = part[i:i + 2]
                check(channel not in selected and components.get(channel) in quant)
                if not start and not approx >> 4:
                    check(tables >> 4 in huffman)
                if end:
                    check((0x10 | (tables & 15)) in huffman)
                selected.add(channel)
            if not start:
                seen.update(selected)
            first = pos
            while True:
                pos = data.find(b'\xff', pos)
                check(first <= pos < len(data) - 1)
                if data[pos + 1] != 0 and not 0xd0 <= data[pos + 1] <= 0xd7:
                    break
                pos += 2
            check(pos > first)
        elif marker == 0xdd:
            check(len(part) == 2)
        else:
            check(0xe0 <= marker <= 0xef or marker == 0xfe)
    raise _Rejected('invalid_image')


def _image(value):
    _check(type(value) is str and len(value) <= 4 * ((MAX_IMAGE + 2) // 3), 'invalid_image')
    if not value:
        return None
    try:
        data = b64decode(value, validate=True)
    except (ValueError, Error):
        raise _Rejected('invalid_image') from None
    _check(len(data) <= MAX_IMAGE and b64encode(data).decode('ascii') == value, 'invalid_image')
    _jpeg(data)
    return data


def _parse(command):
    _check(type(command) is dict)
    args = command.copy()
    action = args.pop('action', None)
    _check(type(action) is str and action in FIELDS)
    if action == 'post':
        args.setdefault('image', '')
    _check(args.keys() == FIELDS[action])
    for key in ('id', 'post', 'before', 'through'):
        if key in args:
            minimum = 0 if key in ('before', 'through') else 1
            _check(type(args[key]) is int and minimum <= args[key] < 1 << 63)
    if 'nonce' in args:
        _check(type(args['nonce']) is str and NONCE.fullmatch(args['nonce']))
        args['nonce'] = args['nonce'].lower()
    if action == 'create':
        _check(args['kind'] in ('group', 'channel'))
        title = args['title']
        _check(type(title) is str and 1 <= len(title) <= 80 and title.strip())
        _check(title.isprintable())
        args['title'] = title.strip()
    elif action == 'join':
        code = args['code']
        _check(type(code) is str and re.fullmatch('[A-Za-z0-9_-]{43}', code), 'invalid_invite')
        args['code'] = sha256(code.encode('ascii')).digest()
    elif action == 'remove':
        _check(type(args['username']) is str and NAME.fullmatch(args['username']))
    elif action == 'mute':
        _check(type(args['muted']) is bool)
    elif action in ('search', 'bookmark'):
        _check(type(args['saved']) is bool)
        if action == 'search':
            query = args['query']
            _check(type(query) is str and len(query) <= 128 and '\x00' not in query)
            query.encode('utf-8')
            args['query'] = query.strip()
            _check(args['query'] or args['saved'])
    elif action == 'post':
        text = args['text']
        _check(type(text) is str and len(text) <= 4096 and '\x00' not in text)
        text.encode('utf-8')
        args['image'] = _image(args['image'])
        _check(text.strip() or args['image'])
    return action, args


def _members(db, space):
    return {row[0] for row in db.execute(
        'SELECT username FROM space_members WHERE space=?', (space,))}


def _check_capacity(db, user):
    count = db.execute('SELECT count(*) FROM space_members WHERE username=?', (user,)).fetchone()
    _check(count[0] < MAX_SPACES, 'limit')


def _list(db, user):
    rows = db.execute("""
        SELECT s.id,s.title,s.kind,s.owner,m.muted,
               (SELECT count(*) FROM space_members WHERE space=s.id),
               (SELECT count(*) FROM space_posts
                WHERE space=s.id AND id>m.seen AND sender!=m.username),
               p.id,p.sender,substr(p.body,1,120)
        FROM space_members m JOIN spaces s ON s.id=m.space
        LEFT JOIN space_posts p ON p.id=(SELECT max(id) FROM space_posts WHERE space=s.id)
        WHERE m.username=? ORDER BY p.id DESC,s.id DESC
    """, (user,))
    return {'spaces': [
        dict(id=space, title=title, kind=kind, owner=owner, muted=bool(muted),
             count=count, unread=unread, last=last or 0, sender=sender or '',
             preview=preview or ('Photo' if last else ''))
        for space, title, kind, owner, muted, count, unread, last, sender, preview in rows
    ]}, set()


def _create(db, user, args):
    title, kind, nonce = args['title'], args['kind'], args['nonce']
    old = db.execute('SELECT id,title,kind FROM spaces WHERE owner=? AND nonce=?',
                     (user, nonce)).fetchone()
    if old:
        _check(old[1:] == (title, kind), 'conflict')
        return {'id': old[0]}, set()
    _check_capacity(db, user)
    space = db.execute('INSERT INTO spaces(owner,title,kind,nonce) VALUES (?,?,?,?)',
                       (user, title, kind, nonce)).lastrowid
    db.execute('INSERT INTO space_members(space,username) VALUES (?,?)', (space, user))
    return {'id': space}, {user}


def _invite(db, space):
    now = int(time())
    db.execute('DELETE FROM space_invites WHERE expires<=?', (now,))
    count = db.execute('SELECT count(*) FROM space_invites WHERE space=?', (space,)).fetchone()
    _check(count[0] < MAX_MEMBERS and len(_members(db, space)) < MAX_MEMBERS, 'limit')
    code = secrets.token_urlsafe(32)
    db.execute('INSERT INTO space_invites VALUES (?,?,?)',
               (sha256(code.encode('ascii')).digest(), space, now + INVITE_TTL))
    return {'code': code}, set()


def _join(db, user, digest):
    row = db.execute('SELECT space FROM space_invites WHERE digest=? AND expires>?',
                     (digest, int(time()))).fetchone()
    _check(row, 'invalid_invite')
    space = row[0]
    members = _members(db, space)
    _check(user not in members, 'already_member')
    _check(len(members) < MAX_MEMBERS, 'limit')
    _check_capacity(db, user)
    db.execute('DELETE FROM space_invites WHERE digest=?', (digest,))
    db.execute("""
        INSERT INTO space_members(space,username,seen)
        SELECT ?,?,coalesce(max(id),0) FROM space_posts WHERE space=?
    """, (space, user, space))
    return {'id': space}, members | {user}


def _history(db, user, command):
    space, before = command['id'], command['before']
    query = command.get('query', '').casefold()
    saved = command.get('saved', False)
    if query:
        db.create_function('matches_text', 1, lambda value: query in value.casefold())
    filters = ['p.space=?']
    values = [user, space]
    if before:
        filters.append('p.id<?')
        values.append(before)
    if saved:
        filters.append('b.post IS NOT NULL')
    if query:
        filters.append('matches_text(p.body)')
    where = ' AND '.join(filters)
    rows = db.execute(f"""
        SELECT p.id,p.sender,p.body,p.stamp,p.image IS NOT NULL,b.post IS NOT NULL
        FROM space_posts p LEFT JOIN space_bookmarks b
        ON b.username=? AND b.space=p.space AND b.post=p.id
        WHERE {where} ORDER BY p.id DESC LIMIT ?
    """, (*values, PAGE_SIZE + 1)).fetchall()
    posts = [dict(id=mid, sender=sender, text=text, date=stamp,
                  image=bool(image), saved=bool(marked))
             for mid, sender, text, stamp, image, marked in reversed(rows[:PAGE_SIZE])]
    return {'posts': posts, 'more': len(rows) > PAGE_SIZE}, set()


def _bookmark(db, user, space, args):
    mid = args['post']
    _check(db.execute('SELECT 1 FROM space_posts WHERE space=? AND id=?',
                      (space, mid)).fetchone(), 'not_found')
    if args['saved']:
        db.execute('INSERT OR IGNORE INTO space_bookmarks VALUES (?,?,?)', (space, user, mid))
    else:
        db.execute('DELETE FROM space_bookmarks WHERE space=? AND username=? AND post=?',
                   (space, user, mid))
    return {'ok': True, 'saved': args['saved']}, {user}


def _post(db, user, space, args):
    nonce, body, image = args['nonce'], args['text'], args['image']
    old = db.execute('SELECT id,space,body,image FROM space_posts WHERE sender=? AND nonce=?',
                     (user, nonce)).fetchone()
    if old:
        _check(old[1:] == (space, body, image), 'conflict')
        return {'id': old[0]}, set()
    size = len(body.encode('utf-8')) + len(image or b'')
    changed = db.execute('UPDATE spaces SET used=used+? WHERE id=? AND used<=?',
                         (size, space, MAX_STORAGE - size))
    _check(changed.rowcount == 1, 'limit')
    mid = db.execute("""
        INSERT INTO space_posts(space,sender,nonce,body,image,stamp) VALUES (?,?,?,?,?,?)
    """, (space, user, nonce, body, image, int(time()))).lastrowid
    return {'id': mid}, _members(db, space)


class Spaces:
    def __init__(self, accounts):
        self.accounts = accounts
        with accounts._db() as db:
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS spaces (
                    id INTEGER PRIMARY KEY, owner TEXT NOT NULL REFERENCES users(username),
                    title TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('group','channel')),
                    nonce TEXT NOT NULL, used INTEGER NOT NULL DEFAULT 0, UNIQUE(owner,nonce));
                CREATE TABLE IF NOT EXISTS space_members (
                    space INTEGER NOT NULL REFERENCES spaces(id),
                    username TEXT NOT NULL REFERENCES users(username),
                    seen INTEGER NOT NULL DEFAULT 0, muted INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(space,username));
                CREATE INDEX IF NOT EXISTS space_user ON space_members(username);
                CREATE TABLE IF NOT EXISTS space_invites (
                    digest BLOB PRIMARY KEY, space INTEGER NOT NULL REFERENCES spaces(id),
                    expires INTEGER NOT NULL);
                CREATE INDEX IF NOT EXISTS space_invite_expiry ON space_invites(expires);
                CREATE INDEX IF NOT EXISTS space_invite_room ON space_invites(space);
                CREATE TABLE IF NOT EXISTS space_posts (
                    id INTEGER PRIMARY KEY, space INTEGER NOT NULL REFERENCES spaces(id),
                    sender TEXT NOT NULL REFERENCES users(username), nonce TEXT NOT NULL,
                    body TEXT NOT NULL, image BLOB, stamp INTEGER NOT NULL, UNIQUE(sender,nonce));
                CREATE INDEX IF NOT EXISTS space_history ON space_posts(space,id);
                CREATE TABLE IF NOT EXISTS space_bookmarks (
                    space INTEGER NOT NULL, username TEXT NOT NULL,
                    post INTEGER NOT NULL REFERENCES space_posts(id) ON DELETE CASCADE,
                    PRIMARY KEY(space,username,post),
                    FOREIGN KEY(space,username) REFERENCES space_members(space,username)
                    ON DELETE CASCADE);
            """)

    def request(self, username, command):
        try:
            _check(type(username) is str and NAME.fullmatch(username), 'denied')
            action, args = _parse(command)
            write = action not in ('list', 'history', 'members', 'image', 'search')
            with self.accounts._db(write=write) as db:
                if not write:
                    db.execute('BEGIN')
                _check(db.execute('SELECT 1 FROM users WHERE username=?', (username,)).fetchone(),
                       'denied')
                if action == 'list':
                    return _list(db, username)
                if action == 'create':
                    return _create(db, username, args)
                if action == 'join':
                    return _join(db, username, args['code'])
                return self._member_request(db, username, action, args)
        except _Rejected as error:
            return {'error': str(error)}, set()
        except UnicodeError:
            return {'error': 'invalid'}, set()
        except (AccountError, OSError):
            return {'error': 'unavailable'}, set()

    @staticmethod
    def _member_request(db, user, action, args):
        space = args['id']
        row = db.execute("""
            SELECT s.owner,s.kind FROM spaces s JOIN space_members m ON s.id=m.space
            WHERE s.id=? AND m.username=?
        """, (space, user)).fetchone()
        _check(row, 'denied')
        owner, kind = row
        if action in ('invite', 'remove'):
            _check(user == owner, 'denied')
        if action == 'invite':
            return _invite(db, space)
        if action == 'members':
            return {'members': [owner] + sorted(_members(db, space) - {owner})}, set()
        if action in ('remove', 'leave'):
            target = args.get('username', user)
            _check(target != owner, 'owner_required')
            members = _members(db, space)
            _check(target in members, 'not_found')
            db.execute('DELETE FROM space_members WHERE space=? AND username=?', (space, target))
            return {'ok': True}, members
        if action in ('history', 'search'):
            return _history(db, user, args)
        if action == 'bookmark':
            return _bookmark(db, user, space, args)
        if action == 'post':
            _check(kind == 'group' or user == owner, 'read_only')
            return _post(db, user, space, args)
        if action == 'image':
            row = db.execute('SELECT image FROM space_posts WHERE space=? AND id=?',
                             (space, args['post'])).fetchone()
            _check(row and row[0], 'not_found')
            return {'image': b64encode(row[0]).decode('ascii')}, set()
        if action == 'read':
            mid = args['through']
            if mid:
                _check(db.execute('SELECT 1 FROM space_posts WHERE space=? AND id=?',
                                  (space, mid)).fetchone(), 'not_found')
            changed = db.execute("""
                UPDATE space_members SET seen=? WHERE space=? AND username=? AND seen<?
            """, (mid, space, user, mid))
        else:
            _check(action == 'mute')
            muted = args['muted']
            changed = db.execute("""
                UPDATE space_members SET muted=? WHERE space=? AND username=? AND muted!=?
            """, (muted, space, user, muted))
        return {'ok': True}, {user} if changed.rowcount else set()
