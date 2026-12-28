# Offline two-account fixture

For registration, sign-in, isolated histories, TLS and session revocation, use the [account service](ACCOUNTS.md). The instructions below cover the original unauthenticated fixture and the Desktop binary shared by both modes.

Use the **local build** to open two copies of the real Desktop UI. Ada (101) and Bo (202) share one conversation. Click the other person's name, type a short plain-text message and press Enter. The other window checks for changes every half second. Open the conversation there to send a read receipt, then reply.

Use only synthetic messages. Anyone with access to the database or an actor's socket can act as that account. The service stores plaintext. It has no account authentication or end-to-end encryption. Attachments, formatting, replies to specific messages, group chats, real contacts, calling and most settings are outside this prototype. Unsupported requests fail locally.

## Build and run on Linux x86-64

Use a fresh checkout of `independent-backend` with its submodules, Python 3.10+ with SQLite, and the [Desktop Linux build environment](../../docs/building-linux.md). Run the following from the source root inside the build environment. Use a dedicated output directory or checkout so a regular build cannot be mistaken for this one.

```sh
python3 -B Telegram/configure.py -D CMAKE_CONFIGURATION_TYPES=Debug \
  -D 'CMAKE_C_FLAGS_DEBUG=-O0 -g0' -D 'CMAKE_CXX_FLAGS_DEBUG=-O0 -g0' \
  -D TDESKTOP_LOCAL_LAB=ON
cmake --build out --config Debug --target Telegram
```

In a Linux graphical session, use the launcher from the same branch.

```sh
python3 -B tools/independent_backend/chat.py --desktop out/Debug/Telegram
```

The launcher checks for markers from the dedicated build before starting either window. An ordinary Desktop build still connects to Telegram. The local build starts with fresh temporary profiles and no Telegram credentials, data center connections, automatic updates or crash uploads. On Linux it also refuses to start if it cannot block IPv4 and IPv6 socket creation in the client and its child processes. The setting applies only to those processes.

The first launch seeds a single read welcome message. History stays in `local-chat/messages.sqlite3` next to the binary. Choose a different, unused `--database /absolute/path/messages.sqlite3` to start fresh. To run just one window, add `--actor 101` or `--actor 202`. Close the app fully before restarting. Each launch discards the temporary UI profile on clean shutdown.

## Separate backend process

For a test with an independent service, create a private directory in the Linux filesystem. Start two listeners as the same OS user on the backend machine. Each pins its own actor and uses the same database. Keep both running.

```sh
dir=$(mktemp -d)
echo "$dir"
python3 -B tools/independent_backend/serve.py --database "$dir/chat.db" --actor 101 --socket "$dir/ada.sock" &
python3 -B tools/independent_backend/serve.py --database "$dir/chat.db" --actor 202 --socket "$dir/bo.sock" &
```

To test on the same host, open both clients against the sockets.

```sh
python3 -B tools/independent_backend/chat.py --desktop out/Debug/Telegram --actor 101 --socket "$dir/ada.sock" &
python3 -B tools/independent_backend/chat.py --desktop out/Debug/Telegram --actor 202 --socket "$dir/bo.sock"
```

