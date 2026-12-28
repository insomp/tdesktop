"""Persistent text and update history scoped to one pair."""
from contextlib import contextmanager
import sqlite3
import time
import wire as w


class Lab:
    def __init__(self, path=':memory:', clock=time.time, *, welcome=False, pinned=False,
                 sends_per_minute=None, encrypted=False):
        if encrypted and welcome:
            raise ValueError('encrypted rooms cannot add a plaintext welcome message')
        self.encrypted = encrypted
        self.sends_per_minute = sends_per_minute
        self.pinned = pinned
        self.clock = clock
        self.pair = 1
        self.db = db = sqlite3.connect(path)
        db.row_factory = sqlite3.Row
        with db:
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS messages (
                    mid INTEGER PRIMARY KEY, src INTEGER, dst INTEGER, rid INTEGER,
                    body TEXT, stamp INTEGER, silent INTEGER DEFAULT 0, UNIQUE(src,rid));
                CREATE TABLE IF NOT EXISTS accounts (
                    uid INTEGER PRIMARY KEY, pts INTEGER, seen INTEGER, unread INTEGER);
                CREATE TABLE IF NOT EXISTS events (
                    uid INTEGER, pts INTEGER, kind TEXT, mid INTEGER, stamp INTEGER,
                    unread INTEGER, PRIMARY KEY(uid,pts));
            """)
            if 'silent' not in {row['name'] for row in db.execute('PRAGMA table_info(messages)')}:
                db.execute('ALTER TABLE messages ADD COLUMN silent INTEGER DEFAULT 0')
            db.executemany("INSERT OR IGNORE INTO accounts(uid,pts,seen,unread) VALUES (?,1,0,0)",
                           [(uid,) for uid in w.PEOPLE])
            # The offline fixture has one pair. Keep pre-migration fixture files usable.
            for table in ('messages', 'accounts', 'events'):
                if 'pair' not in {r['name'] for r in db.execute(f'PRAGMA table_info({table})')}:
                    db.execute(f'ALTER TABLE {table} ADD COLUMN pair INTEGER DEFAULT 1')
            if welcome and not db.execute('SELECT 1 FROM messages LIMIT 1').fetchone():
                now = int(clock())
                self._send(202, 101, 'Welcome to the local chat.', None, now)
                self._read(101, 202, 0, now)

    def close(self):
        self.db.close()

    @contextmanager
    def _transaction(self, write):
        with self.db:
            self.db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield

    def _execute(self, sql, args):
        # This adapter is used only by the single-pair, offline SQLite fixture.
        return self.db.execute(sql.replace('%s', '?'), args)

    def _account(self, uid):
        return self._execute('SELECT * FROM accounts WHERE pair=%s AND uid=%s', (self.pair, uid)).fetchone()

    def _event(self, uid, kind, mid, stamp):
        self._execute('UPDATE accounts SET pts=pts+1 WHERE pair=%s AND uid=%s', (self.pair, uid))
        a = self._account(uid)
        self._execute('INSERT INTO events(pair,uid,pts,kind,mid,stamp,unread) VALUES (%s,%s,%s,%s,%s,%s,%s)',
                        (self.pair, uid, a['pts'], kind, mid, stamp, a['unread']))
        return a['pts']

    def _send(self, actor, dst, body, rid, now, silent=False):
        old = self._execute('SELECT * FROM messages WHERE pair=%s AND src=%s AND rid=%s',
                              (self.pair, actor, rid)).fetchone()
        if old:
            if old['dst'] != dst or old['body'] != body or old['silent'] != silent:
                raise ValueError('conflicting random_id')
            mid, now = old['mid'], old['stamp']
            pts = self._execute(
                "SELECT pts FROM events WHERE pair=%s AND uid=%s AND mid=%s AND kind='new'",
                (self.pair, actor, mid)).fetchone()['pts']
        else:
            if self.sends_per_minute:
                cutoff = self._execute(
                    'SELECT stamp FROM messages WHERE pair=%s AND src=%s ORDER BY mid DESC LIMIT 1 OFFSET %s',
                    (self.pair, actor, self.sends_per_minute - 1)).fetchone()
                if cutoff and cutoff['stamp'] > now - 60:
                    raise PermissionError('send rate exceeded')
            # The transaction holds this pair's writer lock through event insertion.
            mid = self._execute(
                'SELECT coalesce(max(mid),0)+1 AS next_id FROM messages WHERE pair=%s',
                (self.pair,)).fetchone()['next_id']
            self._execute(
                'INSERT INTO messages(pair,mid,src,dst,rid,body,stamp,silent) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)',
                (self.pair, mid, actor, dst, rid, body, now, int(silent)))
            self._execute('UPDATE accounts SET unread=unread+1 WHERE pair=%s AND uid=%s', (self.pair, dst))
            pts = self._event(actor, 'new', mid, now)
            self._event(dst, 'new', mid, now)
        return w.tag(w.SENT) + w.ints(2, mid, pts, 1, now)

    def _read(self, actor, other, upto, now):
        if upto < 0:
            raise ValueError('invalid read boundary')
        mid = self._execute(
            'SELECT max(mid) AS last_id FROM messages WHERE pair=%s AND dst=%s AND src=%s AND (mid<=%s OR %s=0)',
            (self.pair, actor, other, upto, upto)).fetchone()['last_id'] or 0
        a = self._account(actor)
        if mid <= a['seen']:
            return w.tag(w.AFFECTED) + w.ints(a['pts'], 0)
        self._execute("""UPDATE accounts SET seen=%s, unread=(
            SELECT count(*) FROM messages WHERE pair=%s AND dst=%s AND mid>%s) WHERE pair=%s AND uid=%s""",
                        (mid, self.pair, actor, mid, self.pair, actor))
        pts = self._event(actor, 'in', mid, now)
        self._event(other, 'out', mid, now)
        return w.tag(w.AFFECTED) + w.ints(pts, 1)

    def _history(self, actor, other, offset, date, add, limit, high, low):
        scope = ' FROM messages WHERE pair=%s AND ((src=%s AND dst=%s) OR (src=%s AND dst=%s))'
        args = (self.pair, actor, other, other, actor)
        total = self._execute('SELECT count(*) AS n' + scope, args).fetchone()['n']
        start = add
        if offset or date:
            boundary = ' AND mid>=%s' if offset else ' AND stamp>=%s'
            start += self._execute('SELECT count(*) AS n' + scope + boundary,
                                     args + (offset or date,)).fetchone()['n']
        length = max(0, limit + min(0, start))
        rows = self._execute('SELECT *' + scope + ' ORDER BY mid DESC LIMIT %s OFFSET %s',
                               args + (length, max(0, start))).fetchall()
        rows = [m for m in rows if m['mid'] > low and (not high or m['mid'] < high)]
        head = w.tag(w.HISTORY) if len(rows) == total else w.tag(w.PAGE) + w.ints(0, total)
        return (head + w.vector(w.message(actor, m, encrypted=self.encrypted) for m in rows)
                + w.vector() + w.vector() + w.users(actor))

    def _dialogs(self, actor):
        top = self._execute(
            'SELECT * FROM messages WHERE pair=%s AND (src=%s OR dst=%s) ORDER BY mid DESC LIMIT 1',
            (self.pair, actor, actor)).fetchone()
        if not top and not self.pinned:
            return w.vector() * 4
        other = 303 - actor
        account = self._account(actor)
        return w.dialogs(actor, other, top, account['seen'], self._account(other)['seen'],
                         account['unread'], pinned=self.pinned, encrypted=self.encrypted)

    def _lookup(self, actor, ids):
        results = []
        for mid in ids:
            row = self._execute(
                'SELECT * FROM messages WHERE pair=%s AND mid=%s AND (src=%s OR dst=%s)',
                (self.pair, mid, actor, actor)).fetchone()
            results.append(w.message(actor, row, encrypted=self.encrypted) if row
                           else w.tag(w.EMPTY_MESSAGE) + w.ints(0, mid))
        return w.tag(w.HISTORY) + w.vector(results) + w.vector() + w.vector() + w.users(actor)

    def _sync(self, actor, cursor, now):
        remote = self._account(actor)['pts']
        gap = remote - cursor.pts
        if gap < 0:
            raise ValueError('client ahead of fixture state')
        if not gap:
            return w.tag(w.EMPTY) + w.ints(now, 0)
        if cursor.total is not None and gap > cursor.total:
            return w.tag(w.TOO_LONG) + w.ints(remote)
        rows = self._execute("""SELECT e.*, m.src, m.dst, m.body, m.silent
            FROM events e JOIN messages m USING(pair,mid)
            WHERE e.pair=%s AND e.uid=%s AND pts>%s ORDER BY pts LIMIT %s""",
            (self.pair, actor, cursor.pts, cursor.limit)).fetchall()
        new, receipts = [], []
        for event in rows:
            mid, pts = event['mid'], event['pts']
            if event['kind'] == 'new':
                new.append(w.message(actor, event, encrypted=self.encrypted))
            elif event['kind'] == 'in':
                receipts.append(w.tag(w.INBOX) + w.ints(0) + w.peer(event['src'])
                                + w.ints(mid, event['unread'], pts, 1))
            else:
                receipts.append(w.tag(w.OUTBOX) + w.peer(event['dst']) + w.ints(mid, pts, 1))
        last = rows[-1]
        more = last['pts'] < remote
        state = w.state(last['pts'], last['stamp'] if more else now, last['unread'])
        return (w.tag(w.SLICE if more else w.DIFFERENCE) + w.ints(0)
                + w.vector(new) + w.vector() + w.vector(receipts)
                + w.vector() + w.users(actor) + state)

    def call(self, actor, request):
        """The caller must choose the actor and database before invoking this method."""
        if actor not in w.PEOPLE:
            raise PermissionError('unknown fixture actor')
        r = w.Reader(request)
        op = r.u32()
        with self._transaction(op in (w.SEND, w.READ)):
            now = int(self.clock())
            if op in (w.GET_STATE, w.GET_PINNED_DIALOGS, w.GET_PEER_DIALOGS):
                include = self.pinned
                if op == w.GET_PEER_DIALOGS:
                    include = w.peer_dialogs(r, actor)
                elif op == w.GET_PINNED_DIALOGS and r.i32() != 0:
                    raise ValueError('only the main folder is supported')
                r.finish()
                a = self._account(actor)
                state = w.state(a['pts'], now, a['unread'])
                if op == w.GET_STATE:
                    return state
                data = self._dialogs(actor) if include else w.vector() * 4
                return w.tag(w.PEER_DIALOGS) + w.ints(0) + data + state
            if op == w.GET_DIALOGS:
                exclude_pinned = w.check_dialogs(r)
                data = w.vector() * 4 if self.pinned and exclude_pinned else self._dialogs(actor)
                return w.tag(w.DIALOGS) + w.ints(0) + data
            if op == w.GET_DIALOG_FILTERS:
                r.finish()
                return w.tag(w.DIALOG_FILTERS) + w.ints(0) + w.vector([w.tag(w.DEFAULT_FILTER)])
            if op == w.SEND:
                flags, other, body, rid = w.decode_send(r, actor, encrypted=self.encrypted)
                return self._send(actor, other, body, rid, now, silent=bool(flags & 32))
            if op == w.GET_HISTORY:
                other = r.other(actor)
                offset, date, add, limit, high, low = (r.i32() for _ in range(6))
                r.i64()
                r.finish()
                if min(offset, date, high, low) < 0 or not 1 <= limit <= 100:
                    raise ValueError('invalid history offset or limit')
                return self._history(actor, other, offset, date, add, limit, high, low)
            if op in (w.LOOKUP, w.LOOKUP_ANDROID):
                return self._lookup(actor, w.decode_ids(r, op))
            if op == w.READ:
                other, upto = r.other(actor), r.i32()
                r.finish()
                return self._read(actor, other, upto, now)
            if op in (w.DIFF, w.DIFF_ANDROID):
                return self._sync(actor, w.decode_difference(r, op), now)
            return w.directory(actor, op, r)
