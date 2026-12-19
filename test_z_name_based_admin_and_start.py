import asyncio
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram.error import TelegramError

os.environ.setdefault("EVIDENCE_KEYS", os.urandom(32).hex())
# test_persistence.py initializes the shared isolated SQLite database first.
from bot import (
    ADMIN_ID, db, record_profile, track_chat_message, set_setting,
    get_setting, save_session, get_session, set_user, get_status, member_label,
    show_member_selector, reset_private_chat, start, main_menu, begin_verification, account_action_lock, revoke_account, notify_reapplication_ready,
    get_user, track_incoming_message,
    set_review_evidence, get_review_evidence, restore_review_evidence,
)


class NameBasedAdminTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        db.execute("DELETE FROM user_profiles WHERE user_id BETWEEN 880000 AND 880099")
        db.execute("DELETE FROM review_evidence WHERE user_id BETWEEN 880000 AND 880099")
        db.execute("DELETE FROM users WHERE user_id BETWEEN 880000 AND 880099")
        db.execute("DELETE FROM sessions WHERE user_id BETWEEN 880000 AND 880099")
        db.execute("DELETE FROM chat_messages WHERE chat_id=?", (ADMIN_ID,))
        db.execute("DELETE FROM deletion_tasks WHERE chat_id=? AND message_id BETWEEN 950 AND 999", (ADMIN_ID,))
        db.execute("DELETE FROM settings WHERE key=?", (f"ui_message:{ADMIN_ID}:home",))
        db.execute("DELETE FROM settings WHERE key='admin_dashboard_cleanup_v1'")
        db.execute("DELETE FROM community_removal_tasks WHERE user_id BETWEEN 880000 AND 880099")
        db.execute("DELETE FROM invite_links WHERE user_id BETWEEN 880000 AND 880099")
        db.execute("DELETE FROM audit_events WHERE target_id BETWEEN 880000 AND 880099")
        notification_prefix = "reapplication_ready_notified:8800"
        db.execute("DELETE FROM settings WHERE substr(key,1,?)=?", (len(notification_prefix), notification_prefix))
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
        pending_buttons = [button for row in main_menu(uid).inline_keyboard for button in row]
        self.assertFalse(any(button.text == "Reapply for verification" for button in pending_buttons))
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
        ready_buttons = [button for row in main_menu(uid).inline_keyboard for button in row]
        self.assertTrue(any(button.text == "Reapply for verification" and button.callback_data == "user:start" for button in ready_buttons))
        with patch("bot.edit_query", new=AsyncMock()) as edit:
            await begin_verification(query, uid)
        self.assertEqual(get_status(uid), "new")
        self.assertEqual(get_session(uid)[0], "consent")
        self.assertIn("Before you begin", edit.await_args.args[1])

    async def test_revocation_notifies_user_when_cleanup_completes(self):
        uid = 880013
        set_user(uid, "approved")
        context = SimpleNamespace(bot=SimpleNamespace(
            ban_chat_member=AsyncMock(return_value=True),
            unban_chat_member=AsyncMock(return_value=True),
        ))
        with patch("bot.delete_review_messages", new=AsyncMock()), \
             patch("bot.send_ui_message", new=AsyncMock(return_value={"message_id": 919})) as send:
            result = await revoke_account(context, uid)
        self.assertTrue(result["removed"])
        send.assert_awaited_once()
        self.assertEqual(send.await_args.args[0], uid)
        button = send.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertEqual(button.text, "Reapply for verification")
        self.assertEqual(button.callback_data, "user:start")
        self.assertEqual(
            db.execute("SELECT COUNT(*) n FROM audit_events WHERE target_id=? AND event='reapplication_ready_notified'", (uid,)).fetchone()["n"],
            1,
        )

    async def test_each_new_revocation_resets_the_notification_marker(self):
        uid = 880018
        set_user(uid, "approved")
        set_setting(f"reapplication_ready_notified:{uid}", "previous-revocation")
        context = SimpleNamespace(bot=SimpleNamespace(
            ban_chat_member=AsyncMock(return_value=True),
            unban_chat_member=AsyncMock(return_value=True),
        ))
        with patch("bot.delete_review_messages", new=AsyncMock()), \
             patch("bot.send_ui_message", new=AsyncMock(return_value={"message_id": 924})) as send:
            await revoke_account(context, uid)
        send.assert_awaited_once()
        self.assertTrue(get_setting(f"reapplication_ready_notified:{uid}"))

    async def test_reapplication_notice_waits_for_cleanup_and_is_not_duplicated(self):
        uid = 880014
        set_user(uid, "revoked")
        db.execute(
            "INSERT INTO community_removal_tasks(user_id,attempts,created_at,next_attempt_at,action) VALUES(?,0,'now','now','remove')",
            (uid,),
        )
        db.commit()
        with patch("bot.send_ui_message", new=AsyncMock()) as send:
            self.assertFalse(await notify_reapplication_ready(SimpleNamespace(), uid))
            send.assert_not_awaited()
            db.execute("DELETE FROM community_removal_tasks WHERE user_id=?", (uid,))
            db.commit()
            set_user(uid, "revoked", review_ids=[920])
            db.execute(
                "INSERT INTO deletion_tasks(chat_id,message_id,reason,created_at,next_attempt_at) VALUES(?,?,?,?,?)",
                (ADMIN_ID, 920, f"review:{uid}", "now", "now"),
            )
            db.commit()
            self.assertFalse(await notify_reapplication_ready(SimpleNamespace(), uid))
            send.assert_not_awaited()
            db.execute("DELETE FROM deletion_tasks WHERE chat_id=? AND message_id=?", (ADMIN_ID, 920))
            set_user(uid, "revoked", review_ids=[])
            self.assertTrue(await notify_reapplication_ready(SimpleNamespace(), uid))
            self.assertFalse(await notify_reapplication_ready(SimpleNamespace(), uid))
            send.assert_awaited_once()

    async def test_reapplication_is_blocked_until_old_review_media_is_cleared(self):
        uid = 880016
        set_user(uid, "revoked", review_ids=[921])
        db.execute(
            "INSERT INTO deletion_tasks(chat_id,message_id,reason,created_at,next_attempt_at) VALUES(?,?,?,?,?)",
            (ADMIN_ID, 921, f"review:{uid}", "now", "now"),
        )
        db.commit()
        query = SimpleNamespace(
            message=SimpleNamespace(chat=SimpleNamespace(id=uid), message_id=922),
            answer=AsyncMock(),
        )
        with patch("bot.edit_query", new=AsyncMock()) as edit:
            await begin_verification(query, uid)
        self.assertEqual(get_status(uid), "revoked")
        self.assertIn("REAPPLICATION NOT READY", edit.await_args.args[1])
        self.assertEqual(get_session(uid)[0], None)

        db.execute("DELETE FROM deletion_tasks WHERE chat_id=? AND message_id=?", (ADMIN_ID, 921))
        db.commit()
        set_user(uid, "revoked", review_ids=[])
        with patch("bot.edit_query", new=AsyncMock()) as edit:
            await begin_verification(query, uid)
        self.assertEqual(get_status(uid), "new")
        self.assertEqual(get_session(uid)[0], "consent")

    async def test_notification_delivery_failure_is_retried_without_breaking_cleanup(self):
        uid = 880017
        set_user(uid, "revoked")
        with patch("bot.send_ui_message", new=AsyncMock(side_effect=RuntimeError("temporary send failure"))) as send:
            self.assertFalse(await notify_reapplication_ready(SimpleNamespace(), uid))
            self.assertFalse(get_setting(f"reapplication_ready_notified:{uid}"))
            send.assert_awaited_once()
        with patch("bot.send_ui_message", new=AsyncMock(return_value={"message_id": 923})) as send:
            self.assertTrue(await notify_reapplication_ready(SimpleNamespace(), uid))
            send.assert_awaited_once()

    async def test_reapplication_notice_is_not_sent_to_permanently_banned_user(self):
        uid = 880015
        set_user(uid, "banned")
        with patch("bot.send_ui_message", new=AsyncMock()) as send:
            self.assertFalse(await notify_reapplication_ready(SimpleNamespace(), uid))
            send.assert_not_awaited()

    async def test_legacy_revoked_account_discards_stale_session_before_reapplying(self):
        uid = 880011
        set_user(uid, "revoked")
        save_session(uid, "selfie", {"prompt_message_id": 916, "dob": "01/02/2000", "file_id": "old-id"})
        query = SimpleNamespace(message=SimpleNamespace(chat=SimpleNamespace(id=uid), message_id=917), answer=AsyncMock())
        with patch("bot.edit_query", new=AsyncMock()) as edit:
            await begin_verification(query, uid)
        self.assertEqual(get_status(uid), "new")
        self.assertEqual(get_session(uid), ("consent", {"prompt_message_id": 917}))
        self.assertIn("Before you begin", edit.await_args.args[1])

    async def test_revocation_clears_in_progress_verification_session(self):
        uid = 880012
        set_user(uid, "approved")
        save_session(uid, "selfie", {"prompt_message_id": 918, "dob": "01/02/2000", "file_id": "private-id"})
        set_review_evidence(uid, "01/02/2000", [
            {"kind": "photo", "file_id": "license"}, {"kind": "photo", "file_id": "selfie"},
        ])
        context = SimpleNamespace(bot=SimpleNamespace(
            ban_chat_member=AsyncMock(return_value=True),
            unban_chat_member=AsyncMock(return_value=True),
        ))
        with patch("bot.delete_review_messages", new=AsyncMock()):
            result = await revoke_account(context, uid)
        self.assertEqual(result["status"], "revoked")
        self.assertIsNone(get_session(uid)[0])
        self.assertIsNone(get_review_evidence(uid))
        context.bot.ban_chat_member.assert_awaited_once()
        context.bot.unban_chat_member.assert_awaited_once()

    async def test_revoked_reapplication_waits_for_account_action_lock(self):
        uid = 880006
        set_user(uid, "revoked")
        query = SimpleNamespace(message=SimpleNamespace(chat=SimpleNamespace(id=uid), message_id=911), answer=AsyncMock())
        with patch("bot.edit_query", new=AsyncMock()) as edit:
            async with account_action_lock():
                db.execute("INSERT INTO community_removal_tasks(user_id,attempts,created_at,next_attempt_at,action) VALUES(?,0,'now','now','remove')", (uid,))
                db.commit()
                task = asyncio.create_task(begin_verification(query, uid))
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                self.assertEqual(get_status(uid), "revoked")
            await task
        self.assertEqual(get_status(uid), "revoked")
        self.assertIn("REAPPLICATION NOT READY", edit.await_args.args[1])

    async def test_revoked_reapplication_is_blocked_by_orphaned_invite(self):
        uid = 880007
        set_user(uid, "revoked")
        db.execute("INSERT INTO invite_links(user_id,invite_link,expires_at,updated_at) VALUES(?,?,?,?)", (uid, "https://t.me/+old-invite", "2099-01-01T00:00:00+00:00", "now"))
        db.commit()
        query = SimpleNamespace(message=SimpleNamespace(chat=SimpleNamespace(id=uid), message_id=912), answer=AsyncMock())
        with patch("bot.edit_query", new=AsyncMock()) as edit:
            await begin_verification(query, uid)
        self.assertEqual(get_status(uid), "revoked")
        self.assertIsNone(get_session(uid)[0])
        self.assertIn("REAPPLICATION NOT READY", edit.await_args.args[1])

    async def test_duplicate_reapply_preserves_existing_session(self):
        uid = 880008
        set_user(uid, "revoked")
        query = SimpleNamespace(message=SimpleNamespace(chat=SimpleNamespace(id=uid), message_id=913), answer=AsyncMock())
        with patch("bot.edit_query", new=AsyncMock()) as edit:
            await begin_verification(query, uid)
            self.assertEqual(get_status(uid), "new")
            self.assertEqual(get_session(uid), ("consent", {"prompt_message_id": 913}))
            query.message.message_id = 914
            await begin_verification(query, uid)
        self.assertEqual(get_session(uid), ("consent", {"prompt_message_id": 913}))
        self.assertIn("VERIFICATION ALREADY STARTED", edit.await_args.args[1])

    async def test_banned_and_unbanning_accounts_cannot_reapply(self):
        for uid, status in ((880009, "banned"), (880010, "unbanning")):
            with self.subTest(status=status):
                set_user(uid, status)
                query = SimpleNamespace(message=SimpleNamespace(chat=SimpleNamespace(id=uid), message_id=915), answer=AsyncMock())
                with patch("bot.edit_query", new=AsyncMock()) as edit:
                    await begin_verification(query, uid)
                self.assertEqual(get_status(uid), status)
                self.assertIsNone(get_session(uid)[0])
                self.assertIn("DECISION ALREADY RECORDED", edit.await_args.args[1])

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

    async def test_admin_start_deletes_pending_review_album_but_archive_restores_it(self):
        applicant = 880021
        old_ids = [950, 951, 952]
        assets = [
            {"kind": "photo", "file_id": "license-file-id"},
            {"kind": "document", "file_id": "selfie-file-id"},
        ]
        record_profile(SimpleNamespace(
            id=applicant, first_name="Archived", last_name="Applicant", username="archived",
        ))
        set_user(applicant, "pending", review_ids=old_ids)
        set_review_evidence(applicant, "01/02/2000", assets)
        for message_id in old_ids:
            track_chat_message(ADMIN_ID, message_id)
        context = SimpleNamespace(bot=SimpleNamespace(delete_message=AsyncMock(return_value=True)))

        await reset_private_chat(context, ADMIN_ID, command_message_id=953)

        deleted = {call.kwargs["message_id"] for call in context.bot.delete_message.await_args_list}
        self.assertTrue(set(old_ids + [953]).issubset(deleted))
        self.assertEqual(get_user(applicant)["review_message_ids"], "[]")
        self.assertEqual(get_review_evidence(applicant), {"dob": "01/02/2000", "assets": assets})

        async def resend(chat_id, restored_assets, caption, entities, markup):
            self.assertEqual(chat_id, ADMIN_ID)
            self.assertEqual(restored_assets, assets)
            track_chat_message(ADMIN_ID, 960)
            track_chat_message(ADMIN_ID, 961)
            return [960, 961]

        with patch("bot.send_review_album", new=AsyncMock(side_effect=resend)) as send:
            self.assertTrue(await restore_review_evidence(context, applicant))
            self.assertTrue(await restore_review_evidence(context, applicant))
        send.assert_awaited_once()
        self.assertEqual(json.loads(get_user(applicant)["review_message_ids"]), [960, 961])
        self.assertEqual(get_review_evidence(applicant), {"dob": "01/02/2000", "assets": assets})

    async def test_start_reset_deletes_incoming_user_message_and_bot_message(self):
        uid = 880022
        incoming = SimpleNamespace(
            effective_message=SimpleNamespace(message_id=970),
            effective_user=SimpleNamespace(id=uid, first_name="Applicant", last_name=None, username=None),
            effective_chat=SimpleNamespace(id=uid, type="private"),
        )
        track_chat_message(uid, 971)
        await track_incoming_message(incoming, SimpleNamespace())
        context = SimpleNamespace(bot=SimpleNamespace(delete_message=AsyncMock(return_value=True)))

        await reset_private_chat(context, uid, command_message_id=972)

        deleted = {call.kwargs["message_id"] for call in context.bot.delete_message.await_args_list}
        self.assertEqual(deleted, {970, 971, 972})
        self.assertEqual(
            db.execute("SELECT COUNT(*) n FROM chat_messages WHERE chat_id=?", (uid,)).fetchone()["n"],
            0,
        )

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


    async def test_admin_text_reuses_the_single_dashboard_instead_of_sending_another(self):
        from bot import handle_text
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(id=ADMIN_ID, type="private"),
            effective_user=SimpleNamespace(id=ADMIN_ID, first_name="Admin", last_name=None, username="admin"),
            effective_message=SimpleNamespace(message_id=980),
        )
        with patch("bot.upsert_admin_dashboard", new=AsyncMock(return_value=981)) as upsert, \
             patch("bot.send_ui_message", new=AsyncMock()) as send:
            await handle_text(update, SimpleNamespace())
        upsert.assert_awaited_once()
        self.assertEqual(upsert.await_args.args[0], ADMIN_ID)
        self.assertEqual(upsert.await_args.args[2], main_menu(ADMIN_ID))
        send.assert_not_awaited()

    async def test_stale_admin_dashboard_buttons_are_rejected_and_message_removed(self):
        from bot import admin_callback
        set_setting(f"ui_message:{ADMIN_ID}:home", "982")
        track_chat_message(ADMIN_ID, 981)
        query = SimpleNamespace(
            from_user=SimpleNamespace(id=ADMIN_ID),
            message=SimpleNamespace(chat=SimpleNamespace(id=ADMIN_ID), message_id=981),
            answer=AsyncMock(),
        )
        context = SimpleNamespace(bot=SimpleNamespace(delete_message=AsyncMock(return_value=True)))
        with patch("bot.show_pending", new=AsyncMock()) as pending, \
             patch("bot.telegram_api", new=AsyncMock(return_value=True)) as api:
            await admin_callback(query, context, "pending", ["admin", "pending", "0"])
        api.assert_awaited_once()
        self.assertEqual(api.await_args.args[0], "editMessageReplyMarkup")
        query.answer.assert_awaited_once()
        self.assertTrue(query.answer.await_args.kwargs.get("show_alert"))
        self.assertIn("no longer active", query.answer.await_args.args[0])
        context.bot.delete_message.assert_awaited_once_with(chat_id=ADMIN_ID, message_id=981)
        pending.assert_not_awaited()

    async def test_approval_result_reuses_dashboard_instead_of_creating_second_button_message(self):
        from bot import admin_callback
        applicant = 880031
        set_user(applicant, "pending")
        from bot import set_review_evidence
        case = set_review_evidence(applicant, "01/01/2000", [{"kind":"photo", "file_id":key} for key in ("id", "face")])
        set_setting(f"ui_message:{ADMIN_ID}:home", "983")
        query = SimpleNamespace(
            from_user=SimpleNamespace(id=ADMIN_ID),
            message=SimpleNamespace(chat=SimpleNamespace(id=ADMIN_ID), message_id=983),
            answer=AsyncMock(),
        )
        context = SimpleNamespace()
        with patch("bot.delete_review_messages", new=AsyncMock()), \
             patch("bot.send_invitation", new=AsyncMock(return_value="sent")), \
             patch("bot.upsert_admin_dashboard", new=AsyncMock(return_value=983)) as dashboard, \
             patch("bot.send_ui_message", new=AsyncMock()) as send:
            await admin_callback(query, context, "approve", ["admin", "approve", str(applicant), case])
        dashboard.assert_awaited_once()
        self.assertEqual(dashboard.await_args.args[0], ADMIN_ID)
        self.assertIn("APPROVED", dashboard.await_args.args[1])
        send.assert_not_awaited()
        self.assertEqual(get_status(applicant), "approved")


    async def test_dashboard_replacement_refuses_new_instance_until_old_message_is_deleted(self):
        from bot import upsert_ui_message
        from telegram.error import TelegramError
        key = f"ui_message:{ADMIN_ID}:home"
        set_setting(key, "984")
        calls = []
        async def api(method, payload):
            calls.append((method, payload))
            if method == "deleteMessage":
                raise TelegramError("temporary delete failure")
            return True
        with patch("bot.edit_ui_message", new=AsyncMock(side_effect=TelegramError("message cannot be edited"))), \
             patch("bot.telegram_api", new=AsyncMock(side_effect=api)), \
             patch("bot.send_ui_message", new=AsyncMock(return_value={"message_id": 985})) as send:
            with self.assertRaisesRegex(TelegramError, "could not be removed"):
                await upsert_ui_message(ADMIN_ID, ADMIN_ID, "home", "New dashboard", main_menu(ADMIN_ID))
        self.assertEqual([method for method, _ in calls], ["editMessageReplyMarkup", "deleteMessage"])
        self.assertEqual(calls[0][1]["reply_markup"], {"inline_keyboard": []})
        send.assert_not_awaited()
        self.assertEqual(get_setting(key), "984")
        task = db.execute(
            "SELECT reason FROM deletion_tasks WHERE chat_id=? AND message_id=984",
            (ADMIN_ID,),
        ).fetchone()
        self.assertEqual(task["reason"], f"ui:{ADMIN_ID}:home")
        db.execute("DELETE FROM deletion_tasks WHERE chat_id=? AND message_id=984", (ADMIN_ID,))
        db.commit()

    async def test_dashboard_replacement_fails_closed_if_old_keyboard_cannot_be_disabled(self):
        from bot import upsert_ui_message
        from telegram.error import TelegramError
        key = f"ui_message:{ADMIN_ID}:home"
        set_setting(key, "986")
        with patch("bot.edit_ui_message", new=AsyncMock(side_effect=TelegramError("message cannot be edited"))), \
             patch("bot.telegram_api", new=AsyncMock(side_effect=TelegramError("network unavailable"))), \
             patch("bot.send_ui_message", new=AsyncMock()) as send:
            with self.assertRaises(TelegramError):
                await upsert_ui_message(ADMIN_ID, ADMIN_ID, "home", "New dashboard", main_menu(ADMIN_ID))
        send.assert_not_awaited()
        self.assertEqual(get_setting(key), "986")
        db.execute("DELETE FROM deletion_tasks WHERE chat_id=? AND message_id=986", (ADMIN_ID,))
        db.commit()


    async def test_admin_start_disables_previous_dashboard_before_refresh(self):
        set_setting(f"ui_message:{ADMIN_ID}:home", "987")
        track_chat_message(ADMIN_ID, 987)
        message = SimpleNamespace(message_id=988, chat=SimpleNamespace(id=ADMIN_ID))
        user = SimpleNamespace(id=ADMIN_ID, first_name="Admin", last_name=None, username="admin")
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(id=ADMIN_ID, type="private"),
            effective_user=user,
            effective_message=message,
        )
        context = SimpleNamespace(bot=SimpleNamespace(delete_message=AsyncMock(return_value=True)), args=[])
        set_setting("admin_dashboard_cleanup_v1", "done")
        with patch("bot.telegram_api", new=AsyncMock(return_value=True)) as api, \
             patch("bot.edit_ui_message", new=AsyncMock()) as edit, \
             patch("bot.send_ui_message", new=AsyncMock()) as send:
            await start(update, context)
        api.assert_awaited_once()
        self.assertEqual(api.await_args.args[0], "editMessageReplyMarkup")
        self.assertEqual(api.await_args.args[1]["message_id"], 987)
        self.assertEqual(api.await_args.args[1]["reply_markup"], {"inline_keyboard": []})
        context.bot.delete_message.assert_awaited_once_with(chat_id=ADMIN_ID, message_id=988)
        self.assertEqual(get_setting(f"ui_message:{ADMIN_ID}:home"), "987")
        edit.assert_awaited_once()
        self.assertEqual(edit.await_args.args[0:2], (ADMIN_ID, 987))
        send.assert_not_awaited()


    async def test_first_dashboard_refresh_removes_legacy_button_interfaces_but_preserves_review_albums(self):
        from bot import upsert_admin_dashboard
        applicant = 880032
        decided_applicant = 880035
        old_dashboard, current_dashboard = 989, 990
        album_ids = [991, 992]
        decided_album_ids = [994, 995]
        set_user(applicant, "pending", review_ids=album_ids)
        set_user(decided_applicant, "rejected", review_ids=decided_album_ids)
        set_setting(f"ui_message:{ADMIN_ID}:home", str(current_dashboard))
        for message_id in [old_dashboard, current_dashboard, *album_ids, *decided_album_ids]:
            track_chat_message(ADMIN_ID, message_id)
        calls = []
        async def api(method, payload):
            calls.append((method, payload))
            return True
        with patch("bot.telegram_api", new=AsyncMock(side_effect=api)), \
             patch("bot.edit_ui_message", new=AsyncMock()) as edit, \
             patch("bot.send_ui_message", new=AsyncMock()) as send:
            result = await upsert_admin_dashboard(ADMIN_ID, "Updated dashboard", main_menu(ADMIN_ID))
        self.assertEqual(result, current_dashboard)
        self.assertEqual([method for method, _ in calls], ["editMessageReplyMarkup", "deleteMessage"])
        self.assertEqual(calls[0][1]["message_id"], old_dashboard)
        self.assertEqual(calls[1][1]["message_id"], old_dashboard)
        edit.assert_awaited_once()
        send.assert_not_awaited()
        self.assertIsNotNone(get_setting("admin_dashboard_cleanup_v1"))
        self.assertIsNone(db.execute(
            "SELECT message_id FROM chat_messages WHERE chat_id=? AND message_id=?",
            (ADMIN_ID, old_dashboard),
        ).fetchone())
        for message_id in [current_dashboard, *album_ids, *decided_album_ids]:
            self.assertIsNotNone(db.execute(
                "SELECT message_id FROM chat_messages WHERE chat_id=? AND message_id=?",
                (ADMIN_ID, message_id),
            ).fetchone())

    async def test_legacy_dashboard_cleanup_fails_closed_on_telegram_api_failure(self):
        from bot import upsert_admin_dashboard
        from telegram.error import TelegramError
        legacy_id = 993
        track_chat_message(ADMIN_ID, legacy_id)
        with patch("bot.telegram_api", new=AsyncMock(side_effect=TelegramError("network unavailable"))), \
             patch("bot.send_ui_message", new=AsyncMock()) as send:
            with self.assertRaises(TelegramError):
                await upsert_admin_dashboard(ADMIN_ID, "New dashboard", main_menu(ADMIN_ID))
        send.assert_not_awaited()
        self.assertIsNone(get_setting("admin_dashboard_cleanup_v1"))
        db.execute("DELETE FROM chat_messages WHERE chat_id=? AND message_id=?", (ADMIN_ID, legacy_id))
        db.execute("DELETE FROM deletion_tasks WHERE chat_id=? AND message_id=?", (ADMIN_ID, legacy_id))
        db.commit()


    async def test_legacy_cleanup_does_not_queue_unclassified_message_for_deletion(self):
        from bot import upsert_admin_dashboard
        from telegram.error import TelegramError
        incoming_message_id = 994
        track_chat_message(ADMIN_ID, incoming_message_id)
        with patch("bot.telegram_api", new=AsyncMock(side_effect=TelegramError("temporary network failure"))), \
             patch("bot.send_ui_message", new=AsyncMock()) as send:
            with self.assertRaisesRegex(TelegramError, "safely inspect"):
                await upsert_admin_dashboard(ADMIN_ID, "New dashboard", main_menu(ADMIN_ID))
        send.assert_not_awaited()
        task = db.execute(
            "SELECT id FROM deletion_tasks WHERE chat_id=? AND message_id=?",
            (ADMIN_ID, incoming_message_id),
        ).fetchone()
        self.assertIsNone(task)
        self.assertIsNotNone(db.execute(
            "SELECT message_id FROM chat_messages WHERE chat_id=? AND message_id=?",
            (ADMIN_ID, incoming_message_id),
        ).fetchone())
        db.execute("DELETE FROM chat_messages WHERE chat_id=? AND message_id=?", (ADMIN_ID, incoming_message_id))
        db.commit()


    async def test_admin_start_preserves_review_cleanup_reference_when_telegram_refuses_old_deletion(self):
        from bot import reset_private_chat
        applicant = 880033
        old_ids = [996, 997]
        set_user(applicant, "rejected", review_ids=old_ids)
        for message_id in old_ids:
            track_chat_message(ADMIN_ID, message_id)

        async def delete_message(chat_id, message_id):
            if message_id in old_ids:
                raise TelegramError("Message can't be deleted for more than 48 hours")
            return True

        context = SimpleNamespace(bot=SimpleNamespace(delete_message=AsyncMock(side_effect=delete_message)))
        await reset_private_chat(context, ADMIN_ID, command_message_id=998)

        self.assertEqual(json.loads(get_user(applicant)["review_message_ids"]), old_ids)
        for message_id in old_ids:
            task = db.execute(
                "SELECT reason,attempts FROM deletion_tasks WHERE chat_id=? AND message_id=?",
                (ADMIN_ID, message_id),
            ).fetchone()
            self.assertEqual(task["reason"], f"review:{applicant}")
            self.assertEqual(task["attempts"], 0)
            self.assertIsNotNone(db.execute(
                "SELECT message_id FROM chat_messages WHERE chat_id=? AND message_id=?",
                (ADMIN_ID, message_id),
            ).fetchone())


    async def test_unregistered_legacy_dashboard_callback_is_rejected(self):
        from bot import admin_callback
        stale_id = 999
        track_chat_message(ADMIN_ID, stale_id)
        query = SimpleNamespace(
            from_user=SimpleNamespace(id=ADMIN_ID),
            message=SimpleNamespace(chat=SimpleNamespace(id=ADMIN_ID), message_id=stale_id),
            answer=AsyncMock(),
        )
        context = SimpleNamespace(bot=SimpleNamespace(delete_message=AsyncMock(return_value=True)))
        with patch("bot.show_pending", new=AsyncMock()) as pending, \
             patch("bot.telegram_api", new=AsyncMock(return_value=True)) as api:
            await admin_callback(query, context, "pending", ["admin", "pending", "0"])
        pending.assert_not_awaited()
        query.answer.assert_awaited_once()
        self.assertTrue(query.answer.await_args.kwargs.get("show_alert"))
        self.assertIn("no longer active", query.answer.await_args.args[0])
        api.assert_awaited_once()
        context.bot.delete_message.assert_awaited_once_with(chat_id=ADMIN_ID, message_id=stale_id)

    async def test_concurrent_dashboard_triggers_create_only_one_message(self):
        from bot import upsert_admin_dashboard
        set_setting("admin_dashboard_cleanup_v1", "done")
        with patch("bot.send_ui_message", new=AsyncMock(return_value={"message_id": 1000})) as send, \
             patch("bot.edit_ui_message", new=AsyncMock()) as edit:
            results = await asyncio.gather(
                upsert_admin_dashboard(ADMIN_ID, "Dashboard A", main_menu(ADMIN_ID)),
                upsert_admin_dashboard(ADMIN_ID, "Dashboard B", main_menu(ADMIN_ID)),
            )
        self.assertEqual(results, [1000, 1000])
        send.assert_awaited_once()
        edit.assert_awaited_once()
        self.assertEqual(get_setting(f"ui_message:{ADMIN_ID}:home"), "1000")


    async def test_late_callback_updates_canonical_dashboard_not_retired_message(self):
        from bot import edit_query
        set_setting(f"ui_message:{ADMIN_ID}:home", "1002")
        stale_query = SimpleNamespace(
            from_user=SimpleNamespace(id=ADMIN_ID),
            message=SimpleNamespace(chat=SimpleNamespace(id=ADMIN_ID), message_id=1001),
            data="admin:pending:0",
        )
        with patch("bot.edit_ui_message", new=AsyncMock()) as edit:
            await edit_query(stale_query, "Late result", main_menu(ADMIN_ID))
        edit.assert_awaited_once_with(ADMIN_ID, 1002, "Late result", main_menu(ADMIN_ID))


    async def test_old_dashboard_approve_button_cannot_decide_application(self):
        from bot import admin_callback
        applicant = 880034
        stale_dashboard_id = 1003
        set_user(applicant, "pending", review_ids=[1004, 1005])
        set_setting(f"ui_message:{ADMIN_ID}:home", "1002")
        track_chat_message(ADMIN_ID, stale_dashboard_id)
        query = SimpleNamespace(
            from_user=SimpleNamespace(id=ADMIN_ID),
            message=SimpleNamespace(chat=SimpleNamespace(id=ADMIN_ID), message_id=stale_dashboard_id),
            answer=AsyncMock(),
        )
        context = SimpleNamespace(bot=SimpleNamespace(delete_message=AsyncMock(return_value=True)))
        with patch("bot.transition_user", new=AsyncMock(return_value=True)) as transition, \
             patch("bot.send_invitation", new=AsyncMock()) as invite, \
             patch("bot.telegram_api", new=AsyncMock(return_value=True)):
            await admin_callback(query, context, "approve", ["admin", "approve", str(applicant)])
        transition.assert_not_awaited()
        invite.assert_not_awaited()
        self.assertEqual(get_status(applicant), "pending")
        query.answer.assert_awaited_once()
        self.assertIn("no longer active", query.answer.await_args.args[0])
        context.bot.delete_message.assert_awaited_once_with(chat_id=ADMIN_ID, message_id=stale_dashboard_id)


    async def test_legacy_dashboard_delete_failure_blocks_new_dashboard(self):
        from bot import upsert_admin_dashboard
        from telegram.error import TelegramError
        legacy_id = 995
        track_chat_message(ADMIN_ID, legacy_id)
        calls = []
        async def api(method, payload):
            calls.append(method)
            if method == "deleteMessage":
                raise TelegramError("temporary delete failure")
            return True
        with patch("bot.telegram_api", new=AsyncMock(side_effect=api)), \
             patch("bot.send_ui_message", new=AsyncMock()) as send:
            with self.assertRaisesRegex(TelegramError, "legacy admin interface"):
                await upsert_admin_dashboard(ADMIN_ID, "New dashboard", main_menu(ADMIN_ID))
        self.assertEqual(calls, ["editMessageReplyMarkup", "deleteMessage"])
        send.assert_not_awaited()
        self.assertIsNone(get_setting("admin_dashboard_cleanup_v1"))
        task = db.execute(
            "SELECT reason FROM deletion_tasks WHERE chat_id=? AND message_id=?",
            (ADMIN_ID, legacy_id),
        ).fetchone()
        self.assertEqual(task["reason"], "legacy_admin_dashboard")
        db.execute("DELETE FROM chat_messages WHERE chat_id=? AND message_id=?", (ADMIN_ID, legacy_id))
        db.execute("DELETE FROM deletion_tasks WHERE chat_id=? AND message_id=?", (ADMIN_ID, legacy_id))
        db.commit()


    async def test_legacy_cleanup_skips_uneditable_incoming_admin_message(self):
        from bot import upsert_admin_dashboard
        incoming_id = 998
        track_chat_message(ADMIN_ID, incoming_id)
        with patch("bot.telegram_api", new=AsyncMock(side_effect=TelegramError("message can't be edited"))) as api, \
             patch("bot.send_ui_message", new=AsyncMock(return_value={"message_id": 1005})) as send:
            result = await upsert_admin_dashboard(ADMIN_ID, "Current dashboard", main_menu(ADMIN_ID))
        self.assertEqual(result, 1005)
        api.assert_awaited_once()
        send.assert_awaited_once()
        self.assertEqual(get_setting(f"ui_message:{ADMIN_ID}:home"), "1005")
        self.assertIsNone(db.execute(
            "SELECT id FROM deletion_tasks WHERE chat_id=? AND message_id=?",
            (ADMIN_ID, incoming_id),
        ).fetchone())
        self.assertIsNotNone(db.execute(
            "SELECT message_id FROM chat_messages WHERE chat_id=? AND message_id=?",
            (ADMIN_ID, incoming_id),
        ).fetchone())


    async def test_existing_dashboard_is_reused_when_delete_window_has_elapsed(self):
        from bot import upsert_ui_message
        from telegram.error import BadRequest, TelegramError
        key = f"ui_message:{ADMIN_ID}:home"
        set_setting(key, "1008")

        async def api(method, payload):
            if method == "deleteMessage":
                raise BadRequest("Message can't be deleted for more than 48 hours")
            return True

        with patch("bot.edit_ui_message", new=AsyncMock(side_effect=[
            TelegramError("message cannot be edited"), True,
        ])) as edit, \
             patch("bot.telegram_api", new=AsyncMock(side_effect=api)), \
             patch("bot.send_ui_message", new=AsyncMock()) as send:
            result = await upsert_ui_message(ADMIN_ID, ADMIN_ID, "home", "Updated dashboard", main_menu(ADMIN_ID))
        self.assertEqual(result, 1008)
        self.assertEqual(edit.await_count, 2)
        edit.assert_awaited_with(ADMIN_ID, 1008, "Updated dashboard", main_menu(ADMIN_ID))
        send.assert_not_awaited()
        self.assertEqual(get_setting(key), "1008")
        self.assertIsNone(db.execute(
            "SELECT id FROM deletion_tasks WHERE chat_id=? AND message_id=1008",
            (ADMIN_ID,),
        ).fetchone())

    async def test_legacy_dashboard_past_delete_window_is_neutralized_before_new_dashboard(self):
        from bot import upsert_admin_dashboard
        from telegram.error import BadRequest
        legacy_id = 1006
        track_chat_message(ADMIN_ID, legacy_id)

        async def api(method, payload):
            if method == "deleteMessage":
                raise BadRequest("Message can't be deleted for more than 48 hours")
            return True

        with patch("bot.telegram_api", new=AsyncMock(side_effect=api)), \
             patch("bot.edit_ui_message", new=AsyncMock()) as edit, \
             patch("bot.send_ui_message", new=AsyncMock(return_value={"message_id": 1007})) as send:
            result = await upsert_admin_dashboard(ADMIN_ID, "Current dashboard", main_menu(ADMIN_ID))
        self.assertEqual(result, 1007)
        self.assertEqual(edit.await_count, 1)
        self.assertIn("PREVIOUS DASHBOARD REPLACED", edit.await_args.args[2])
        self.assertIsNone(edit.await_args.kwargs.get("reply_markup"))
        send.assert_awaited_once()
        self.assertEqual(get_setting(f"ui_message:{ADMIN_ID}:home"), "1007")
        self.assertIsNone(db.execute(
            "SELECT id FROM deletion_tasks WHERE chat_id=? AND message_id=?",
            (ADMIN_ID, legacy_id),
        ).fetchone())
        self.assertIsNotNone(db.execute(
            "SELECT message_id FROM chat_messages WHERE chat_id=? AND message_id=?",
            (ADMIN_ID, legacy_id),
        ).fetchone())


if __name__ == "__main__":
    unittest.main()
