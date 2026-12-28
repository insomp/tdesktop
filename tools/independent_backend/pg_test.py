"""Private disposable schema and local client key store for a single test."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from database import drop_schema, schema_name
from hub import initialize


def new_state(case):
    tmp = TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    folder = Path(tmp.name)
    env = patch.dict(os.environ, XDG_DATA_HOME=str(folder / 'keys'))
    env.start()
    case.addCleanup(env.stop)
    root = folder / 'state'
    initialize(root)
    case.addCleanup(drop_schema, schema_name(root))
    return root
