# Desktop Chat test plan

The suite runs against disposable PostgreSQL schemas and temporary client identities.
It covers the authenticated server, encrypted client protocol, offline wire fixtures,
migration and backup recovery. The native scenario drives the compiled Desktop UI.
Use a dedicated test database with permission to create schemas and synthetic data only.

## Run the regression suite

From the source root on Linux, use Python 3.10+, SQLite for import fixtures,
OpenSSL, and PostgreSQL 16. Configure the test role and Unix socket as in
[Operations](OPERATIONS.md). In an isolated Python environment, run the following.

```sh
export PGDATABASE=desktop_chat_test
python3 -m pip install -r tools/independent_backend/requirements-server.txt -r tools/independent_backend/requirements-client.txt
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

## Groups, channels and media

The native scenario covers creating, joining and posting to groups, channel
invitations, viewing a photo and saving a bookmark. Provide the GTK file picker
and its compiled GSettings schemas. The encrypted integration tests cover
authorization, transport, events and synthetic call media without a capture device.

| ID | Action | Expected result |
| --- | --- | --- |
| REG-12 | Exercise group and channel commands before completing registration, after sign-out and from an unrelated account. | The service denies access to data and writes. An ordinary membership denial leaves the signed-in account active. |
| REG-13 | Join from another account pair, race two uses of one invitation and try an expired code. | At most one new member joins per code. An expired or consumed code cannot add a member. Neither paired direct thread changes. |
| REG-14 | Replay the same post identifier and body after losing a reply, then change the body with the same identifier. | The original acknowledgment is stable. The changed request fails with a conflict. One post counts toward storage. |
| REG-15 | Attempt to post as a channel subscriber, remove the owner, retrieve a photo from another room or read history after leaving. | The service rejects each operation. Other authorized conversations remain usable. |
| REG-16 | Try oversized images, malformed JPEG framing, a 4,097-character message and a post exceeding the conversation quota. | The service rejects each before storing a post. Earlier history stays intact. |
| E2E-07 | Open Groups and channels from the main menu, create a group and use Copy code to invite two members. Send text in both directions and attach a photo. | All three members can post. Recipients can open and save the shared JPEG. Uninvited accounts have no access. |
| E2E-08 | Create a channel, invite a subscriber and publish a photo with a caption. Mute, publish, unmute and publish again while the subscriber views direct chat. | Subscriber has no composer. A muted post increases unread count silently. A subsequent unmuted post shows a clickable in-app banner. |
| E2E-09 | Send at least 33 messages, scroll back, then reopen and sign back in after restarting the disposable service. | Earlier history pages load in order. Membership, photos, mute settings and read positions persist. Reading at the bottom clears unread counts. |
| E2E-10 | Switch between two drafts, remove a member, leave from another account and revoke all sessions for the owner. | Draft text and photos stay in their own conversations. Removed conversations disappear. Revoked sessions close. |
| WIN-02 | Open the Windows invitation helper, cancel, reopen and confirm. Copy each account code in turn. | Cancel issues no invitations. Confirmation issues two distinct codes. Only the latest copy button indicates success, and each code pastes into its corresponding registration form. |

## Calls and service operations

Use disposable pairs, authorized microphones, two headsets and non-sensitive
speech. The native automated scenario checks ringing and decline. Use a separate
verification session for hardware capture, acoustic quality and sustained calls.

| ID | Action | Expected result |
| --- | --- | --- |
| REG-17 | Try a voice stream before login, with a revoked session and from an unrelated pair. Send old call IDs and bad or oversized frames. | Access stays within the authenticated pair. Stale frames do not reach another call. Bad frames terminate the offending stream without affecting other pairs. |
| REG-18 | Dial simultaneously. Answer on one of two receiving devices while the other tries to answer. Disconnect and sign out all devices mid-call. | Only one paired call connects. Only its endpoints receive audio. Other windows stop ringing. Audio stops on disconnect or revocation. |
| REG-19 | Save a post on one account, search a different room with the same words and replay a bookmark request after leaving. | Results and bookmarks remain scoped to membership and user. A removed member cannot read or bookmark posts. Rejoining does not recover old bookmarks. |
| E2E-11 | Call the paired user from the Calls menu. Answer on the other desktop, exchange speech, mute, unmute and hang up. | No microphone access before connection. Both sides hear each other. Mute closes input and keeps playback. End call releases devices on both desks. |
| E2E-12 | Try offline, declined, unanswered and cancelled calls. Remove microphone access, then retry after restoring it. | Each state is visible. A device error ends the call. The next explicit call can connect. Direct chat remains usable. |
| E2E-13 | Search across 33 or more posts, including a photo caption and mixed-case Unicode. Star and unstar results. Reopen the conversation after signing in again. | Pagination, Saved and All work. Filtering preserves drafts and unread state. Only the owner's account sees its saved posts. |
| OPS-01 | Start a disposable supervised instance. Check readiness with the correct certificate and an unrelated certificate. Exercise the restart policy in isolation. | Correct identity and schema pass. The unrelated certificate fails. The unit remains loopback-only and respects restart limits. |
| OPS-02 | Attempt a backup during service activity. Then stop, back up and restore to an unused directory. Try a damaged snapshot and an existing destination separately. | Live backup is refused. Recovery preserves accounts, histories and bookmarks, rotates TLS identity and invalidates old codes and sessions. Invalid recovery cannot overwrite the original. |

## Encrypted Desktop cases

Use separate identities and authorized devices for physical device checks.
Synthetic packets exercise encryption and signaling independently of drivers.

| ID | Action | Expected result |
| --- | --- | --- |
| ENC-01 | Register a pair, compare fingerprints out of band, restart, unlock and sign in. Try a clean user profile. | Each identity remains stable. A missing private key blocks chat without changing the stored public identity. |
| ENC-02 | Send a unique text and photo in direct and group contexts as supported. Inspect disposable service records and frames. | Direct messages, posts, photos and audio/video packets are encrypted. Clear search text stays local. No private key reaches the service. |
| ENC-03 | Introduce corrupted ciphertext, a different signing identity or an earlier-call frame in a disposable setup. | The client refuses substitution and rejects unauthenticated content. No plaintext downgrade occurs. |
| ENC-04 | Add and remove members around a bookmarked post. Search before and after the membership change. | Newly added members cannot decrypt earlier content. The sender confirms changed recipients. Former members receive no further content. |
| VID-01 | Place a paired video call, answer with audio, then enable and disable each camera. Deny camera access separately. | No video before opt-in. Camera-off removes the tile image. Capture failure leaves working audio connected. |
| VID-02 | Start a private group call, answer on two contacts, vary order, remove a participant and hang up. Try a channel and a seven-person group. | Each active peer has its own playback and tile. Removed users lose access. Two peers can remain in the call. Unsupported call targets are refused. |
| VID-03 | Close the call, disconnect the tunnel, sign out and revoke the account during separate sessions. | Capture stops and no media helper remains active. No frames are replayed after reconnect. |
| ENC-05 | Recover a service snapshot and reissue its public certificate, preserving each client identity directory. | A fresh login with the original local identity opens prior encrypted content. A service backup alone provides no client identity. |

## Test data and deployment limits

- Use one private service directory per test deployment. Protect the operator account. Only the two members can access their pair through the service. The operator has access to server metadata and encrypted history. Protect local client identity files separately. Usernames are also visible to fellow members of a group or channel.
- Message text, shared photos, send identifiers, delivery events and account records remain until the test deployment is retired. Stop the service after a test campaign, close all clients, and remove the complete disposable state directory and any copies or backups. A logout revokes sessions only. Do not restore an account database separately from its room files.
- Each invitation expires after 24 hours and is single-use. Device tokens expire after 30 days. The service limits login attempts, concurrent password checks and sends. For suspected abuse, revoke affected sessions, restrict access to the private host and stop the test service as needed. Use separate deployments when testers must not share an operator.
- Transport uses TLS. The encrypted build additionally protects content between clients. A real-user pilot requires an independently reviewed end-to-end encryption design covering identity verification, device enrollment, key rotation, recovery and device removal. It also requires per-conversation deletion and retention enforcement, abuse reporting and blocking, and a documented operator access policy. These remain outside the synthetic test deployment.

## PostgreSQL checks

| Suite | Coverage |
| --- | --- |
| `test_migrate.py` | SQLite source preservation, locked source, encrypted history, invitations, bookmarks, rollback, next IDs |
| `test_rooms.py` | Concurrent sends from both actors, identical message IDs across pairs, retries and independent read state |
| `test_accounts.py` | Race-safe invitation redemption, quotas and login throttling |
| `test_operations.py` | Consistent backup, restore, expiring secrets, replacement invitations and corruption rejection |
| `test_encrypted.py` | Local Desktop controller, TLS, identity pinning, protected media, membership changes and calls |
