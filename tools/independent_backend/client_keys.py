"""Client-only identity storage and authenticated, per-recipient envelopes."""
from base64 import b64decode, b64encode
from contextlib import closing
from hashlib import sha256
import os
from pathlib import Path
import re
import sqlite3
import stat
from struct import pack

from nacl.exceptions import CryptoError
from nacl.public import SealedBox
from nacl.pwhash import argon2id
from nacl.secret import SecretBox
from nacl.signing import SigningKey, VerifyKey
from nacl.utils import random


NAME = re.compile('[a-z][a-z0-9_]{3,23}')
MAGIC = b'DCE1'
ENTRY = 32 + 80
HEADER = 64 + len(MAGIC) + 2


class IdentityError(ValueError):
    pass


def _name(value):
    if not isinstance(value, str) or not NAME.fullmatch(value):
        raise IdentityError('Invalid account name')
    return value


def _key_dir(namespace, user):
    base = Path(os.environ.get('XDG_DATA_HOME') or Path.home() / '.local/share')
    if not base.is_absolute():
        raise IdentityError('Use an absolute application data directory')
    root = base / 'desktop-chat' / sha256(namespace.encode()).hexdigest()[:24] / _name(user)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise IdentityError('Expected a private identity directory')
    return root


def _unlock(password, salt):
    return SecretBox(argon2id.kdf(SecretBox.KEY_SIZE, password.encode('utf-8'), salt,
                                  opslimit=argon2id.OPSLIMIT_INTERACTIVE,
                                  memlimit=argon2id.MEMLIMIT_INTERACTIVE))


def _identity(root, password, public):
    if public is None:
        signing = SigningKey.generate()
        path = root / ('identity-' + bytes(signing.verify_key).hex() + '.bin')
        salt = random(argon2id.SALTBYTES)
        payload = salt + _unlock(password, salt).encrypt(bytes(signing))
        temp = root / ('.new-' + random(16).hex())
        try:
            with temp.open('xb') as out:
                os.fchmod(out.fileno(), 0o600)
                out.write(payload)
                out.flush()
                os.fsync(out.fileno())
            try:
                os.link(temp, path)
                return signing
            except FileExistsError:
                raise IdentityError('Identity already exists') from None
        finally:
            temp.unlink(missing_ok=True)
    if not isinstance(public, str) or not re.fullmatch('[0-9a-f]{64}', public):
        raise IdentityError('Missing identity')
    path = root / ('identity-' + public + '.bin')
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or info.st_size != argon2id.SALTBYTES + 72):
            raise IdentityError('Invalid local identity file')
        data = path.read_bytes()
        box = _unlock(password, data[:argon2id.SALTBYTES])
        return SigningKey(box.decrypt(data[argon2id.SALTBYTES:]))
    except (OSError, CryptoError, ValueError) as exc:
        raise IdentityError('Restore the original local identity and use its passphrase') from exc


class ClientKeys:
    def __init__(self, namespace, username, password, public=None):
        self.username, self.peer = _name(username), None
        root = _key_dir(namespace, username)
        self._sign = _identity(root, password, public)
        self._verify = self._sign.verify_key
        self.public = bytes(self._verify).hex()
        if public is not None and self.public != public:
            raise IdentityError('Local key does not match this account')
        self._box = SealedBox(self._sign.to_curve25519_private_key())
        self._pins = root / 'contacts.sqlite3'
        self._contacts = {username: self._verify}
        self._boxes = {username: SealedBox(self._verify.to_curve25519_public_key())}
        with closing(sqlite3.connect(self._pins)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS contacts (name TEXT PRIMARY KEY, key TEXT UNIQUE)')

    def pin(self, name, public):
        _name(name)
        if not isinstance(public, str) or not re.fullmatch('[0-9a-f]{64}', public):
            raise IdentityError('Missing public key')
        if name in self._contacts:
            if bytes(self._contacts[name]).hex() != public:
                raise IdentityError('Identity changed')
            return
        if public == self.public:
            raise IdentityError('Duplicate identity')
        try:
            verify = VerifyKey(bytes.fromhex(public))
            box = SealedBox(verify.to_curve25519_public_key())
            with closing(sqlite3.connect(self._pins)) as db, db:
                db.execute('INSERT OR IGNORE INTO contacts VALUES (?,?)', (name, public))
                row = db.execute('SELECT key FROM contacts WHERE name=?', (name,)).fetchone()
                if row != (public,):
                    raise IdentityError('Contact identity changed')
        except (CryptoError, sqlite3.Error, ValueError) as exc:
            raise IdentityError('Could not verify contact identity') from exc
        self._contacts[name] = verify
        self._boxes[name] = box

    def fingerprints(self, names):
        return {name: sha256(bytes(self._contacts[name])).hexdigest().upper() for name in names}

    def _context(self, context, sender):
        return b'DesktopChat/v1\x00' + _name(sender).encode() + b'\x00' + context.encode() + b'\x00'

    def seal(self, context, plaintext, recipients):
        names = sorted(set(recipients) | {self.username})
        if not 1 <= len(names) <= 256 or not all(n in self._contacts for n in names):
            raise IdentityError('Unrecognized recipient')
        key = random(SecretBox.KEY_SIZE)
        entries = b''.join(bytes(self._contacts[n]) + self._boxes[n].encrypt(key) for n in names)
        body = MAGIC + pack('>H', len(names)) + entries + SecretBox(key).encrypt(plaintext)
        signature = self._sign.sign(self._context(context, self.username) + body).signature
        return b64encode(signature + body).decode('ascii')

    def open(self, context, ciphertext, sender):
        if sender not in self._contacts or not isinstance(ciphertext, str):
            raise IdentityError('Unknown sender')
        try:
            packet = b64decode(ciphertext, validate=True)
            count = int.from_bytes(packet[68:70], 'big')
            end = HEADER + count * ENTRY
            if packet[64:68] != MAGIC or not 1 <= count <= 256 or len(packet) < end + 40:
                raise IdentityError('Malformed envelope')
            self._contacts[sender].verify(self._context(context, sender) + packet[64:], packet[:64])
            for pos in range(HEADER, end, ENTRY):
                if packet[pos:pos + 32] == bytes(self._verify):
                    key = self._box.decrypt(packet[pos + 32:pos + ENTRY])
                    return SecretBox(key).decrypt(packet[end:])
        except (ValueError, CryptoError) as exc:
            raise IdentityError('Envelope authentication failed') from exc
        raise IdentityError('This device was not a recipient')
