# Chat with two registered accounts

This is an invitation-only test service for one-to-one text chat and [groups and channels](SPACES.md). It reuses the [local-only Linux Desktop build](README.md#build-and-run-on-linux-x86-64). Use Python 3.10 or later with SQLite, scrypt and TLS 1.3 support. The server also uses the OpenSSL command-line tool. Run the examples from the repository root. Use test accounts and messages only.

## Use the native sign-in screen

Read the [encryption and calls guide](ENCRYPTED.md) before registering. Install the client dependencies in a private Python environment with `python3 -m pip install -r tools/independent_backend/requirements-client.txt` when building from source. The configured Windows package includes these libraries. Use matching versions of the service, controller and Desktop client. The optional [operator guide](OPERATIONS.md) describes supervised startup and offline recovery.

Open the configured Desktop Chat shortcut. Choose **Create an account** and enter your username, invitation code and a unique test passphrase twice. The first person sees a waiting screen until the second joins. Choose **Use a different account** to leave the waiting screen. Your registered account remains available for later sign-in.

For an existing account, enter the username and passphrase and choose **Sign in**. The window title identifies your account. The conversation header identifies the other person. Select the pinned conversation, type plain text and press Enter. Ctrl+Q ends this session. To end every session of one account, open a fresh sign-in window and choose **Sign out all devices**.

The forms are part of the Desktop executable. The launcher receives each request over a private local socket. It opens the messaging socket after the service authenticates the account and confirms both memberships. The launcher keeps session tokens out of the Desktop command line and environment.

## Try both windows with disposable accounts

On a Linux test desktop with the local-only binary, this command starts a temporary loopback service, registers two sample accounts, signs both out, signs them back in and opens the two chat windows.

```sh
python3 -B tools/independent_backend/paired_demo.py --desktop out/Debug/Telegram
```

Select the pinned contact in each window. Type a plain-text message, press Enter and reply in the other window. Use Ctrl+Q in both windows to quit. This demo removes its temporary service state on normal exit. Isolate the client data directory as well when using disposable identities.

## Set up persistent accounts

On the server, choose a private Linux directory outside the checkout. Protect this directory and never put its contents in Git. Initialization creates a private server key and a self-signed certificate valid for one year. Run initialization only once. Keep the server command running while testing.

```sh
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

For a server on another machine, append `--ssh test-host` to each client command. Use an existing, verified OpenSSH alias with noninteractive authentication and permission to forward to the service. This uses [OpenSSH standard input and output forwarding](https://man.openbsd.org/ssh.1#W). From WSL with a Windows SSH alias, also pass `--windows-ssh`. The client checks the service certificate inside the tunnel. Select a different port with `--port` on both server and clients if needed. Never give a tester shell access to the server operator's account. The service directory includes protected account records, public keys, encrypted histories and readable metadata.

Use a username of 4–24 lowercase ASCII letters, digits or underscores starting with a letter. Choose a passphrase of 15–128 characters. The older terminal workflow in `signin.py` remains available for compatibility.

## What the service enforces

- Each session has a random token held in launcher memory. The server stores token and invite digests. It checks the token on each request and selects the actor and conversation database. Clients cannot supply a pair ID or choose another actor. A private Unix socket connects each Desktop process to its own launcher. The launcher carries the session over TLS 1.3.
- The account store derives password verifiers with a unique salt and [scrypt](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html#scrypt). Five failed attempts per username trigger throttling within a minute. The server also limits authentication attempts and concurrent password checks.
- Clean exit revokes that device's token. If connectivity fails during sign-out, use **Sign out all devices** after reconnecting. Otherwise tokens expire after 30 days. A rejected session closes the affected window.
- The service wakes connected members after writes. Desktop fetches changes using its update cursor, with a half-second fallback poll. Each pair has a separate SQLite file. Text, history, read state and retry identifiers persist across server restarts.
- If the reply to a send is lost, the client tries once more within a shared deadline using the same message identifier. A repeated request returns the stored result. If both attempts fail, check the history before manually resending.

## Limits

The matched encrypted client and service store ciphertext for messages and photos. Contact and conversation metadata remain visible. There is no public signup, password recovery, client key recovery or individual message deletion. Groups and channels support photos. Direct chat remains text-only. Use a dedicated state directory per test deployment. To retire a test, stop the service and remove its complete state and any backups. Keep the account database and conversation files together when restoring state.

This pilot assumes trusted devices and a trusted server operator. Do not use it for sensitive messages or expose the server on a public interface. Unsupported Desktop features can still appear in the UI, and their calls fail locally.

## Checks

See [the repeatable test plan](TESTING.md) for native UI acceptance tests, security boundaries and the service's test data policy.

```sh
python3 -B -m unittest discover -s tools/independent_backend
```

The tests cover invitations, expiry, password verification, session revocation, certificate rejection, cross-pair isolation, retry and restart behavior, plus the original offline protocol.
