# Operating the private Desktop service

This guide is for an operator on Linux. The [encrypted version](ENCRYPTED.md)
needs fresh service state. Client identity backups are the user's responsibility
and must remain separate from server backups. The preconfigured Windows shortcuts
already start a separate on-demand instance. Keep its directory and port
separate from the optional supervised service below. Never start both managers
on the same data. All listeners bind to 127.0.0.1. No public endpoint, firewall
change, privileged account or mobile client is required.

## Install as an unprivileged user service

Use a dedicated unprivileged account, Python 3.10 or newer with SQLite,
scrypt and TLS 1.3 support, the OpenSSL command-line tool and a systemd
user manager. From the repository root, install the code and unit for a
fresh deployment. The state directory must be empty at initialization.
Skip initialization when recovering a snapshot.

```sh
set -eu
umask 077
src=tools/independent_backend
app="$HOME/.local/lib/desktop-chat"
state="$HOME/.local/state/desktop-chat"
units="$HOME/.config/systemd/user"
install -d -m 700 "$app" "$units" "$HOME/.local/state"
for module in accounts bridge calls hub operations service spaces wire; do
    install -m 600 "$src/$module.py" "$app/$module.py"
done
install -m 600 "$src/desktop-chat.service" "$units/desktop-chat.service"
python3 -B "$app/hub.py" init --state "$state"
systemctl --user daemon-reload
systemctl --user enable --now desktop-chat.service
```

The unit uses a private file creation mask, resource limits, no core dumps,
a startup readiness check and bounded restarts after failure. A user manager
may stop at logout. Decide whether to provide a persistent manager under
the host's account policy. Keep the service code and state out of Git.
Issue account invitations privately using the existing [account procedure](ACCOUNTS.md).
Only the public certificate belongs on client machines.

## Readiness and maintenance

The following examples use the same shell variables as above. The readiness
command verifies the recorded certificate and hostname, the expected service
features and access to the account and bookmark schema. It reports remaining
certificate days as JSON. It does not access a microphone or place a call.

```sh
python3 -B "$app/operations.py" health --state "$state"
systemctl --user status desktop-chat.service
journalctl --user-unit=desktop-chat.service --since today
```

Monitor nonzero readiness exits, repeated restarts, disk use and certificate
expiry. Arrange a certificate change and client redistribution before expiry.
Keep the state, snapshots and any operator logs private. For a missing second
account, the following command issues a replacement code for the unregistered
slot of the named account's pair. The previous code becomes invalid. Use a
private console and replace the example username.

```sh
python3 -B "$app/operations.py" replace-invitation --state "$state" --username sample_user
```

## Take an offline snapshot

Schedule a maintenance window. Close clients, stop the service and disable
any alternate automatic start mechanism for the duration. A shared lock on
the account database covers the service and invitation changes. The snapshot
requires an exclusive lock. Earlier service versions lack this lock and must
also be stopped. Choose a new output directory each time.

```sh
umask 077
install -d -m 700 "$HOME/.local/state/chat-snapshots"
snapshot="$HOME/.local/state/chat-snapshots/$(date -u +%Y%m%dT%H%M%SZ)"
systemctl --user stop desktop-chat.service
python3 -B "$app/operations.py" backup --state "$state" --out "$snapshot"
systemctl --user start desktop-chat.service
```

If backup fails, preserve the original state. An incomplete directory has
no usable manifest. Resolve the cause and retry using another new directory,
or restart the original service if postponing the backup.

SQLite's backup API copies the account and room databases. The tool removes
session, login-attempt and invitation rows in the copy. It excludes the TLS
private key. Database checks and SHA-256 checksums help catch damaged files.
Checksums do not authenticate a snapshot. Use only trusted operator-controlled
snapshots. They include encrypted histories, photos, visible metadata, usernames and
password verifiers. Use protected storage, restrict access and apply an
explicit retention schedule.

## Recover to a new directory

Keep the same client service namespace when changing the server certificate.
Have each user retain their existing local key files. The operator cannot
recover them from the snapshot.

Stop the service before switching directories. Never overwrite the current
state. Choose an unused destination. The tool checks the file list and
checksums, generates a fresh certificate and key, restores all databases
and clears sessions and outstanding invitations. The original directory
remains available for rollback.

```sh
restored="$HOME/.local/state/desktop-chat-restored"
python3 -B "$app/operations.py" restore --snapshot "$snapshot" --out "$restored"
```

For cutover, point both the service and readiness commands at the restored
path in a private unit copy. Reload the user manager and start the service.
Verify readiness, distribute the new public certificate over a trusted
channel and sign in again. Issue fresh invitation codes where required.
For rollback, stop the service, restore the earlier unit paths and certificate
on clients, then restart. Changes made after the snapshot will not appear
in a recovered database.

## Scope

This is a single-process, single-host pilot with SQLite and an in-memory voice
relay. A restart ends active calls. The server accepts at most 64 simultaneous
TLS connections. A signed-in Desktop session can use five connections.
The unit is an optional deployment template. Before any real-user rollout,
complete the [deferred checks](TESTING.md), rehearse recovery on a disposable
host and resolve the privacy, capacity, key management and abuse-handling
requirements described in the test plan.
