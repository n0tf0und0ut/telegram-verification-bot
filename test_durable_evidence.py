import unittest
from unittest.mock import patch

import test_persistence  # Shared test-only SQLite/PostgreSQL setup.
import bot


class DurableEvidenceTests(unittest.TestCase):
    uid = 187990051
    review_id = 687990051

    def setUp(self):
        self.addCleanup(self.clear_fixture)
        self.clear_fixture()

    def clear_fixture(self):
        with bot.db.transaction():
            bot.db.execute("DELETE FROM deletion_tasks WHERE chat_id=? AND message_id=?", (bot.ADMIN_ID, self.review_id))
            for table in ("review_evidence", "sessions", "users"):
                bot.db.execute(f"DELETE FROM {table} WHERE user_id=?", (self.uid,))

    def seed(self, status="pending"):
        bot.set_user(self.uid, status, review_ids=[self.review_id])
        bot.set_review_evidence(self.uid, "1990-01-01", [
            {"kind": "photo", "file_id": "synthetic-one"},
            {"kind": "photo", "file_id": "synthetic-two"},
        ])
        bot.save_session(self.uid, "selfie", {"prompt_message_id": 561})

    def queued(self):
        return bot.db.execute("SELECT reason FROM deletion_tasks WHERE chat_id=? AND message_id=?",
                              (bot.ADMIN_ID, self.review_id)).fetchone()

    def test_terminal_decision_commits_queue_and_removes_local_payload(self):
        self.seed()
        self.assertTrue(bot.transition_user(self.uid, "pending", "approved"))
        self.assertFalse(bot.transition_user(self.uid, "pending", "rejected"))
        self.assertEqual(bot.get_status(self.uid), "approved")
        self.assertEqual(self.queued()["reason"], f"review:{self.uid}")
        self.assertIsNone(bot.get_review_evidence(self.uid))
        self.assertEqual(bot.get_session(self.uid), (None, {}))

    def test_failed_cleanup_rolls_back_decision_and_queue(self):
        self.seed()
        cleanup = bot.queue_terminal_evidence_cleanup

        def simulate_failure(uid):
            cleanup(uid)
            raise RuntimeError("synthetic write failure")

        with patch.object(bot, "queue_terminal_evidence_cleanup", side_effect=simulate_failure):
            with self.assertRaisesRegex(RuntimeError, "synthetic write failure"):
                bot.transition_user(self.uid, "pending", "rejected")
        self.assertEqual(bot.get_status(self.uid), "pending")
        self.assertIsNone(self.queued())
        self.assertIsNotNone(bot.get_review_evidence(self.uid))
        self.assertEqual(bot.get_session(self.uid)[0], "selfie")

    def test_startup_reconciles_legacy_terminal_rows_without_touching_pending_drafts(self):
        self.seed()
        bot.reconcile_terminal_review_evidence()
        self.assertIsNone(self.queued())
        self.assertIsNotNone(bot.get_review_evidence(self.uid))
        bot.db.execute("UPDATE users SET status='rejected' WHERE user_id=?", (self.uid,))
        bot.db.commit()
        bot.reconcile_terminal_review_evidence()
        bot.reconcile_terminal_review_evidence()
        self.assertEqual(self.queued()["reason"], f"review:{self.uid}")
        self.assertIsNone(bot.get_review_evidence(self.uid))
        self.assertEqual(bot.get_session(self.uid), (None, {}))
