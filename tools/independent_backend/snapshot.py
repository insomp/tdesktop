"""Portable PostgreSQL snapshot layout, ordered by foreign-key dependencies."""
from psycopg import sql


# Only durable state belongs here. The schema version is set by create_schema.
# Invitations, active sessions and login attempts must not survive recovery.
COLUMNS = {
    'pairs': ('pair',),
    'users': ('username', 'pair', 'actor', 'salt', 'verifier'),
    'identities': ('username', 'public'),
    'spaces': ('id', 'owner', 'title', 'kind', 'nonce', 'used'),
    'space_members': ('space', 'username', 'seen', 'muted'),
    'space_posts': ('id', 'space', 'sender', 'nonce', 'body', 'image', 'stamp'),
    'space_bookmarks': ('space', 'username', 'post'),
    'accounts': ('pair', 'uid', 'pts', 'seen', 'unread'),
    'messages': ('pair', 'mid', 'src', 'dst', 'rid', 'body', 'stamp', 'silent'),
    'events': ('pair', 'uid', 'pts', 'kind', 'mid', 'stamp', 'unread'),
}
TABLES = tuple(COLUMNS)


def reset_sequences(db):
    """Run only when populating a freshly created schema with explicit IDs."""
    for table, column in (('pairs', 'pair'), ('spaces', 'id'), ('space_posts', 'id')):
        db.execute(sql.SQL("""
            SELECT setval(pg_get_serial_sequence(%s, %s), coalesce(max({0}), 1),
                          max({0}) IS NOT NULL) FROM {1}
        """).format(sql.Identifier(column), sql.Identifier(table)), (table, column))
