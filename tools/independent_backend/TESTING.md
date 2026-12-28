# Desktop Chat test plan

The regression suite exercises account storage, TLS, the native login controller and message persistence. The end-to-end scenario opens the compiled Desktop application and uses the real forms, pinned conversation and composer. Both use disposable accounts. Never run them with real messages, a normal Telegram binary or a live account database.

## Run the regression suite

From the source root on Linux, use Python 3.10 or newer with SQLite, scrypt, TLS 1.3 and the OpenSSL command-line tool.

```sh
python3 -B -W error::ResourceWarning -m unittest discover -v -s tools/independent_backend
```

Expect a zero exit status and no unhandled asynchronous exceptions, tracebacks, leaked task warnings or resource warnings. Tests use temporary files, private Unix sockets and loopback. No SSH access is needed.

## Run the native end-to-end scenario

Build the [dedicated local client](README.md#build-and-run-on-linux-x86-64) with native sign-in support. Provide Xvfb, xauth, xdotool, xwd and the Desktop runtime libraries. Use a fresh authenticated X11 display with TCP listening disabled, 100% scale, English layout and the default fonts. The test refuses to use a regular desktop. Start from the repository root.

```sh
xvfb-run -a -s '-screen 0 2000x1050x24 -nolisten tcp -noreset' \
  python3 -B tools/independent_backend/e2e_desktop.py \
  --desktop out/Debug/Telegram --screenshots out/chat-checks
```

Omit `--screenshots` to avoid writing XWD captures. The script uses generated test credentials and the application’s own TLS controller. Authentication input is passed to the keystroke tool on standard input. The test deliberately drops one reply inside its own mock-failure server. The normal service has no failure switch.

Inspect the UI captures alongside the automated checks. Both chat views should have exactly one copy of each outgoing and incoming bubble in the correct direction. The first recovered view must show the text sent while the other participant was offline. The script asserts state transitions and database records. It does not perform optical text recognition.

For a connection audit on Linux, run the same scenario under `strace`. Trace the Python runner and its descendants inside the isolated display. This check applies to the disposable loopback scenario. A separately configured remote client also needs its SSH connection.

```sh
set -eu
umask 077
trace=$(mktemp)
trap 'rm -f "$trace"' EXIT
xvfb-run -a -s '-screen 0 2000x1050x24 -nolisten tcp -noreset' \
  strace -f -qq -e trace=connect,socket -o "$trace" \
  python3 -B tools/independent_backend/e2e_desktop.py --desktop out/Debug/Telegram
awk '/connect\(.*sa_family=AF_INET/ {
    attempts++
    if ($0 !~ /"127\.0\.0\.1"|"::1"/) { print; unexpected++ }
  }
  END { exit (!attempts || unexpected > 0) }' "$trace"
```

## Acceptance cases

| ID | Action | Required outcome | Coverage |
| --- | --- | --- | --- |
| REG-01 | Race two registrations with one code, then reuse it. | Exactly one succeeds. A duplicate username leaves the unused invitation available. | `test_accounts.py` |
| REG-02 | Enter a malformed handle, send short or oversized passphrases, or use expired codes. | Invalid inputs fail without creating an account. Password verifiers are salted. Invitation and session secrets are stored as digests. | `test_accounts.py`, `test_desktop_auth.py` |
| REG-03 | Fail login repeatedly, restart the store and retry. | The throttle persists until expiry. A later valid login succeeds. | `test_accounts.py` |
| REG-04 | Use a different certificate, supply an actor or pair ID, or change tokens on a connection. | The wrong certificate fails verification. Identity comes from a valid session. Other pairs’ contacts, messages, notifications and receipts stay isolated. | `test_hub.py` |
| REG-05 | Try a standard binary, the previous local build or the wrong socket actor. | Startup or the request fails. No automatic Telegram or local database fallback occurs. | `test_chat.py`, `test_desktop_auth.py`, `test_signin.py` |
| REG-06 | Cancel the waiting screen and log back in. Revoke a waiting session from another device. | The first token is revoked, the account survives and an expired wait returns to sign-in. | `test_desktop_auth.py` |
| REG-07 | Drop a reply after a committed send, stall both attempts, or return an explicit rejection. | The one permitted retry reuses the original body and ID, within one deadline. Rejections and unrelated methods are never retried automatically. | `test_delivery.py` |
| REG-08 | Send 60 texts as one account in one minute. Try one more and repeat the first send identifier. | The new text is rejected. The duplicate returns its original acknowledgment. | `test_desktop_auth.py` |
| REG-09 | Restart the service while a recipient is offline, catch up, acknowledge and restart again. | The missed message and its read receipt replay once. Both unread totals converge. | `test_delivery.py`, `test_desktop.py` |
| REG-10 | Drop one device or revoke every session of one username. | Only authorized sessions remain active. Already-open connections must revalidate. | `test_hub.py`, `test_signin.py`, `test_desktop_auth.py` |
| REG-11 | Start two launchers against a running service, retry with incomplete state, then let an idle service expire. | Existing keys and invitations survive, no extra process starts, incomplete state stays untouched and the idle listener closes. | `test_hub.py` |
| E2E-01 | Open Desktop with no actor. Try blank fields, an unknown account and a mismatched confirmation. | Local errors stay on the form. Rejected login creates no session. | Native scenario |
| E2E-02 | Register the first account, wait, then register its invited partner. | Waiting ends automatically. Each window shows its own account title and can open the paired contact. | Native scenario |
| E2E-03 | Send from the composer and lose the first acknowledgment after commit. Reply in the other window. | The client retries the same body. A single first message exists. Both read markers advance. The recipient gets a live notification. | Native scenario |
| E2E-04 | Close one window, send another text, restart the server, and sign both users back in. | One unread message persists until the recipient opens the thread. Three total messages remain, with no duplicate. | Native scenario |
| E2E-05 | Use **Sign out all devices** in a fresh window. | The selected user's existing window closes. The other user stays signed in. Normal shutdown leaves no sessions. | Native scenario |
| E2E-06 | Trace the native scenario and all its children while it runs on loopback. | At least one IP connection is attempted. Every IP destination is loopback. Any external target fails the check. | Connection audit |
| MAN-01 | Use the installed platform shortcut and generate invitations with the operator tool. | Only the operator can issue invitations. The app opens without a terminal prompt. Verify keyboard navigation, masked fields, Show/Hide, retry and closing during sign-in. | Manual on each target OS |

## Test data and deployment limits

- Use one private service directory per test deployment. Protect the operator account. Only the two members can access their pair through the service. The operator and anyone with filesystem access to the state can read all plaintext. No contact discovery beyond the paired user is provided.
- Message text, send identifiers, delivery events and account records remain until the test deployment is retired. Stop the service after a test campaign, close all clients, and remove the complete disposable state directory and any copies or backups. A logout revokes sessions only. Do not restore an account database separately from its room files.
- Each invitation expires after 24 hours and is single-use. Device tokens expire after 30 days. The service limits login attempts, concurrent password checks and sends. For suspected abuse, revoke affected sessions, restrict access to the private host and stop the test service as needed. Use separate deployments when testers must not share an operator.
- Transport uses TLS. Messages are readable by the server. A real-user pilot requires an independently reviewed end-to-end encryption design covering identity verification, device enrollment, key rotation, recovery and device removal. It also requires per-conversation deletion and retention enforcement, abuse reporting and blocking, and a documented operator access policy. These remain outside the synthetic test deployment.
