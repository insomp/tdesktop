CREATE TABLE backend_version (version integer PRIMARY KEY);
CREATE TABLE accounts (
    pair bigint NOT NULL REFERENCES pairs(pair),
    uid integer NOT NULL CHECK(uid IN (101,202)),
    pts integer NOT NULL CHECK(pts > 0),
    seen integer NOT NULL CHECK(seen >= 0),
    unread integer NOT NULL CHECK(unread >= 0),
    PRIMARY KEY(pair,uid)
);
CREATE TABLE messages (
    pair bigint NOT NULL, mid integer NOT NULL CHECK(mid > 0),
    src integer NOT NULL, dst integer NOT NULL CHECK(src <> dst),
    rid bigint, body text NOT NULL, stamp bigint NOT NULL,
    silent integer NOT NULL DEFAULT 0 CHECK(silent IN (0,1)),
    PRIMARY KEY(pair,mid), UNIQUE(pair,src,rid),
    FOREIGN KEY(pair,src) REFERENCES accounts(pair,uid),
    FOREIGN KEY(pair,dst) REFERENCES accounts(pair,uid)
);
CREATE INDEX messages_sender ON messages(pair,src,mid);
CREATE INDEX messages_destination ON messages(pair,dst,mid);
CREATE TABLE events (
    pair bigint NOT NULL, uid integer NOT NULL, pts integer NOT NULL,
    kind text NOT NULL CHECK(kind IN ('new','in','out')),
    mid integer NOT NULL, stamp bigint NOT NULL, unread integer NOT NULL CHECK(unread >= 0),
    PRIMARY KEY(pair,uid,pts),
    FOREIGN KEY(pair,uid) REFERENCES accounts(pair,uid),
    FOREIGN KEY(pair,mid) REFERENCES messages(pair,mid)
);
CREATE INDEX event_lookup ON events(pair,uid,mid,kind);
