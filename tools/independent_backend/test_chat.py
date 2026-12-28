from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

import chat


class LauncherTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.binary = self.directory / 'Desktop'
        self.database = self.directory / 'local chat' / 'messages.db'
        self.binary.write_bytes(b'TDESKTOP_LAB_ACTOR\0TDESKTOP_LAB_BRIDGE\0TDESKTOP_LAB_DB')
        self.binary.chmod(0o700)

    @patch('chat.subprocess.Popen')
    def test_regular_binary_is_rejected_before_opening_database(self, popen):
        with self.assertRaisesRegex(ValueError, 'TDESKTOP_LOCAL_LAB'):
            chat.run(Path(sys.executable), self.database, chat.ACTORS)
        self.assertFalse(self.database.exists())
        popen.assert_not_called()

    @patch('chat.subprocess.Popen')
    def test_launch_two_windows_and_reopen_only_one(self, popen):
        popen.return_value.poll.return_value = 0
        with patch.dict('os.environ', TDESKTOP_LAB_SOCKET='wrong.sock'):
            chat.run(self.binary, self.database, chat.ACTORS)
            chat.run(self.binary, self.database, ['202'])
        actors = []
        for call in popen.call_args_list:
            self.assertEqual(call.args[0], [str(self.binary)])
            env = call.kwargs['env']
            self.assertEqual(env['TDESKTOP_LAB_DB'], str(self.database))
            self.assertEqual(env['TDESKTOP_LAB_SOCKET'], '')
            self.assertTrue(Path(env['TDESKTOP_LAB_BRIDGE']).is_file())
            actors.append(env['TDESKTOP_LAB_ACTOR'])
        self.assertEqual(actors, ['101', '202', '202'])
        db = sqlite3.connect(self.database)
        self.addCleanup(db.close)
        self.assertEqual(db.execute('SELECT count(*) FROM messages').fetchone(), (1,))

    @patch('chat.subprocess.Popen')
    def test_invalid_socket_has_no_database_fallback(self, popen):
        with self.assertRaisesRegex(ValueError, 'socket'):
            chat.run(self.binary, self.database, ['101'], self.directory / 'missing.sock')
        self.assertFalse(self.database.exists())
        popen.assert_not_called()


if __name__ == '__main__':
    unittest.main()