For **two trusted Linux machines** with existing SSH access, use [OpenSSH local socket forwarding](https://man.openbsd.org/ssh.1#L) outside Desktop. On Ada's machine, replace `test-host` with the SSH host and `/absolute/backend/dir` with the printed directory on that host. Use an unused socket path in a private directory and leave the SSH session open.

```sh
client=$(mktemp -d)
echo "$client"
ssh -N -o ExitOnForwardFailure=yes -L "$client/chat.sock:/absolute/backend/dir/ada.sock" test-host
```

In another terminal, set `client` to the printed local directory and run the following. On Bo's computer, repeat using `bo.sock` and actor `202`. The server opens no public TCP port. This assumes trusted testers with access to their respective sockets. It provides no user registration or protection against someone with access to the other socket or the shared database.

```sh
python3 -B tools/independent_backend/chat.py --desktop out/Debug/Telegram --actor 101 --socket "$client/chat.sock"
```

## Run the Python tests

From the repository root, use Python 3.10 or newer with SQLite. No packages from PyPI are needed. On Windows, substitute `python` for `python3`.

```sh
python3 -B -m unittest discover -s tools/independent_backend -v
```

This checks the in-memory service, retry behavior, snapshots, read boundaries, malformed requests and the actual child-process protocol. For a narrated simulation, run `python3 -B tools/independent_backend/demo.py`. These two commands do not compile or run C++.

## Run the native test on Linux

The small build needs a C++20 compiler, Python 3.10+, Bash, the Qt 6 Core development files, Microsoft GSL and range-v3. On Ubuntu the relevant packages include `clang`, `python3`, `qt6-base-dev`, `libmsgsl-dev` and `librange-v3-dev`. From a checkout of this branch, run the following.

```sh
git submodule update --init --depth 1 Telegram/lib_base Telegram/lib_rpl Telegram/lib_tl
CXX=clang++ bash tools/independent_backend/run_linux.sh
```

The script uses the checkout’s `api.tl`, `mtproto.tl` and generator. It builds in `out/independent-backend` by default. An optional directory argument changes the build location. Use `QT_PREFIX` to select a custom Qt prefix. The standalone build supplies only the assertion logger in place of the full application’s logging integration.

A successful run prints the following line and exits with status zero.

```text
PASS: dialogs, retry, delivery, history, lookup and read receipt.
```

### With an existing full Desktop build tree

The same test is an optional CMake target. In a checkout already configured for Desktop development, build `test_independent_backend` in Debug. Run the binary with the Python executable and the path to a trusted copy of `bridge.py`. A multi-configuration generator may put the binary under an extra `Debug` directory.

```sh
cmake --build out --config Debug --target test_independent_backend
out/test_independent_backend/test_independent_backend python3 tools/independent_backend/bridge.py
```

## What crosses the process boundary

| Step | Request | What the native test verifies |
| --- | --- | --- |
| Open a test session | `messages.getDialogFilters`, `messages.getPinnedDialogs`, `updates.getState` | One default filter, no pins or unread messages, and rejection of unknown fixture IDs. |
| Send a text and retry it | `messages.sendMessage` | Both replies identify the same message at the same update position. |
| Catch up | `updates.getDifference` | The recipient sees the sent text exactly once. |
| Populate the chat list | `messages.getDialogs` | One conversation has the expected top message and unread count. |
| Reopen the text | `messages.getHistory`, `messages.getMessages` | The two lookups return the same message. |
| Mark it read | `messages.readHistory`, `updates.getState`, `updates.getDifference` | The count drops to zero and the sender receives a read receipt. |

[IndependentBackend](../../Telegram/SourceFiles/mtproto/independent_backend.h) accepts a local pipe and a typed request. It serializes the boxed request and only accepts a complete, correctly typed reply. It stops using a pipe after a framing or decoding failure or timeout. The [native test](../../Telegram/SourceFiles/tests/test_independent_backend.cpp) owns the child process and uses the adapter synchronously, outside the desktop event loop.

The [bridge](bridge.py) reads a fixture ID, a space and hexadecimal TL bytes on each line. It writes `OK <hex>` or `ERR <code>`. With no arguments the low-level test shares one in-memory database. The UI runs a [worker](../../Telegram/SourceFiles/mtproto/local_lab.cpp) per client and dispatches typed responses through Desktop's existing callbacks. The worker launches the bridge with a fixed actor and a shared SQLite file or a local socket. It never falls back to a Telegram data center.

## Delivery limits

Two sends with the same actor and random ID identify the same message. If the service commits a send but the connection breaks before the acknowledgment, the client can show a failed send even though the other user received it. Check the conversation before sending the same text again. The test backend handles just one direct chat, the first main-folder page and a subset of TL flags.
