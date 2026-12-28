# Encrypted Desktop preview

This build connects a local Telegram Desktop UI to the independent service.
Use matching client and server versions. Keep existing encrypted accounts
and histories by following the [PostgreSQL migration guide](OPERATIONS.md#import-an-existing-encrypted-sqlite-deployment).
Earlier plaintext histories stay with their original reader.

## Start a call

Open **Calls** from the main menu or press **Ctrl+Shift+K** to reach your paired
contact. In **Groups and channels**, select a private group and choose **Call**.
Choose voice or video. The recipient can answer with audio only, answer with
video or decline. Camera access requires an explicit choice on each side.
Use the camera button to switch video on or off during the call. Use **Mute**
for the microphone. Closing the call window ends your participation.

Private groups must have 2–6 members. Online, available members ring for up
to 30 seconds. Other invitees can answer while the call is in progress.
Only the first answering device per account connects. If the caller leaves,
pending invitations end. When someone leaves,
participants can keep talking while at least two remain. Channels do not
support calls. The server checks group membership during the call. Membership
changes can end the call if the group falls outside the supported size.

Use headsets. There is no application-level echo cancellation. On this Windows
setup the Linux client uses WSLg audio and starts a Windows PowerShell 5.1
camera helper when you opt in. The helper uses the first available color
camera and transfers bounded JPEG frames over a local pipe. Camera access
depends on the Windows privacy and script settings. Audio can continue if
capture fails. On a native Linux client, install FFmpeg and give the user
access to the default V4L2 camera. Video targets about 10 frames per second
at up to 320 × 240. No application recording or voicemail is provided.

## Check identities

Open **Encryption keys** from the main menu for the direct pair. In a group
or channel choose **Manage** and **Encryption keys**. Each person can select
their own username and share their fingerprint over an independently trusted
channel. Select the other person's username and paste that fingerprint to
compare. Check both directions. Repeat this for other group participants.
A fingerprint is public. Never share the identity file or your passphrase.

The client remembers public keys on first use and rejects later substitutions.
An initial key supplied by the service is not independently trusted until you
compare it. Do not send or call if fingerprints differ or there are unexpected
participants. Review the recipient list before sending group posts. The client
requests confirmation for the first multi-person post of a session and when
recipients change. The service controls membership and call invitations.
Check the fingerprints separately to verify identities.

## Content and metadata

- The local controller uses [PyNaCl](https://pynacl.readthedocs.io/en/latest/).
  It generates a local Ed25519 signing key and converts the keys for Curve25519
  encryption using the library. A fresh random SecretBox key encrypts each
  message, photo or media packet. A sealed box wraps that key for each
  recipient, including the sender. An Ed25519 signature covers the envelope,
  sender and context. The client checks the signature before opening the
  sealed key. Call media also has a sequence number checked per sender and
  media type in a live call.
- Direct text is encrypted in the local bridge before the normal message RPC.
  Group and channel text, captions and photos are encrypted before upload.
  Search decrypts pages on the client and keeps the query local. Searching
  long histories can take time. New members cannot decrypt messages for
  which they were never recipients. Previously authorized recipients can
  retain copies. Removing a member cannot retract content already delivered.
- The service stores users, public keys, direct histories by pair, groups,
  channels, posts and photos in a private PostgreSQL schema. The client's local
  SQLite file holds contact key pins. Message and photo contents are ciphertext. The
  server still sees usernames, public keys, titles, membership, invitations
  during use, message sizes, timestamps, read state, bookmark associations,
  call signaling and traffic patterns. It relays encrypted call media in
  memory. Login still uses a password over the existing TLS channel.
- Endpoint storage, the local UI, the camera helper and decrypted media are
  inside the trust boundary. This design does not provide forward secrecy,
  post-compromise recovery, key transparency, independently authenticated
  group membership or a complete defense against server replay or omission.
  It has not had an independent security review. Use synthetic data.

## Preserve the client identity

The Linux client stores its encrypted identity file and contact pins under
`$XDG_DATA_HOME/desktop-chat`, defaulting to
`~/.local/share/desktop-chat`. Each service namespace (host alias and port)
and username has its own directory. On WSL these are in the Linux user
profile. The private seed is protected with an Argon2id password-derived key
and SecretBox. Keep the directory private and restrict it to its owner.
During registration the server receives your public key and login password.
It does not receive your private key. Keep identity backups away from the
service operator as well.

Close all clients before making a protected, offline copy of the complete
client identity directory. Keep it separate from the service and its backups.
To use a different device, restore the directory privately under the same
service namespace before signing in. Preserve Linux permissions and ownership.
The current version supports one identity per account. It has no automatic
device enrollment or password reset. Losing the key or passphrase can make
the account and history inaccessible. A server backup cannot replace the
client identity.

## Build and operation

Use the dedicated [local-only build](README.md#build-and-run-on-linux-x86-64)
and install the dependencies from `requirements-client.txt` in a private
Python 3.10+ client environment. The configured Windows folder already includes
the CPython 3.10 x86-64 packages for Ubuntu 22.04. The server requires PostgreSQL,
the dependencies in `requirements-server.txt` and OpenSSL. Keep the service
on loopback. See the [operator guide](OPERATIONS.md) for setup and recovery
and the [test plan](TESTING.md) for regression and end-to-end scenarios.
