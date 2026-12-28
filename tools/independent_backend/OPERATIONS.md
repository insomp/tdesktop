# Operating the private Desktop service

The authenticated service uses PostgreSQL for accounts, direct conversations,
groups and channels. Calls use an in-memory relay. The service listens on
127.0.0.1 and supports one server process per deployment. Use synthetic data
for this preview. The configured Windows shortcuts already manage a separate
on-demand service. Run only one manager against a given deployment.

## Prepare the database and application

Use a dedicated unprivileged Linux account and a **dedicated UTF-8 PostgreSQL
database**. The matching PostgreSQL role needs CONNECT and CREATE on that
database to create and own its private schemas. Provision the database and
role before setup. Use a local Unix socket with peer authentication. Keep
database access private on the service host.

Set `PGDATABASE` for all server and operator commands. Standard libpq settings
such as `PGHOST`, `PGPORT` and `PGUSER` select the socket, port and role.
Use the same settings for the user unit and operator shell. Keep credentials
out of these examples, launchers, Git, command lines and client packages.

The example uses the default PostgreSQL port, a user systemd manager,
Python 3.10+ with venv, SQLite, scrypt and TLS 1.3, and the OpenSSL command
line. From the repository root, adjust the database and socket names to
match your installation. The unit reads the private configuration file below.

```sh
set -eu
umask 077
src=tools/independent_backend
app="$HOME/.local/lib/desktop-chat-pg"
state="$HOME/.local/state/desktop-chat-pg"
config="$HOME/.config/desktop-chat"
units="$HOME/.config/systemd/user"
unit=desktop-chat-pg.service
mkdir -p "$app" "$config" "$units" "$HOME/.local/state"
export PGDATABASE=desktop_chat PGHOST=/var/run/postgresql
(set -C; printf 'PGDATABASE=%s\nPGHOST=%s\n' "$PGDATABASE" "$PGHOST" > "$config/postgres.env")
python3 -m venv "$app/venv"
py="$app/venv/bin/python"
"$py" -m pip install -r "$src/requirements-server.txt"
for module in accounts bridge calls database hub migrate operations rooms service snapshot spaces wire; do
    install -m 600 "$src/$module.py" "$app/$module.py"
done
install -m 600 "$src/account_schema.sql" "$src/room_schema.sql" "$app/"
install -m 600 "$src/desktop-chat.service" "$units/$unit"
```

Choose one way to prepare a new state directory. The private `database`
file identifies a schema in the selected database. Copying that file alone
cannot recover the data. Each successful initialization, import or restore
creates a separate schema and TLS certificate.

## New deployment

For an empty deployment run the following once. Skip this for an import
or restore.

```sh
"$py" -B "$app/hub.py" init --state "$state"
```

## Import an existing encrypted SQLite deployment

Close clients and stop the old service, including automatic launchers.
Retain its application, state and protected backup for rollback. Keep each
client's original local identity directory on that device. Confirm that the
source includes the complete `accounts.sqlite3` and `rooms/` tree. A missing
room file is treated as a pair that never started messaging. Resolve any
pending SQLite journals or WAL files with the original deployment first.

Use an unused destination outside the source directory, on the existing
service host. Replace the example source with the actual encrypted state path.

```sh
old="$HOME/.local/state/desktop-chat"
"$py" -B "$app/migrate.py" --state "$old" --out "$state"
```

The importer reads the source under an exclusive maintenance lock, checks
SQLite integrity and imports accounts, password verifiers, public keys,
invitations, throttle records, encrypted histories, photos, bookmarks,
memberships, read state and events. It checks row counts, resets generated
IDs and reports imported counts as JSON. Review the counts before cutover.
Sessions stay in the earlier database. Users sign in again. Accounts without
client identities and earlier plaintext conversations need their original
reader. The importer cannot recover missing client keys or encrypt old chats.

## Start and verify

The unit expects `~/.local/state/desktop-chat-pg` and port 17443. If either
changes, update both commands in the installed unit. Preserve the clients'
original host alias and port so they can find their identity files. Stop any
previous service on this port first.

```sh
systemctl --user daemon-reload
systemctl --user enable --now "$unit"
"$py" -B "$app/operations.py" health --state "$state"
systemctl --user status "$unit"
```

Health checks the pinned TLS endpoint and database readiness and reports
remaining certificate days. Monitor disk usage, certificate expiry and
restarts. Share only the new public `server.pem` over a trusted channel.
Sign in with a test pair and verify message history before resuming use.
For rollback stop the new service and restore the earlier launcher, endpoint
and certificate. Writes made after cutover remain in PostgreSQL.

Issue account codes privately. The second command replaces the unused
invitation of an incomplete pair. Substitute the registered username.

```sh
"$py" -B "$app/hub.py" invite --state "$state"
"$py" -B "$app/operations.py" replace-invitation --state "$state" --username sample_user
```

## Offline snapshots and recovery

Stop clients, service and automatic launchers before backup. Use a new
snapshot directory each time. The exclusive maintenance lock prevents
overlap with the supervised server and invitation changes.

```sh
snapshot="$HOME/.local/state/chat-$(date -u +%Y%m%dT%H%M%SZ)"
systemctl --user stop "$unit"
"$py" -B "$app/operations.py" backup --state "$state" --out "$snapshot"
systemctl --user start "$unit"
```

A single PostgreSQL read transaction exports ten durable tables as COPY
text files. A versioned manifest records SHA-256 checksums. The snapshot
excludes sessions, invitations, login attempts and the TLS private key.
Protect the complete directory. It contains password verifiers, public
keys, encrypted content and visible metadata. Checksums detect corruption
but cannot authenticate a snapshot. Use only trusted operator-owned copies.

Restore into a new directory and schema. Stop the active service before
switching to the recovered state. Adjust both installed unit state paths
before starting the restored service.

```sh
restored="$HOME/.local/state/desktop-chat-recovered"
"$py" -B "$app/operations.py" restore --snapshot "$snapshot" --out "$restored"
```

A failed import or restore can leave an unpublished directory. Keep the
original service state intact and retry with a new destination. For recovery,
follow the start and verification steps with `state="$restored"`. Distribute
the new public certificate, have users sign in again and reissue invitations.
Client identities require separate private backups as described in the
[encrypted Desktop guide](ENCRYPTED.md).
