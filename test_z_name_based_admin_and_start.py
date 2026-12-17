import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

# test_persistence.py initializes the shared isolated SQLite database first.
from bot import (
    ADMIN_ID, db, record_profile, track_chat_message, set_setting,
    get_setting, save_session, get_session, set_user, get_status, member_label,
    show_member_selector, reset_private_chat, start, main_menu, begin_verification,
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

    async def test_revoked_user_gets_reapply_button_and_can_start_after_cleanup(self):
        uid = 880005
        set_user(uid, "revoked")
        menu = main_menu(uid)
        buttons = [button for row in menu.inline_keyboard for button in row]
        self.assertTrue(any(button.text == "Reapply for verification" and button.callback_data == "user:start" for button in buttons))

        db.execute(
            "INSERT INTO community_removal_tasks(user_id,attempts,created_at,next_attempt_at,action) VALUES(?,0,'now','now','remove')",
            (uid,),
        )
        db.commit()
        query = SimpleNamespace(
            message=SimpleNamespace(chat=SimpleNamespace(id=uid), message_id=910),
            answer=AsyncMock(),
        )
        with patch("bot.edit_query", new=AsyncMock()) as edit:
            await begin_verification(query, uid)
        self.assertEqual(get_status(uid), "revoked")
        self.assertIn("REAPPLICATION NOT READY", edit.await_args.args[1])

        db.execute("DELETE FROM community_removal_tasks WHERE user_id=?", (uid,))
        db.commit()
        with patch("bot.edit_query", new=AsyncMock()) as edit:
            await begin_verification(query, uid)
        self.assertEqual(get_status(uid), "new")
        self.assertEqual(get_session(uid)[0], "consent")
        self.assertIn("Before you begin", edit.await_args.args[1])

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
