"""Start two isolated instances of the local-only Telegram Desktop build."""
import argparse
from contextlib import closing
import mmap
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

from service import Lab


HERE = Path(__file__).resolve().parent
ACTORS = {'101': 'Ada', '202': 'Bo'}


def check_binary(binary):
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise ValueError(f'No executable at {binary}')
    with binary.open('rb') as stream, mmap.mmap(
            stream.fileno(), 0, access=mmap.ACCESS_READ) as image:
        for marker in (b'TDESKTOP_LAB_ACTOR', b'TDESKTOP_LAB_BRIDGE', b'TDESKTOP_LAB_DB'):
            if image.find(marker) == -1:
                raise ValueError('Choose a Desktop build made with -DTDESKTOP_LOCAL_LAB=ON.')


def desktop_env(actor, database=None, endpoint=None):
    return dict(os.environ, TDESKTOP_LAB_ACTOR=str(actor),
                TDESKTOP_LAB_DB='' if endpoint else str(database),
                TDESKTOP_LAB_SOCKET=str(endpoint) if endpoint else '',
                TDESKTOP_LAB_PYTHON=str(Path(sys.executable).absolute()),
                TDESKTOP_LAB_BRIDGE=str(HERE / 'bridge.py'))


def run(binary, database, actors, endpoint=None):
    check_binary(binary)
    if endpoint is None:
        database.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not database.exists():
            database.touch(mode=0o600)
        with closing(Lab(database, welcome=True)):
            pass
    elif not endpoint.is_socket():
        raise ValueError(f'No backend socket at {endpoint}')
    children = {}
    try:
        for actor in actors:
            env = desktop_env(actor, database, endpoint)
            print(f'Starting {ACTORS[actor]} with {endpoint or database}', flush=True)
            children[actor] = subprocess.Popen([str(binary)], env=env)
        while children:
            for actor, child in list(children.items()):
                status = child.poll()
                if status is not None:
                    del children[actor]
                    if status:
                        raise RuntimeError(f'{ACTORS[actor]} exited with status {status}')
            time.sleep(0.2)
    finally:
        for child in children.values():
            if child.poll() is None:
                child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--desktop', type=Path, required=True,
                        help='path to the trusted local-only Desktop executable')
    target = parser.add_mutually_exclusive_group()
    target.add_argument('--database', type=Path,
                        help='SQLite file for synthetic chat history (unencrypted)')
    target.add_argument('--socket', type=Path,
                        help='Unix socket for one actor on a separate backend')
    parser.add_argument('--actor', choices=ACTORS, help='open only Ada (101) or Bo (202)')
    args = parser.parse_args()
    if args.socket and not args.actor:
        parser.error('--socket requires --actor')
    binary = args.desktop.resolve()
    database = args.database or (binary.parent / 'local-chat' / 'messages.sqlite3')
    try:
        run(binary, database.resolve(), [args.actor] if args.actor else ACTORS,
            args.socket.resolve() if args.socket else None)
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f'{exc}\n')
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == '__main__':
    sys.exit(main())
