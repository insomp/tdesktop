"""Authenticated PostgreSQL implementation of the paired Desktop wire protocol."""
from contextlib import contextmanager
import time

from psycopg.rows import dict_row

from database import transaction
from service import Lab


class Room(Lab):
    def __init__(self, root, pair):
        self.root, self.pair = root, pair
        self.encrypted = self.pinned = True
        self.clock = time.time
        self.sends_per_minute = 60
        self.db = None

    @contextmanager
    def _transaction(self, write):
        with transaction(self.root, write=write) as db:
            if write:
                # Serialize both actors' counters and idempotency checks for this pair only.
                if not db.execute('SELECT pair FROM pairs WHERE pair=%s FOR UPDATE',
                                  (self.pair,)).fetchone():
                    raise PermissionError('Unknown pair')
            db.row_factory = dict_row
            self.db = db
            try:
                yield
            finally:
                self.db = None

    def _execute(self, sql, args):
        return self.db.execute(sql, args)

    def close(self):
        # Each RPC has already closed its transaction and connection.
        pass
