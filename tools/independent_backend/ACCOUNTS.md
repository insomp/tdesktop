# Chat with two registered accounts

This is an invitation-only test service for one-to-one text chat. It reuses the [local-only Linux Desktop build](README.md#build-and-run-on-linux-x86-64). Use Python 3.10 or later with SQLite, scrypt and TLS 1.3 support. The server also uses the OpenSSL command-line tool. Run the examples from the repository root. Use test accounts and messages only.

## Try both windows

On a Linux test desktop with the local-only binary, this command starts a temporary loopback service, registers two sample accounts, signs both out, signs them back in and opens the two chat windows.

```sh
python3 -B tools/independent_backend/paired_demo.py --desktop out/Debug/Telegram
```

Select the pinned contact in each window. Type a plain-text message, press Enter and reply in the other window. Use Ctrl+Q in both windows to quit. This demo removes its temporary state when it exits normally.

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

On each Linux client, obtain **only** the server's public `server.pem` using a trusted channel. Keep the private key and database on the server. Start a terminal in the checkout. For a server on the same machine, use the following command with the correct path to the certificate.

```sh
python3 -B tools/independent_backend/signin.py register \
  --desktop out/Debug/Telegram --cert /path/to/server.pem
```

For a server on another machine, append `--ssh test-host` to each client command. Use an existing, verified OpenSSH alias with noninteractive authentication and permission to forward to the service. This uses [OpenSSH standard input and output forwarding](https://man.openbsd.org/ssh.1#W). From WSL with a Windows SSH alias, also pass `--windows-ssh`. The client checks the service certificate inside the tunnel. Select a different port with `--port` on both server and clients if needed. Never give a tester shell access to the server operator's account. Anyone who can read its data directory can read all histories.

Register in the terminal. Start your username with a lowercase letter, use 4–24 lowercase letters, digits or underscores, and choose a unique test passphrase of 15–128 characters. The first user waits for the other invitation. Once both have joined, each sees the other user's name and an empty pinned conversation in Desktop. The original binary labels its two window slots Ada and Bo. The signed-in account and its contact are identified in the terminal and in the app's profile and chat views.

Reopen the conversation later with `login`. To revoke all sessions belonging to the signed-in username, run `logout-all` and confirm your credentials.

```sh
python3 -B tools/independent_backend/signin.py login \
  --desktop out/Debug/Telegram --cert /path/to/server.pem
python3 -B tools/independent_backend/signin.py logout-all --cert /path/to/server.pem
```

## What the service enforces

- Each session has a random token held in launcher memory. The server stores token and invite digests. It checks the token on each request and selects the actor and conversation database. Clients cannot supply a pair ID or choose another actor. A private Unix socket connects each Desktop process to its own launcher. The launcher carries the session over TLS 1.3.
- The account store derives password verifiers with a unique salt and [scrypt](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html#scrypt). Five failed attempts per username trigger throttling within a minute. The server also limits authentication attempts and concurrent password checks.
- Clean exit revokes that device's token. If the client loses connectivity during sign-out, use `logout-all` after reconnecting. Otherwise tokens expire after 30 days. When an active client receives a session rejection, it closes its window. Desktop normally polls every half second.
- Each pair has a separate SQLite file. Text, history, read state and retry identifiers persist across server restarts. Retrying the same send with the same identifier is idempotent. If a connection fails before an acknowledgment, check the history before manually resending.

## Limits

The server stores readable messages until the operator removes the test state. There is no end-to-end encryption, public signup, password recovery, media, group chat or individual message deletion. Use a dedicated state directory per test deployment. To retire a test, stop the service and remove its complete state and any backups. Keep the account database and conversation files together when restoring state.

This pilot assumes trusted devices and a trusted server operator. Do not use it for sensitive messages or expose the server on a public interface. Unsupported Desktop features can still appear in the UI, and their calls fail locally.

## Checks

```sh
python3 -B -m unittest discover -s tools/independent_backend
```

The tests cover invitations, expiry, password verification, session revocation, certificate rejection, cross-pair isolation, retry and restart behavior, plus the original offline protocol.
