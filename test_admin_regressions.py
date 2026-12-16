import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

# Initializes the isolated test database and bot environment before importing bot.
import test_persistence  # noqa: F401
from telegram.error import TelegramError
from bot import (
    ADMIN_ID, db, admin_menu, ban_account, get_session, get_status,
    record_profile, save_session, set_user, show_member_selector,
    unban_account,
)


class OwnerAndUnbanRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for uid in (881001, 881002, 881003):
            db.execute("DELETE FROM community_removal_tasks WHERE user_id=?", (uid,))
            db.execute("DELETE FROM invite_links WHERE user_id=?", (uid,))
            db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
            db.execute("DELETE FROM users WHERE user_id=?", (uid,))
            db.execute("DELETE FROM user_profiles WHERE user_id=?", (uid,))
        db.commit()

    def profile(self, uid, name, username):
        record_profile(SimpleNamespace(
            id=uid, first_name=name, last_name="", username=username,
        ))

    async def test_owner_cannot_be_banned_even_if_called_directly(self):
        context = SimpleNamespace(bot=SimpleNamespace(
            ban_chat_member=AsyncMock(),
        ))
        with self.assertRaisesRegex(ValueError, "Invalid ban target"):
            await ban_account(context, ADMIN_ID)
        context.bot.ban_chat_member.assert_not_awaited()

    async def test_admin_menu_has_no_manual_authorize_bypass(self):
        labels = [
            button.text
            for row in admin_menu().inline_keyboard
            for button in row
        ]
        self.assertNotIn("Authorize account", labels)
        self.assertIn("Review queue", labels)

    async def test_unban_selector_only_lists_banned_accounts(self):
        banned, approved = 881001, 881002
        self.profile(banned, "Banned Person", "banned_person")
        self.profile(approved, "Approved Person", "approved_person")
        set_user(banned, "banned")
        set_user(approved, "approved")
        query = SimpleNamespace(
            from_user=SimpleNamespace(id=ADMIN_ID),
            message=SimpleNamespace(
                chat=SimpleNamespace(id=ADMIN_ID), message_id=881,
            ),
        )
        context = SimpleNamespace(bot=SimpleNamespace(get_chat_member=AsyncMock()))
        with patch("bot.edit_query", new=AsyncMock()) as edit:
            await show_member_selector(query, context, "unban", 0)
        markup = edit.await_args.kwargs["reply_markup"]
        buttons = [button for row in markup.inline_keyboard for button in row]
        targets = [button.callback_data for button in buttons if button.callback_data and button.callback_data.startswith("admin:select:")]
        self.assertEqual(targets, [f"admin:select:unban:{banned}:0"])
        self.assertNotIn(str(approved), " ".join(button.text for button in buttons))

    async def test_unban_selector_is_empty_when_no_accounts_are_banned(self):
        target = 881003
        self.profile(target, "Not Banned", "not_banned")
        set_user(target, "approved")
        query = SimpleNamespace(
            from_user=SimpleNamespace(id=ADMIN_ID),
            message=SimpleNamespace(
                chat=SimpleNamespace(id=ADMIN_ID), message_id=882,
            ),
        )
        context = SimpleNamespace(bot=SimpleNamespace(get_chat_member=AsyncMock()))
        with patch("bot.edit_query", new=AsyncMock()) as edit:
            await show_member_selector(query, context, "unban", 0)
        html = edit.await_args.args[1]
        markup = edit.await_args.kwargs["reply_markup"]
        buttons = [button for row in markup.inline_keyboard for button in row]
        self.assertIn("No banned members to unban", html)
        self.assertEqual([button.callback_data for button in buttons], ["admin:home"])

    async def test_successful_unban_resets_account_to_new_and_clears_session(self):
        target = 881001
        set_user(target, "banned")
        save_session(target, "selfie", {"dob": "2000-01-01", "prompt_message_id": 44})

        class FakeBot:
            async def unban_chat_member(self, chat_id, user_id, only_if_banned=True):
                return True

        result = await unban_account(SimpleNamespace(bot=FakeBot()), target)
        self.assertIs(result, True)
        self.assertEqual(get_status(target), "new")
        self.assertIsNone(get_session(target)[0])
        self.assertIsNone(db.execute(
            "SELECT user_id FROM community_removal_tasks WHERE user_id=?", (target,)
        ).fetchone())

    async def test_failed_unban_stays_non_applicable_until_retry_succeeds(self):
        target = 881002
        set_user(target, "banned")

        class FailingBot:
            async def unban_chat_member(self, chat_id, user_id, only_if_banned=True):
                raise TelegramError("temporary failure")

        result = await unban_account(SimpleNamespace(bot=FailingBot()), target)
        self.assertEqual(result, "queued")
        self.assertEqual(get_status(target), "unbanning")
        task = db.execute(
            "SELECT action FROM community_removal_tasks WHERE user_id=?", (target,)
        ).fetchone()
        self.assertEqual(task["action"], "unban")


if __name__ == "__main__":
    unittest.main()
