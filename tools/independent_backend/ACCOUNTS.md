# Chat with two registered accounts

The invitation-only [PostgreSQL service](OPERATIONS.md) supports paired
text chat, [groups and channels](SPACES.md) and [calls](ENCRYPTED.md).
Use the matching [local-only Linux Desktop build](README.md#build-and-run-on-linux-x86-64).
Run the examples from the repository root with test accounts and messages.

## Use the native sign-in screen

Read the [encryption and calls guide](ENCRYPTED.md) before registering. Install the client dependencies in a private Python environment with `python3 -m pip install -r tools/independent_backend/requirements-client.txt` when building from source. The configured Windows package includes these libraries. Use matching versions of the service, controller and Desktop client. The [operator guide](OPERATIONS.md) covers database provisioning, encrypted SQLite migration, supervised startup and offline recovery.

Open the configured Desktop Chat shortcut. Choose **Create an account** and enter your username, invitation code and a unique test passphrase twice. The first person sees a waiting screen until the second joins. Choose **Use a different account** to leave the waiting screen. Your registered account remains available for later sign-in.

For an existing account, enter the username and passphrase and choose **Sign in**. The window title identifies your account. The conversation header identifies the other person. Select the pinned conversation, type plain text and press Enter. Ctrl+Q ends this session. To end every session of one account, open a fresh sign-in window and choose **Sign out all devices**.

The forms are part of the Desktop executable. The launcher receives each request over a private local socket. It opens the messaging socket after the service authenticates the account and confirms both memberships. The launcher keeps session tokens out of the Desktop command line and environment.

## Try both windows with disposable accounts

On a Linux test desktop use a disposable PostgreSQL database, set
`PGDATABASE` and `PGHOST` as in the [operator guide](OPERATIONS.md), and
activate a private Python environment with both client and server dependencies.
The demo starts a loopback service, registers two sample accounts, signs them
out and back in, and opens two chat windows.

```sh
python3 -B tools/independent_backend/paired_demo.py --desktop out/Debug/Telegram
```

Select the pinned contact in each window. Type a message, press Enter and reply in the other window. Use Ctrl+Q in both windows to quit. The demo removes its temporary PostgreSQL schema, service state and isolated client data on normal exit.

## Set up persistent accounts

For a fresh foreground service, provision PostgreSQL on the server as in
the [operator guide](OPERATIONS.md). Use Python 3.10+ with scrypt, SQLite and
TLS 1.3, the OpenSSL command line and a private virtual environment. Set the
same libpq variables and activate the environment in each operator terminal.
Keep the database and private service files on that host. Initialization
creates a private PostgreSQL schema, key and one-year certificate. Use the
[migration procedure](OPERATIONS.md#import-an-existing-encrypted-sqlite-deployment)
for existing encrypted accounts.

```sh
export PGDATABASE=desktop_chat PGHOST=/var/run/postgresql
python3 -m pip install -r tools/independent_backend/requirements-server.txt
state="$HOME/desktop-chat-test"
python3 -B tools/independent_backend/hub.py init --state "$state"
python3 -B tools/independent_backend/hub.py serve --state "$state"
```

The server binds to 127.0.0.1 on port 17443. In another server terminal, issue a pair of one-time invitations. Give each tester a different code in private. Codes expire after 24 hours. Each fresh pair of codes creates a separate conversation.

```sh
python3 -B tools/independent_backend/hub.py invite --state "$HOME/desktop-chat-test"
```

For operator-managed startup, the alternate `ensure` command initializes an empty private state directory, starts a loopback service if necessary and checks its TLS identity. The default idle timeout for that service is 1,800 seconds. The foreground `serve` command above keeps running until stopped unless an idle timeout is supplied.

```sh
python3 -B tools/independent_backend/hub.py ensure --state "$HOME/desktop-chat-test" --idle 1800
```

On each Linux client, obtain **only** the server's public `server.pem` using a trusted channel. Keep the private key and database on the server. Configure the following launcher as a desktop shortcut with absolute paths. It opens the native sign-in screen and requires a current local-only build.

```sh
python3 -B tools/independent_backend/desktop.py \
  --desktop out/Debug/Telegram --cert /path/to/server.pem
```

For a server on another machine, append `--ssh test-host` to each client command. Use an existing, verified OpenSSH alias with noninteractive authentication and permission to forward to the service. This uses [OpenSSH standard input and output forwarding](https://man.openbsd.org/ssh.1#W). From WSL with a Windows SSH alias, also pass `--windows-ssh`. The client checks the service certificate inside the tunnel. Select a different port with `--port` on both server and clients if needed. Never give a tester shell access to the server operator's account. The private state directory holds the TLS key and schema binding. PostgreSQL holds account records, encrypted histories and readable metadata.

Use a username of 4–24 lowercase ASCII letters, digits or underscores starting with a letter. Choose a passphrase of 15–128 characters. The older terminal workflow in `signin.py` remains available for compatibility.

## What the service enforces

- Each session has a random token held in launcher memory. The server stores token and invite digests. It checks the token on each request and selects the actor and pair. Clients cannot supply a pair ID or choose another actor. A private Unix socket connects each Desktop process to its own launcher. The launcher carries the session over TLS 1.3.
- The account store derives password verifiers with a unique salt and [scrypt](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html#scrypt). Five failed attempts per username trigger throttling within a minute. The server also limits authentication attempts and concurrent password checks.
- Clean exit revokes that device's token. If connectivity fails during sign-out, use **Sign out all devices** after reconnecting. Otherwise tokens expire after 30 days. A rejected session closes the affected window.
- The service wakes connected members after writes. Desktop fetches changes using its update cursor, with a half-second fallback poll. PostgreSQL scopes direct messages and update cursors by pair. Text, history, read state and retry identifiers persist across server restarts.
- If the reply to a send is lost, the client tries once more within a shared deadline using the same message identifier. A repeated request returns the stored result. If both attempts fail, check the history before manually resending.

## Limits

The matched encrypted client and service store ciphertext for messages and photos. Contact and conversation metadata remain visible. There is no public signup, password recovery, client key recovery or individual message deletion. Groups and channels support photos. Direct chat remains text-only. Use a dedicated state directory per test deployment. Track each deployment’s private schema and state directory together. Use [offline snapshots](OPERATIONS.md#offline-snapshots-and-recovery) for recovery.

This pilot assumes trusted devices and a trusted server operator. Do not use it for sensitive messages or expose the server on a public interface. Unsupported Desktop features can still appear in the UI, and their calls fail locally.

## Checks

See [the test plan](TESTING.md) for the regression and Desktop end-to-end
scenarios. Use a separate disposable PostgreSQL database and client identity
directory for testing.
