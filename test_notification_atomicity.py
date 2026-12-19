from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import test_persistence  # Establish the repository's isolated test DB before importing bot.
import bot


class NotificationAtomicityTests(IsolatedAsyncioTestCase):
    async def test_moderation_delivery_starts_after_pending_notice_is_committed(self):
        uid = 10099870
        bot.set_user(uid, "new")
        bot.record_profile(SimpleNamespace(id=uid, first_name="Synthetic", last_name="", username=None))
        fake = SimpleNamespace(
            ban_chat_member=AsyncMock(), unban_chat_member=AsyncMock()
        )
        context = SimpleNamespace(bot=fake)

        async def observe(target, notice):
            self.assertEqual(target, uid)
            with test_persistence.open_secondary_connection() as connection:
                state = test_persistence.secondary_execute(
                    connection, "SELECT status FROM users WHERE user_id=?", (uid,)
                ).fetchone()
                pending = test_persistence.secondary_execute(
                    connection, "SELECT value FROM settings WHERE key=?",
                    (f"user_status_notice:{uid}:{notice}",),
                ).fetchone()
            self.assertEqual(dict(state)["status"] if not isinstance(state, tuple) else state[0],
                             "banned" if notice == "banned" else "new")
            self.assertEqual(dict(pending)["value"] if not isinstance(pending, tuple) else pending[0],
                             "pending")

        try:
            with patch.object(bot, "deliver_user_status_notice", side_effect=observe) as deliver:
                await bot.ban_account(context, uid)
                await bot.unban_account(context, uid)
                self.assertEqual(deliver.await_count, 2)
        finally:
            bot.db.execute("DELETE FROM settings WHERE key LIKE ?", (f"user_status_notice:{uid}:%",))
            bot.db.execute("DELETE FROM user_profiles WHERE user_id=?", (uid,))
            bot.db.execute("DELETE FROM users WHERE user_id=?", (uid,))
            bot.db.commit()

    async def test_retry_completion_commits_reinstatement_receipt_with_status(self):
        uid = 10099871
        bot.set_user(uid, "unbanning")
        bot.db.execute(
            "INSERT INTO community_removal_tasks(user_id,attempts,created_at,next_attempt_at,action) VALUES(?,0,?,?,'unban')",
            (uid, bot.now(), bot.now()),
        )
        bot.db.commit()
        context = SimpleNamespace(bot=SimpleNamespace(unban_chat_member=AsyncMock()))

        async def completed(target, notice):
            self.assertEqual((uid, "reinstated"), (target, notice))
            with test_persistence.open_secondary_connection() as connection:
                result = test_persistence.secondary_execute(
                    connection, "SELECT u.status,s.value FROM users u CROSS JOIN settings s "
                    "WHERE u.user_id=? AND s.key=?",
                    (uid, f"user_status_notice:{uid}:reinstated"),
                ).fetchone()
            self.assertEqual(tuple(result.values()) if isinstance(result, dict) else result, ("new", "pending"))

        try:
            with patch.object(bot, "deliver_user_status_notice", side_effect=completed) as deliver:
                await bot.retry_community_removals(context, only_user_id=uid)
                deliver.assert_awaited_once()
        finally:
            bot.db.execute("DELETE FROM community_removal_tasks WHERE user_id=?", (uid,))
            bot.db.execute("DELETE FROM settings WHERE key=?", (f"user_status_notice:{uid}:reinstated",))
            bot.db.execute("DELETE FROM users WHERE user_id=?", (uid,))
            bot.db.commit()
