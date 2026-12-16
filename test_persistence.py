import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace

from telegram.error import TelegramError

# Isolate the bot's module-level SQLite connection from any real deployment data.
_TEST_DIR = tempfile.TemporaryDirectory()
os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_ID", "10001")
os.environ.setdefault("CHANNEL_ID", "-1001234567890")
os.environ.setdefault("ALLOW_SQLITE", "true")
os.environ["DB_PATH"] = os.path.join(_TEST_DIR.name, "test.sqlite3")

from bot import (audit, clear_session, db, delete_message_tracked, enqueue_deletion, expire_pending_applications, expire_sessions, get_session, get_status, retry_deletions, save_session, set_user)


def open_secondary_connection():
    if os.environ.get("DATABASE_URL"):
        import psycopg
        from psycopg.rows import dict_row
        return psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row)
    return sqlite3.connect(os.environ["DB_PATH"])


def secondary_execute(connection, sql, params=()):
    if os.environ.get("DATABASE_URL"):
        sql = sql.replace("?", "%s")
    return connection.execute(sql, params)


class PersistentWorkflowTests(unittest.TestCase):
    def test_in_progress_submission_survives_database_reopen(self):
        user_id = 700001
        payload = {"dob": "2000-01-02", "license_file_id": "file-id"}
        save_session(user_id, "selfie", payload)

        # A second SQLite connection simulates a process restart.
        conn = open_secondary_connection()
        row = secondary_execute(
            conn, "SELECT stage,payload FROM sessions WHERE user_id=?", (user_id,)
        ).fetchone()
        conn.close()

        stage, payload = (row["stage"], row["payload"]) if isinstance(row, dict) else row
        self.assertEqual(stage, "selfie")
        self.assertIn('"dob": "2000-01-02"', payload)
        self.assertIn('"license_file_id": "file-id"', payload)
        clear_session(user_id)

    def test_clearing_session_removes_temporary_data(self):
        user_id = 700002
        save_session(user_id, "dob", {"dob": "2000-01-02"})
        clear_session(user_id)
        self.assertEqual(get_session(user_id), (None, {}))

    def test_approval_status_survives_database_reopen(self):
        user_id = 700003
        set_user(user_id, "approved", source="trusted_exception")
        conn = open_secondary_connection()
        row = secondary_execute(
            conn, "SELECT status,source FROM users WHERE user_id=?", (user_id,)
        ).fetchone()
        conn.close()
        if isinstance(row, dict):
            self.assertEqual((row["status"], row["source"]), ("approved", "trusted_exception"))
        else:
            self.assertEqual(row, ("approved", "trusted_exception"))
        self.assertEqual(get_status(user_id), "approved")

    def test_abandoned_sessions_expire_after_retention_window(self):
        user_id = 700004
        save_session(user_id, "selfie", {"dob": "2000-01-02", "license_file_id": "secret"})
        db.execute("UPDATE sessions SET updated_at='2000-01-01T00:00:00+00:00' WHERE user_id=?", (user_id,))
        db.commit()
        self.assertEqual(expire_sessions(hours=24), 1)
        self.assertEqual(get_session(user_id), (None, {}))

    def test_failed_deletion_is_durable_until_retried(self):
        chat_id, message_id = 10001, 987654
        enqueue_deletion(chat_id, message_id, "test-sensitive-message")
        conn = open_secondary_connection()
        row = secondary_execute(
            conn, "SELECT chat_id,message_id,reason FROM deletion_tasks WHERE chat_id=? AND message_id=?",
            (chat_id, message_id),
        ).fetchone()
        conn.close()
        values = (row["chat_id"], row["message_id"], row["reason"]) if isinstance(row, dict) else row
        self.assertEqual(values, (chat_id, message_id, "test-sensitive-message"))
        db.execute("DELETE FROM deletion_tasks WHERE chat_id=? AND message_id=?", (chat_id, message_id))
        db.commit()

    def test_audit_events_are_persisted(self):
        audit(10001, 700005, "trusted_authorized")
        row = db.execute(
            "SELECT actor_id,target_id,event FROM audit_events WHERE target_id=? ORDER BY id DESC LIMIT 1",
            (700005,),
        ).fetchone()
        self.assertEqual(tuple(row), (10001, 700005, "trusted_authorized"))



class AsyncPrivacyWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_message_deletion_is_retried_and_cleared(self):
        chat_id, message_id = 10002, 987655

        class FailingBot:
            async def delete_message(self, **kwargs):
                raise TelegramError("temporary failure")

        class WorkingBot:
            async def delete_message(self, **kwargs):
                return True

        failed_context = SimpleNamespace(bot=FailingBot())
        success_context = SimpleNamespace(bot=WorkingBot())
        result = await delete_message_tracked(
            failed_context, chat_id, message_id, "test-retry"
        )
        self.assertFalse(result)
        self.assertEqual(
            db.execute(
                "SELECT COUNT(*) n FROM deletion_tasks WHERE chat_id=? AND message_id=?",
                (chat_id, message_id),
            ).fetchone()["n"],
            1,
        )
        await retry_deletions(success_context)
        self.assertEqual(
            db.execute(
                "SELECT COUNT(*) n FROM deletion_tasks WHERE chat_id=? AND message_id=?",
                (chat_id, message_id),
            ).fetchone()["n"],
            0,
        )

    async def test_stale_pending_application_expires_and_is_no_longer_admissible(self):
        user_id = 700006
        set_user(user_id, "pending", [])
        db.execute(
            "UPDATE users SET updated_at='2000-01-01T00:00:00+00:00' WHERE user_id=?",
            (user_id,),
        )
        db.commit()
        context = SimpleNamespace(bot=SimpleNamespace())
        self.assertEqual(await expire_pending_applications(context, days=30), 1)
        self.assertEqual(get_status(user_id), "expired")


if __name__ == "__main__":
    unittest.main()
