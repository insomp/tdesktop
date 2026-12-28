# Connect Desktop to the local test backend

This branch exercises a private text conversation using **Telegram Desktop’s own generated C++ types**. The native test launches a Python child process, sends binary TL requests through its standard input and parses the replies with the client’s generated response classes. The test never starts Telegram’s launcher, reads a profile or opens a network listener.

The normal desktop executable is unchanged. It still uses Telegram’s network. No production account, phone number, API key or session file belongs in this test.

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

The [bridge](bridge.py) reads a fixture ID, a space and hexadecimal TL bytes on each line. It writes `OK <hex>` or `ERR <code>`. The two synthetic IDs are 101 and 202. This is test selection with **no authentication**. Both actors share one in-memory database, which disappears on process exit. Requests support only a subset of flags, one direct chat, the first main-folder page and pull-based synchronization.

## Before connecting the main window

The next step is to give a separate test profile its own session lifecycle and asynchronous request routing. Preserve cancellation and typed callbacks, disable Telegram discovery and update fallbacks for that profile, then connect a chat list and composer. Verify no external traffic before using any real data. A deployed service would also need authenticated accounts, conversation permissions, durable storage, encrypted transport and a reviewed message privacy design.
