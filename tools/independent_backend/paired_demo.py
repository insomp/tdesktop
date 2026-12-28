"""Try two authenticated Desktop windows with disposable accounts and history."""
import argparse
import asyncio
import os
from pathlib import Path
import secrets
import tempfile

from chat import check_binary
from hub import Hub, initialize
from database import drop_schema, schema_name
from signin import Connection, open_desktop


async def demo(binary, root):
    check_binary(binary)
    hub = Hub(root)
    async with await hub.start(0) as server:
        port = server.sockets[0].getsockname()[1]
        clients = []
        tasks = []
        try:
            for name, invite in zip(('maya_demo', 'noah_demo'), hub.accounts.new_pair()):
                signup = Connection(root / 'server.pem', port)
                password = secrets.token_urlsafe(25)
                try:
                    await signup.request('register', username=name, password=password, invite=invite)
                finally:
                    await signup.finish()
                client = Connection(root / 'server.pem', port)
                clients.append(client)
                await client.request('login', username=name, password=password)
                del password
            print('Temporary accounts. Closing both windows discards this conversation.',
                  flush=True)
            tasks = [asyncio.create_task(open_desktop(client, binary)) for client in clients]
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.gather(*(client.finish() for client in clients))
            hub.disconnect()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--desktop', required=True, type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix='td-pairs-') as folder:
        root = Path(folder) / 'state'
        os.environ['XDG_DATA_HOME'] = str(Path(folder) / 'keys')
        initialize(root)
        try:
            asyncio.run(demo(args.desktop.resolve(), root))
        except KeyboardInterrupt:
            pass
        finally:
            drop_schema(schema_name(root))


if __name__ == '__main__':
    main()
