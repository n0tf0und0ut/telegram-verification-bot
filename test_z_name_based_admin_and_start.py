import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

# test_persistence.py initializes the shared isolated SQLite database first.
from bot import (
    ADMIN_ID, db, record_profile, track_chat_message, set_setting,
    get_setting, save_session, get_session, set_user, member_label,
    show_member_selector, reset_private_chat, start, ban_account,
    unban_account, get_status, select_member,
)


class NameBasedAdminTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        db.execute("DELETE FROM user_profiles WHERE user_id BETWEEN 880000 AND 880099")
        db.execute("DELETE FROM users WHERE user_id BETWEEN 880000 AND 880099")
        db.execute("DELETE FROM sessions WHERE user_id BETWEEN 880000 AND 880099")
        db.commit()

    async def test_member_selector_displays_names_not_numeric_ids(self):
        target = 880001
        record_profile(SimpleNamespace(id=target, first_name="Ada", last_name="Lovelace", username="ada_l"))
        set_user(target, "approved")
        query = SimpleNamespace(
            from_user=SimpleNamespace(id=ADMIN_ID),
            message=SimpleNamespace(chat=SimpleNamespace(id=ADMIN_ID), message_id=901),
            answer=AsyncMock(),
        )
        with patch("bot.edit_query", new=AsyncMock()) as edit:
            await show_member_selector(query, SimpleNamespace(), "revoke", 0)
        markup = edit.await_args.kwargs["reply_markup"]
        buttons = [button for row in markup.inline_keyboard for button in row]
        self.assertTrue(any(button.text == "Ada Lovelace · @ada_l · Approved" for button in buttons))
        self.assertTrue(any(button.callback_data == f"admin:select:revoke:{target}:0" for button in buttons))
        self.assertNotIn(str(target), " ".join(button.text for button in buttons))
        self.assertEqual(member_label(target), "Ada Lovelace · @ada_l")


    async def test_owner_is_never_listed_as_a_ban_target_and_backend_rejects_owner_ban(self):
        record_profile(SimpleNamespace(id=ADMIN_ID, first_name="Owner", last_name="Account", username="owner"))
        query = SimpleNamespace(
            from_user=SimpleNamespace(id=ADMIN_ID),
            message=SimpleNamespace(chat=SimpleNamespace(id=ADMIN_ID), message_id=910),
            answer=AsyncMock(),
        )
        with patch("bot.edit_query", new=AsyncMock()) as edit:
            await show_member_selector(query, SimpleNamespace(), "ban", 0)
        markup = edit.await_args.kwargs["reply_markup"]
        labels = [button.text for row in markup.inline_keyboard for button in row]
        self.assertFalse(any("Owner Account" in label for label in labels))
        with self.assertRaisesRegex(ValueError, "owner account cannot be banned"):
            await ban_account(SimpleNamespace(), ADMIN_ID, actor_id=ADMIN_ID)

    async def test_unban_selector_only_lists_banned_accounts_and_has_empty_state(self):
        banned, approved = 880005, 880006
        record_profile(SimpleNamespace(id=banned, first_name="Banned", last_name="Person", username="banned"))
        record_profile(SimpleNamespace(id=approved, first_name="Approved", last_name="Person", username="approved"))
        set_user(banned, "banned")
        set_user(approved, "approved")
        query = SimpleNamespace(
            from_user=SimpleNamespace(id=ADMIN_ID),
            message=SimpleNamespace(chat=SimpleNamespace(id=ADMIN_ID), message_id=911),
            answer=AsyncMock(),
        )
        with patch("bot.edit_query", new=AsyncMock()) as edit:
            await show_member_selector(query, SimpleNamespace(), "unban", 0)
        markup = edit.await_args.kwargs["reply_markup"]
        labels = [button.text for row in markup.inline_keyboard for button in row]
        self.assertTrue(any("Banned Person" in label for label in labels))
        self.assertFalse(any("Approved Person" in label for label in labels))

        db.execute("UPDATE users SET status='approved' WHERE user_id=?", (banned,))
        db.commit()
        with patch("bot.edit_query", new=AsyncMock()) as edit:
            await show_member_selector(query, SimpleNamespace(), "unban", 0)
        self.assertIn("no currently banned accounts", edit.await_args.args[1].lower())

    async def test_successful_unban_resets_account_to_new_verification_state(self):
        target = 880007
        record_profile(SimpleNamespace(id=target, first_name="Reentry", last_name="User", username="reentry"))
        set_user(target, "banned")
        save_session(target, "admin_ban_confirm", {"target_id": target})
        context = SimpleNamespace(bot=SimpleNamespace(unban_chat_member=AsyncMock(return_value=True)))
        result = await unban_account(context, target, actor_id=ADMIN_ID)
        self.assertIs(result, True)
        self.assertEqual(get_status(target), "new")
        self.assertIsNone(get_session(target)[0])
        self.assertIsNone(db.execute(
            "SELECT 1 FROM community_removal_tasks WHERE user_id=?", (target,)
        ).fetchone())

    async def test_start_reset_deletes_command_and_every_tracked_private_message(self):
        uid = 880002
        for mid in (902, 903, 904):
            track_chat_message(uid, mid)
        set_setting(f"ui_message:{uid}:home", "903")
        save_session(uid, "selfie", {"prompt_message_id": 904, "dob": "01/02/2000"})
        context = SimpleNamespace(bot=SimpleNamespace(delete_message=AsyncMock(return_value=True)))
        await reset_private_chat(context, uid, command_message_id=905)
        deleted = [call.kwargs["message_id"] for call in context.bot.delete_message.await_args_list]
        self.assertEqual(deleted, [905, 904, 903, 902])
        self.assertIsNone(get_setting(f"ui_message:{uid}:home"))
        self.assertEqual(db.execute("SELECT COUNT(*) n FROM chat_messages WHERE chat_id=?", (uid,)).fetchone()["n"], 0)
        self.assertEqual(get_session(uid)[0], "selfie")

    async def test_failed_start_cleanup_is_queued_for_retry(self):
        from telegram.error import TelegramError
        uid = 880003
        track_chat_message(uid, 906)
        context = SimpleNamespace(bot=SimpleNamespace(
            delete_message=AsyncMock(side_effect=TelegramError("temporary failure")),
        ))
        await reset_private_chat(context, uid, command_message_id=907)
        task = db.execute(
            "SELECT message_id FROM deletion_tasks WHERE chat_id=? AND message_id=?",
            (uid, 906),
        ).fetchone()
        self.assertIsNotNone(task)
        db.execute("DELETE FROM deletion_tasks WHERE chat_id=? AND message_id IN (906,907)", (uid,))
        db.execute("DELETE FROM chat_messages WHERE chat_id=?", (uid,))
        db.commit()

    async def test_start_refreshes_admin_home_and_preserves_other_profiles(self):
        target = 880004
        record_profile(SimpleNamespace(id=target, first_name="Grace", last_name="Hopper", username="grace"))
        set_user(target, "approved")
        track_chat_message(ADMIN_ID, 908)
        message = SimpleNamespace(message_id=909)
        user = SimpleNamespace(id=ADMIN_ID, first_name="Admin", last_name="User", username="admin")
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(id=ADMIN_ID, type="private"),
            effective_user=user,
            effective_message=message,
        )
        context = SimpleNamespace(bot=SimpleNamespace(delete_message=AsyncMock(return_value=True)), args=[])
        with patch("bot.send_home", new=AsyncMock()) as home:
            await start(update, context)
        home.assert_awaited_once_with(message, ADMIN_ID)
        context.bot.delete_message.assert_any_await(chat_id=ADMIN_ID, message_id=909)
        self.assertEqual(member_label(target), "Grace Hopper · @grace")


if __name__ == "__main__":
    unittest.main()
