import os
import sqlite3
import tempfile
import unittest

# Isolate the bot's module-level SQLite connection from any real deployment data.
_TEST_DIR = tempfile.TemporaryDirectory()
os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_ID", "10001")
os.environ.setdefault("CHANNEL_ID", "-1001234567890")
os.environ["DB_PATH"] = os.path.join(_TEST_DIR.name, "test.sqlite3")

from bot import clear_session, get_session, get_status, save_session, set_user


class PersistentWorkflowTests(unittest.TestCase):
    def test_in_progress_submission_survives_database_reopen(self):
        user_id = 700001
        payload = {"dob": "2000-01-02", "license_file_id": "file-id"}
        save_session(user_id, "selfie", payload)

        # A second SQLite connection simulates a process restart.
        conn = sqlite3.connect(os.environ["DB_PATH"])
        row = conn.execute(
            "SELECT stage,payload FROM sessions WHERE user_id=?", (user_id,)
        ).fetchone()
        conn.close()

        self.assertEqual(row[0], "selfie")
        self.assertIn('"dob": "2000-01-02"', row[1])
        self.assertIn('"license_file_id": "file-id"', row[1])
        clear_session(user_id)

    def test_clearing_session_removes_temporary_data(self):
        user_id = 700002
        save_session(user_id, "dob", {"dob": "2000-01-02"})
        clear_session(user_id)
        self.assertEqual(get_session(user_id), (None, {}))

    def test_approval_status_survives_database_reopen(self):
        user_id = 700003
        set_user(user_id, "approved", source="trusted_exception")
        conn = sqlite3.connect(os.environ["DB_PATH"])
        row = conn.execute(
            "SELECT status,source FROM users WHERE user_id=?", (user_id,)
        ).fetchone()
        conn.close()
        self.assertEqual(row, ("approved", "trusted_exception"))
        self.assertEqual(get_status(user_id), "approved")


if __name__ == "__main__":
    unittest.main()
