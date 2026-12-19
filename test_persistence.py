import asyncio
from datetime import datetime, timedelta, timezone
import json
import httpx
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, TelegramError

# Isolate the bot's module-level SQLite connection from any real deployment data.
_TEST_DIR = tempfile.TemporaryDirectory()
os.environ.setdefault("EVIDENCE_KEYS", os.urandom(32).hex())
os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_ID", "10001")
os.environ.setdefault("CHANNEL_ID", "-1001234567890")
os.environ.setdefault("ALLOW_SQLITE", "true")
os.environ["DB_PATH"] = os.path.join(_TEST_DIR.name, "test.sqlite3")

from bot import (MAX_DELETION_ATTEMPTS, ADMIN_ID, CHANNEL_ID, now, audit, clear_session, consent_markup, consent_text, db, delete_message_tracked, dob_day_markup, dob_month_markup, dob_year_markup, edit_prompt, enqueue_deletion, expire_pending_applications, expire_sessions, get_session, get_status, get_setting, get_user, track_chat_message, set_setting, main_menu, rich_content, rich_reply_markup, record_deletion_failure, retry_deletions, retry_community_removals, send_ui_message, deliver_user_status_notice, retry_pending_user_status_notices, replace_user_dashboard, record_profile, save_session, send_invitation, send_approval_notification, set_user, upsert_ui_message, send_review_album, handle_join_request, callback_router, transition_user, set_review_evidence, get_review_evidence, process_upload, withdraw_application, revoke_account, ban_account, unban_account, acquire_worker_lock, edit_ui_message, handle_chat_member)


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


class ApplicantInterfaceTests(unittest.IsolatedAsyncioTestCase):
    def test_consent_screen_has_clear_hierarchy_and_minimal_disclosure(self):
        text = consent_text()
        self.assertIn("<h2>THE BUS STOP</h2>", text)
        self.assertIn("21+", text)
        self.assertNotIn("18+", text)
        self.assertIn("date of birth", text)
        self.assertIn("driver's license", text)
        self.assertIn("selfie", text)
        self.assertIn("manual review", text)
        self.assertIn("Your materials go directly to the administrator for manual review.", text)
        self.assertNotIn("encrypt", text.lower())
        self.assertNotIn("authenticity", text)
        self.assertNotIn("liveness", text)

    def test_dob_picker_is_button_only_for_year_month_and_day(self):
        years = [button for row in dob_year_markup(2).inline_keyboard for button in row]
        months = [button for row in dob_month_markup(2000).inline_keyboard for button in row]
        days = [button for row in dob_day_markup(2000, 2).inline_keyboard for button in row]
        self.assertTrue(any(button.callback_data == "user:dobyear:2006:2" for button in years))
        self.assertTrue(any(button.callback_data == "user:dobmonth:2" for button in months))
        self.assertTrue(any(button.callback_data == "user:dobday:29" for button in days))
        self.assertFalse(any(button.text == "29" for row in dob_day_markup(2001, 2).inline_keyboard for button in row))
        self.assertTrue(all(button.callback_data for button in years + months + days))


    def test_consent_actions_are_button_driven_and_concise(self):
        labels = [button.text for row in consent_markup().inline_keyboard for button in row]
        self.assertEqual(labels, ["Continue", "Cancel"])

    def test_applicant_home_has_direct_entry_button_and_status_control(self):
        labels = [button.text for row in main_menu(700008).inline_keyboard for button in row]
        self.assertEqual(labels[:2], ["Start verification", "Application status"])


    async def test_applicant_prompt_edits_existing_native_message_in_place(self):
        api = AsyncMock(return_value=True)
        payload = {"prompt_message_id": 123}
        with patch("bot.telegram_api", api):
            result = await edit_prompt(
                SimpleNamespace(), 700009, payload, "<h2>02 / 03</h2>"
            )
        self.assertEqual(result, 123)
        self.assertEqual(api.await_args.args[0], "editMessageText")
        self.assertEqual(api.await_args.args[1]["message_id"], 123)
        self.assertEqual(
            api.await_args.args[1]["text"], "02 / 03"
        )

    async def test_identical_message_edit_is_treated_as_idempotent_success(self):
        api = AsyncMock(side_effect=TelegramError("Bad Request: message is not modified"))
        with patch("bot.telegram_api", api):
            result = await edit_ui_message(700010, 456, "<h2>REQUEST STATUS</h2>", main_menu(700010))
        self.assertIsNone(result)
        api.assert_awaited_once()

    async def test_message_edit_still_raises_real_telegram_errors(self):
        api = AsyncMock(side_effect=TelegramError("Bad Request: message to edit not found"))
        with patch("bot.telegram_api", api):
            with self.assertRaisesRegex(TelegramError, "(?i)message to edit not found"):
                await edit_ui_message(700010, 456, "<h2>REQUEST STATUS</h2>", main_menu(700010))

    async def test_user_status_callback_edits_dashboard_with_current_status(self):
        query = SimpleNamespace(
            data="user:status",
            from_user=SimpleNamespace(id=700011),
            message=SimpleNamespace(chat=SimpleNamespace(id=700011), message_id=789),
            answer=AsyncMock(),
        )
        update = SimpleNamespace(callback_query=query)
        with patch("bot.get_status", return_value="pending"), patch("bot.telegram_api", new=AsyncMock(return_value=True)) as api:
            await callback_router(update, SimpleNamespace())
        query.answer.assert_awaited_once()
        api.assert_awaited_once()
        method, payload = api.await_args.args
        self.assertEqual(method, "editMessageText")
        self.assertEqual(payload["chat_id"], 700011)
        self.assertEqual(payload["message_id"], 789)
        self.assertIn("IN REVIEW", payload["text"])
        self.assertIn("awaiting an administrator decision", payload["text"])

    async def test_applicant_prompt_recreates_missing_native_message(self):
        api = AsyncMock(side_effect=[
            TelegramError("message to edit not found"),
            {"message_id": 1000},
        ])
        payload = {"prompt_message_id": 456}
        context = SimpleNamespace(bot=SimpleNamespace(delete_message=AsyncMock(return_value=True)))
        with patch("bot.telegram_api", api):
            result = await edit_prompt(
                context, 700010, payload, "<h2>Continue</h2>"
            )
        context.bot.delete_message.assert_awaited_once_with(chat_id=700010, message_id=456)
        self.assertEqual(result, 1000)
        self.assertEqual(payload["prompt_message_id"], 1000)
        self.assertEqual(api.await_args_list[0].args[0], "editMessageText")
        self.assertEqual(api.await_args_list[1].args[0], "sendMessage")

    def test_inline_keyboard_uses_neutral_unstyled_buttons(self):
        markup = InlineKeyboardMarkup([
            [InlineKeyboardButton("Continue", callback_data="user:consent")],
            [InlineKeyboardButton("Cancel", callback_data="user:cancel")],
        ])
        rows = rich_reply_markup(markup)["inline_keyboard"]
        self.assertEqual(rows, [[{"text": "Continue", "callback_data": "user:consent"}],
                                [{"text": "Cancel", "callback_data": "user:cancel"}]])
        self.assertTrue(all("style" not in button for row in rows for button in row))


    def test_message_formatter_uses_native_text_and_entities(self):
        text, entities = rich_content("<h2>🚏 THE BUS STOP</h2><p><b>PRIVATE COMMUNITY · 18+</b></p><p><i>Access is by approval.</i></p>")
        self.assertEqual(text, "🚏 THE BUS STOP\n\nPRIVATE COMMUNITY · 18+\n\nAccess is by approval.")
        self.assertEqual([entity["type"] for entity in entities], ["bold", "bold", "italic"])
        self.assertEqual(entities[0], {"type": "bold", "offset": 0, "length": 15})
        self.assertEqual(entities[1]["offset"], 17)
        self.assertEqual(entities[2]["type"], "italic")
        self.assertEqual(entities[2]["offset"], 42)

    def test_message_formatter_uses_utf16_offsets_for_emoji(self):
        text, entities = rich_content("<b>🚏</b> x")
        self.assertEqual(text, "🚏 x")
        self.assertEqual(entities, [{"type": "bold", "offset": 0, "length": 2}])

    async def test_send_ui_message_uses_native_message_api_and_neutral_buttons(self):
        api = AsyncMock(return_value={"message_id": 2000})
        with patch("bot.telegram_api", api):
            result = await send_ui_message(700011, "<h2>Welcome</h2>", consent_markup())
        self.assertEqual(result["message_id"], 2000)
        self.assertEqual(api.await_args.args[0], "sendMessage")
        payload = api.await_args.args[1]
        self.assertEqual(payload["text"], "Welcome")
        buttons = payload["reply_markup"]["inline_keyboard"]
        self.assertNotIn("style", buttons[0][0])
        self.assertNotIn("style", buttons[1][0])


    async def test_review_album_keeps_same_type_uploads_in_one_media_group(self):
        api = AsyncMock(side_effect=[
            [{"message_id": 8101}, {"message_id": 8102}],
            True,
        ])
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("Approve", callback_data="admin:approve:1")]])
        with patch("bot.telegram_api", api):
            ids = await send_review_album(
                10001,
                ({"kind": "photo", "file_id": "license-photo"}, {"kind": "photo", "file_id": "selfie-photo"}),
                "NEW APPLICATION", [], keyboard,
            )
        self.assertEqual(ids, [8101, 8102])
        self.assertEqual(api.await_args_list[0].args[0], "sendMediaGroup")
        self.assertIs(api.await_args_list[0].args[1]["protect_content"], True)
        media = api.await_args_list[0].args[1]["media"]
        self.assertEqual([item["type"] for item in media], ["photo", "photo"])
        self.assertEqual(media[0]["caption"], "NEW APPLICATION")
        self.assertEqual(api.await_args_list[1].args[0], "editMessageReplyMarkup")

    async def test_review_album_falls_back_when_inline_controls_cannot_attach(self):
        api = AsyncMock(side_effect=[
            [{"message_id": 8301}, {"message_id": 8302}],
            TelegramError("cannot edit media-group keyboard"),
        ])
        fallback = AsyncMock(return_value={"message_id": 8303})
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("Approve", callback_data="admin:approve:3")]])
        with patch("bot.telegram_api", api), patch("bot.send_ui_message", fallback):
            ids = await send_review_album(
                10001,
                ({"kind": "photo", "file_id": "license"}, {"kind": "photo", "file_id": "selfie"}),
                "NEW APPLICATION", [], keyboard,
            )
        self.assertEqual(ids, [8301, 8302, 8303])
        fallback.assert_awaited_once()
        self.assertEqual(fallback.await_args.args[0], 10001)
        self.assertEqual(fallback.await_args.args[2], keyboard)

    async def test_mixed_review_uploads_are_normalized_to_document_album(self):
        class Download:
            content = b"image-bytes"
            def raise_for_status(self):
                return None

        class Response:
            def raise_for_status(self):
                return None
            def json(self):
                return {"ok": True, "result": [{"message_id": 8201}, {"message_id": 8202}]}

        class Client:
            def __init__(self):
                self.posts = []
            async def get(self, url):
                self.download_url = url
                return Download()
            async def post(self, url, **kwargs):
                self.posts.append((url, kwargs))
                return Response()

        client = Client()
        api = AsyncMock(side_effect=[{"file_path": "photos/file.jpg"}, True])
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("Approve", callback_data="admin:approve:2")]])
        with patch("bot.API_CLIENT", client), patch("bot.telegram_api", api):
            ids = await send_review_album(
                10001,
                ({"kind": "document", "file_id": "license-document"}, {"kind": "photo", "file_id": "selfie-photo"}),
                "NEW APPLICATION", [], keyboard,
            )
        self.assertEqual(ids, [8201, 8202])
        payload = client.posts[0][1]
        import json
        self.assertEqual(payload["data"]["protect_content"], "true")
        media = json.loads(payload["data"]["media"])
        self.assertEqual([item["type"] for item in media], ["document", "document"])
        self.assertEqual(media[0]["media"], "license-document")
        self.assertEqual(media[1]["media"], "attach://review_image_1")
        self.assertEqual(payload["files"]["review_image_1"][1], b"image-bytes")

    async def test_top_level_ui_message_is_edited_instead_of_duplicated(self):
        set_setting = __import__("bot").set_setting
        set_setting("ui_message:700090:home", "4321")
        edit = AsyncMock(return_value=True)
        send = AsyncMock()
        with patch("bot.edit_ui_message", edit), patch("bot.send_ui_message", send):
            result = await upsert_ui_message(700090, 700090, "home", "<h2>Updated</h2>")
        self.assertEqual(result, 4321)
        edit.assert_awaited_once_with(700090, 4321, "<h2>Updated</h2>", None)
        send.assert_not_awaited()
        db.execute("DELETE FROM settings WHERE key=?", ("ui_message:700090:home",))
        db.commit()

    async def test_top_level_ui_message_replaces_stale_message_and_tracks_new_id(self):
        from bot import set_setting
        set_setting("ui_message:700091:home", "4322")
        edit = AsyncMock(side_effect=TelegramError("message to edit not found"))
        api = AsyncMock(return_value=True)
        send = AsyncMock(return_value={"message_id": 5432})
        with patch("bot.edit_ui_message", edit), patch("bot.telegram_api", api), patch("bot.send_ui_message", send):
            result = await upsert_ui_message(700091, 700091, "home", "<h2>Replacement</h2>")
        self.assertEqual(result, 5432)
        self.assertEqual(get_setting("ui_message:700091:home"), "5432")
        self.assertEqual(api.await_count, 2)
        self.assertEqual(api.await_args_list[0].args[0], "editMessageReplyMarkup")
        self.assertEqual(
            api.await_args_list[0].args[1],
            {"chat_id": 700091, "message_id": 4322, "reply_markup": {"inline_keyboard": []}},
        )
        self.assertEqual(
            api.await_args_list[1].args,
            ("deleteMessage", {"chat_id": 700091, "message_id": 4322}),
        )
        send.assert_awaited_once()
        db.execute("DELETE FROM settings WHERE key=?", ("ui_message:700091:home",))
        db.commit()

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
        from bot import vault
        self.assertNotIn("2000-01-02", payload)
        self.assertNotIn("file-id", payload)
        payload = vault.open(f"payload:{user_id}", payload)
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
        values = (row["actor_id"], row["target_id"], row["event"]) if isinstance(row, dict) else tuple(row)
        self.assertEqual(values, (10001, 700005, "trusted_authorized"))



class InvitationDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_invitation_is_persisted_and_delivery_status_is_updated(self):
        user_id = 799991235

        class FakeBot:
            async def create_chat_invite_link(self, **kwargs):
                return SimpleNamespace(invite_link="https://t.me/+unit-test")

            async def send_message(self, *args, **kwargs):
                return True

        set_user(user_id, "approved", [], source="application")
        with patch("bot.telegram_api", AsyncMock(return_value={"message_id": 3000})):
            result = await send_invitation(SimpleNamespace(bot=FakeBot()), user_id)
        row = db.execute(
            "SELECT invite_link,delivery_status,notification_status FROM invite_links WHERE user_id=?",
            (user_id,),
        ).fetchone()
        self.assertEqual(result, "sent")
        self.assertEqual(
            (row["invite_link"], row["delivery_status"], row["notification_status"]),
            ("https://t.me/+unit-test", "sent", "sent"),
        )
        with patch("bot.telegram_api", AsyncMock()) as repeated_api:
            self.assertEqual(await send_invitation(SimpleNamespace(bot=FakeBot()), user_id), "already_sent")
            repeated_api.assert_not_awaited()
        db.execute("DELETE FROM invite_links WHERE user_id=?", (user_id,))
        db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        db.commit()



    async def test_approval_replaces_pending_message_with_one_private_access_request_dm(self):
        user_id = 7999912351
        set_user(user_id, "approved", [])
        db.execute(
            "INSERT INTO invite_links(user_id,invite_link,expires_at,updated_at,delivery_status,notification_status) "
            "VALUES(?,?,?,?,?,?)",
            (user_id, "https://t.me/+private-request-test",
             (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat(),
             now(), "pending", "pending"),
        )
        db.commit()
        home_key = f"ui_message:{user_id}:home"
        set_setting(home_key, "2999")
        db.execute(
            "INSERT INTO chat_messages(chat_id,message_id,created_at) VALUES(?,?,?)",
            (user_id, 2999, now()),
        )
        db.commit()
        api = AsyncMock(side_effect=[
            True,
            True,
            {"message_id": 3000},
        ])
        with patch("bot.telegram_api", api):
            result = await send_approval_notification(user_id)
        self.assertEqual(result, "sent")
        self.assertEqual(
            [call.args[0] for call in api.await_args_list],
            ["editMessageReplyMarkup", "deleteMessage", "sendMessage"],
        )
        sent_payload = api.await_args_list[2].args[1]
        self.assertIn("Your verification has been approved.", sent_payload["text"])
        self.assertIn("authorized to request access", sent_payload["text"])
        self.assertNotIn("check back", sent_payload["text"].lower())
        self.assertNotIn("🚏", sent_payload["text"])
        keyboard = sent_payload["reply_markup"]["inline_keyboard"]
        self.assertEqual(len(keyboard), 1)
        self.assertEqual(len(keyboard[0]), 1)
        self.assertEqual(keyboard[0][0], {
            "text": "REQUEST CHANNEL ACCESS",
            "url": "https://t.me/+private-request-test",
        })
        self.assertEqual(get_setting(home_key), "3000")
        self.assertIsNone(db.execute(
            "SELECT message_id FROM chat_messages WHERE chat_id=? AND message_id=?",
            (user_id, 2999),
        ).fetchone())
        db.execute("DELETE FROM invite_links WHERE user_id=?", (user_id,))
        db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        db.execute("DELETE FROM settings WHERE key=?", (home_key,))
        db.execute("DELETE FROM chat_messages WHERE chat_id=?", (user_id,))
        db.commit()

    async def test_approval_dm_is_not_sent_if_old_status_message_cannot_be_deleted(self):
        user_id = 799991235
        home_key = f"ui_message:{user_id}:home"
        set_user(user_id, "approved", [], source="application")
        db.execute(
            "INSERT INTO invite_links(user_id,invite_link,expires_at,updated_at,delivery_status,notification_status) "
            "VALUES(?,?,?,?,?,?)",
            (user_id, "https://t.me/+old-message-cleanup",
             (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat(),
             now(), "sent", "pending"),
        )
        db.commit()
        set_setting(home_key, "2998")

        async def api(method, payload):
            if method == "deleteMessage":
                raise TelegramError("temporary delete failure")
            return True

        with patch("bot.telegram_api", new=AsyncMock(side_effect=api)) as request:
            result = await send_approval_notification(user_id)
        self.assertEqual(result, "failed")
        self.assertEqual([call.args[0] for call in request.await_args_list], [
            "editMessageReplyMarkup", "deleteMessage",
        ])
        self.assertEqual(get_setting(home_key), "2998")
        task = db.execute(
            "SELECT reason FROM deletion_tasks WHERE chat_id=? AND message_id=2998",
            (user_id,),
        ).fetchone()
        self.assertEqual(task["reason"], "approved_status_replaced")
        row = db.execute(
            "SELECT notification_status FROM invite_links WHERE user_id=?", (user_id,)
        ).fetchone()
        self.assertEqual(row["notification_status"], "failed")
        db.execute("DELETE FROM deletion_tasks WHERE chat_id=? AND message_id=2998", (user_id,))
        db.execute("DELETE FROM invite_links WHERE user_id=?", (user_id,))
        db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        db.execute("DELETE FROM settings WHERE key=?", (home_key,))
        db.commit()

    async def test_approval_dm_failure_is_recorded_and_explicitly_retryable(self):
        user_id = 799991236
        set_user(user_id, "approved", [], source="application")
        db.execute(
            "INSERT INTO invite_links(user_id,invite_link,expires_at,updated_at,delivery_status,notification_status) "
            "VALUES(?,?,?,?,?,?)",
            (user_id, "https://t.me/+notify-test",
             (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat(),
             now(), "sent", "pending"),
        )
        db.commit()
        with patch("bot.send_ui_message", AsyncMock(side_effect=TelegramError("blocked by user"))) as failed:
            result = await send_approval_notification(user_id)
        row = db.execute(
            "SELECT delivery_status,notification_status FROM invite_links WHERE user_id=?",
            (user_id,),
        ).fetchone()
        self.assertEqual(result, "failed")
        self.assertEqual((row["delivery_status"], row["notification_status"]), ("sent", "failed"))
        failed.assert_awaited_once()
        with patch("bot.send_ui_message", AsyncMock(return_value={"message_id": 3100})) as retried:
            self.assertEqual(await send_approval_notification(user_id, force=True), "sent")
            retried.assert_awaited_once()
        row = db.execute(
            "SELECT delivery_status,notification_status FROM invite_links WHERE user_id=?",
            (user_id,),
        ).fetchone()
        self.assertEqual((row["delivery_status"], row["notification_status"]), ("sent", "sent"))
        db.execute("DELETE FROM invite_links WHERE user_id=?", (user_id,))
        db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        db.commit()

    async def test_notification_sending_state_prevents_automatic_duplicate(self):
        user_id = 799991237
        set_user(user_id, "approved", [], source="application")
        db.execute(
            "INSERT INTO invite_links(user_id,invite_link,expires_at,updated_at,delivery_status,notification_status) "
            "VALUES(?,?,?,?,?,?)",
            (user_id, "https://t.me/+ambiguous-test",
             (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat(),
             now(), "sent", "sending"),
        )
        db.commit()
        with patch("bot.send_ui_message", AsyncMock()) as sender:
            self.assertEqual(await send_approval_notification(user_id), "in_progress")
            sender.assert_not_awaited()
        db.execute("DELETE FROM invite_links WHERE user_id=?", (user_id,))
        db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        db.commit()


class PostgresMigrationTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("DATABASE_URL"), "requires PostgreSQL integration job")
    def test_sqlite_import_preserves_state_but_discards_legacy_dob(self):
        from migrate_sqlite_to_postgres import migrate
        import psycopg
        from psycopg.rows import dict_row

        user_id = 799991234
        with tempfile.NamedTemporaryFile(suffix=".sqlite3") as handle:
            source = sqlite3.connect(handle.name)
            source.executescript("""
                CREATE TABLE users (
                    user_id INTEGER PRIMARY KEY, status TEXT NOT NULL, dob TEXT,
                    updated_at TEXT NOT NULL, review_message_ids TEXT,
                    keep_review INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL DEFAULT 'application'
                );
                CREATE TABLE review_evidence (
                    user_id INTEGER PRIMARY KEY, dob TEXT NOT NULL, assets TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE sessions (user_id INTEGER PRIMARY KEY, stage TEXT NOT NULL, payload TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE user_profiles (user_id INTEGER PRIMARY KEY, first_name TEXT NOT NULL, last_name TEXT NOT NULL, username TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE chat_messages (chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(chat_id,message_id));
                CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE deletion_tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
                    reason TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT,
                    created_at TEXT NOT NULL, UNIQUE(chat_id,message_id)
                );
                CREATE TABLE audit_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, actor_id INTEGER NOT NULL, target_id INTEGER NOT NULL,
                    event TEXT NOT NULL, detail TEXT, created_at TEXT NOT NULL
                );
                CREATE TABLE invite_links (
                    user_id INTEGER PRIMARY KEY, invite_link TEXT NOT NULL, expires_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL, delivery_status TEXT NOT NULL DEFAULT 'pending'
                );
                CREATE TABLE community_removal_tasks (
                    user_id INTEGER PRIMARY KEY, attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT, created_at TEXT NOT NULL, next_attempt_at TEXT NOT NULL DEFAULT ''
                );
            """)
            source.execute(
                "INSERT INTO users VALUES(?,?,?,?,?,?,?)",
                (user_id, "approved", "1990-01-01", "2026-12-01T00:00:00+00:00", "[]", 0, "application"),
            )
            source.execute(
                "INSERT INTO user_profiles VALUES(?,?,?,?,?)",
                (user_id, "Migration", "Profile", "migration_user", "2026-12-01T00:00:00+00:00"),
            )
            source.execute(
                "INSERT INTO chat_messages VALUES(?,?,?)",
                (user_id, 654321, "2026-12-01T00:00:00+00:00"),
            )
            source.execute(
                "INSERT INTO review_evidence VALUES(?,?,?,?)",
                (user_id, "01/02/2000", '[{"kind":"photo","file_id":"archive-license"},{"kind":"document","file_id":"archive-selfie"}]', "2026-12-01T00:00:00+00:00"),
            )
            source.execute(
                "INSERT INTO sessions VALUES(?,?,?,?)",
                (user_id, "selfie", '{"dob":"1990-01-01","license_file_id":"abc"}', "2026-12-01T00:00:00+00:00"),
            )
            source.execute("INSERT INTO settings VALUES(?,?)", ("verification_channel_id", "-100123"))
            source.execute(
                "INSERT INTO deletion_tasks(chat_id,message_id,reason,created_at) VALUES(?,?,?,?)",
                (-100123, 456, "migration-test", "2026-12-01T00:00:00+00:00"),
            )
            source.execute(
                "INSERT INTO audit_events VALUES(?,?,?,?,?,?)",
                (799991234, 10001, user_id, "approved", None, "2026-12-01T00:00:00+00:00"),
            )
            source.execute(
                "INSERT INTO invite_links VALUES(?,?,?,?,?)",
                (user_id, "https://t.me/+migration", "2026-12-02T00:00:00+00:00", "2026-12-01T00:00:00+00:00", "failed"),
            )
            source.execute(
                "INSERT INTO community_removal_tasks VALUES(?,?,?,?,?)",
                (user_id, 2, "TelegramError", "2026-12-01T00:00:00+00:00", "2026-12-01T00:10:00+00:00"),
            )
            source.execute("ALTER TABLE community_removal_tasks ADD COLUMN action TEXT NOT NULL DEFAULT 'remove'")
            source.execute("UPDATE community_removal_tasks SET action='ban' WHERE user_id=?", (user_id,))
            source.execute(
                "INSERT INTO community_removal_tasks VALUES(?,?,?,?,?,?)",
                (user_id + 1, 1, None, "2026-12-01T00:00:00+00:00", "", "unban"),
            )
            source.commit()
            source.close()

            # Simulate an existing PostgreSQL database created before the action column existed,
            # and prove the migration itself creates the two required supporting tables.
            with psycopg.connect(os.environ["DATABASE_URL"]) as legacy_target:
                legacy_target.execute("ALTER TABLE community_removal_tasks DROP COLUMN IF EXISTS action")
                legacy_target.execute("DROP TABLE IF EXISTS chat_messages")
                legacy_target.execute("DROP TABLE IF EXISTS user_profiles")
            migrate(handle.name, os.environ["DATABASE_URL"])
            target = psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row)
            try:
                user = target.execute("SELECT status,dob FROM users WHERE user_id=%s", (user_id,)).fetchone()
                session = target.execute("SELECT stage,payload FROM sessions WHERE user_id=%s", (user_id,)).fetchone()
                profile = target.execute("SELECT first_name,last_name,username FROM user_profiles WHERE user_id=%s", (user_id,)).fetchone()
                tracked_message = target.execute("SELECT message_id FROM chat_messages WHERE chat_id=%s", (user_id,)).fetchone()
                evidence = target.execute("SELECT dob,assets FROM review_evidence WHERE user_id=%s", (user_id,)).fetchone()
                setting = target.execute("SELECT value FROM settings WHERE key=%s", ("verification_channel_id",)).fetchone()
                task = target.execute("SELECT reason FROM deletion_tasks WHERE chat_id=%s AND message_id=%s", (-100123, 456)).fetchone()
                event = target.execute("SELECT event,target_id FROM audit_events WHERE id=%s", (799991234,)).fetchone()
                invite = target.execute("SELECT delivery_status,notification_status FROM invite_links WHERE user_id=%s", (user_id,)).fetchone()
                removal = target.execute("SELECT attempts,last_error,action FROM community_removal_tasks WHERE user_id=%s", (user_id,)).fetchone()
                self.assertEqual((user["status"], user["dob"]), ("approved", None))
                self.assertEqual(session["stage"], "selfie")
                self.assertEqual((profile["first_name"], profile["last_name"], profile["username"]), ("Migration", "Profile", "migration_user"))
                self.assertEqual(tracked_message["message_id"], 654321)
                self.assertEqual(evidence["dob"], "01/02/2000")
                self.assertIn("archive-license", evidence["assets"])
                self.assertIsNone(setting)
                self.assertEqual(task["reason"], "migration-test")
                self.assertEqual((event["event"], event["target_id"]), ("approved", user_id))
                self.assertEqual((invite["delivery_status"], invite["notification_status"]), ("failed", "pending"))
                self.assertEqual((removal["attempts"], removal["last_error"], removal["action"]), (2, "TelegramError", "ban"))
                imported_unban = target.execute("SELECT action FROM community_removal_tasks WHERE user_id=%s", (user_id + 1,)).fetchone()
                self.assertEqual(imported_unban["action"], "unban")
                # The migration also upgrades an already-existing legacy target table.
                columns = {row["column_name"] for row in target.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name='community_removal_tasks'"
                ).fetchall()}
                self.assertIn("action", columns)
            finally:
                target.execute("DELETE FROM review_evidence WHERE user_id=%s", (user_id,))
                target.execute("DELETE FROM users WHERE user_id=%s", (user_id,))
                target.execute("DELETE FROM sessions WHERE user_id=%s", (user_id,))
                target.execute("DELETE FROM user_profiles WHERE user_id=%s", (user_id,))
                target.execute("DELETE FROM chat_messages WHERE chat_id=%s", (user_id,))
                target.execute("DELETE FROM settings WHERE key=%s", ("verification_channel_id",))
                target.execute("DELETE FROM deletion_tasks WHERE chat_id=%s AND message_id=%s", (-100123, 456))
                target.execute("DELETE FROM audit_events WHERE id=%s", (799991234,))
                target.execute("DELETE FROM invite_links WHERE user_id=%s", (user_id,))
                target.execute("DELETE FROM community_removal_tasks WHERE user_id=%s", (user_id,))
                target.execute("DELETE FROM community_removal_tasks WHERE user_id=%s", (user_id + 1,))
                target.commit()
                target.close()


class AsyncPrivacyWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_stale_submission_with_archived_evidence_becomes_reviewable_pending_case(self):
        user_id = 700008
        set_user(user_id, "submitting", [])
        db.execute(
            "INSERT INTO review_evidence(user_id,dob,assets,created_at) VALUES(?,?,?,?)",
            (user_id, "01/01/2000", '[{"kind":"photo","file_id":"stale-license"},{"kind":"photo","file_id":"stale-selfie"}]', now()),
        )
        db.execute(
            "UPDATE users SET updated_at='2000-01-01T00:00:00+00:00' WHERE user_id=?",
            (user_id,),
        )
        db.commit()
        context = SimpleNamespace(bot=SimpleNamespace())

        with patch("bot.send_ui_message", AsyncMock()) as alert:
            await expire_pending_applications(context)
        alert.assert_awaited_once()
        self.assertIn(str(user_id), alert.await_args.args[1])

        self.assertEqual(get_status(user_id), "pending")
        evidence = db.execute(
            "SELECT dob,assets FROM review_evidence WHERE user_id=?", (user_id,)
        ).fetchone()
        self.assertIsNotNone(evidence)
        self.assertEqual(evidence["dob"], "01/01/2000")
        self.assertEqual(db.execute(
            "SELECT COUNT(*) n FROM deletion_tasks WHERE reason=?", (f"review:{user_id}",)
        ).fetchone()["n"], 0)
        db.execute("DELETE FROM review_evidence WHERE user_id=?", (user_id,))
        db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
        db.commit()

    async def test_stale_submission_with_saved_album_ids_preserves_delivered_review(self):
        user_id = 700009
        album_ids = [81001, 81002]
        set_user(user_id, "submitting", album_ids)
        db.execute(
            "INSERT INTO review_evidence(user_id,dob,assets,created_at) VALUES(?,?,?,?)",
            (user_id, "01/02/2000", '[{"kind":"photo","file_id":"saved-license"},{"kind":"photo","file_id":"saved-selfie"}]', now()),
        )
        db.execute(
            "UPDATE users SET updated_at='2000-01-01T00:00:00+00:00' WHERE user_id=?",
            (user_id,),
        )
        db.commit()

        with patch("bot.send_ui_message", AsyncMock()) as alert:
            await expire_pending_applications(SimpleNamespace(bot=SimpleNamespace()))

        self.assertEqual(get_status(user_id), "pending")
        row = db.execute(
            "SELECT review_message_ids FROM users WHERE user_id=?", (user_id,)
        ).fetchone()
        self.assertEqual(json.loads(row["review_message_ids"]), album_ids)
        self.assertIsNotNone(db.execute(
            "SELECT user_id FROM review_evidence WHERE user_id=?", (user_id,)
        ).fetchone())
        self.assertEqual(db.execute(
            "SELECT COUNT(*) n FROM deletion_tasks WHERE reason=?", (f"review:{user_id}",)
        ).fetchone()["n"], 0)
        alert.assert_awaited_once()
        self.assertIn("original review album", alert.await_args.args[1])
        self.assertIn("do not restore a duplicate", alert.await_args.args[1])

        db.execute("DELETE FROM review_evidence WHERE user_id=?", (user_id,))
        db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
        db.commit()

    async def test_stale_submission_with_saved_album_ids_reports_missing_evidence(self):
        user_id = 700010
        album_ids = [81011, 81012]
        set_user(user_id, "submitting", album_ids)
        db.execute(
            "UPDATE users SET updated_at='2000-01-01T00:00:00+00:00' WHERE user_id=?",
            (user_id,),
        )
        db.commit()

        with patch("bot.send_ui_message", AsyncMock()) as alert:
            await expire_pending_applications(SimpleNamespace(bot=SimpleNamespace()))

        self.assertEqual(get_status(user_id), "pending")
        row = db.execute(
            "SELECT review_message_ids FROM users WHERE user_id=?", (user_id,)
        ).fetchone()
        self.assertEqual(json.loads(row["review_message_ids"]), album_ids)
        self.assertIn("database evidence record is missing", alert.await_args.args[1])
        self.assertEqual(db.execute(
            "SELECT COUNT(*) n FROM deletion_tasks WHERE reason=?", (f"review:{user_id}",)
        ).fetchone()["n"], 0)

        db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
        db.commit()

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
        track_chat_message(chat_id, message_id)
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
        self.assertIsNone(db.execute(
            "SELECT message_id FROM chat_messages WHERE chat_id=? AND message_id=?",
            (chat_id, message_id),
        ).fetchone())

    async def test_review_deletion_upgrades_existing_generic_retry_reason(self):
        from bot import enqueue_deletion, delete_message_tracked
        chat_id, message_id, applicant = 10003, 987657, 700099
        track_chat_message(chat_id, message_id)
        enqueue_deletion(chat_id, message_id, "start_chat_reset")

        class FailingBot:
            async def delete_message(self, **kwargs):
                raise TelegramError("temporary network failure")

        result = await delete_message_tracked(
            SimpleNamespace(bot=FailingBot()), chat_id, message_id, f"review:{applicant}"
        )
        self.assertFalse(result)
        task = db.execute(
            "SELECT reason FROM deletion_tasks WHERE chat_id=? AND message_id=?",
            (chat_id, message_id),
        ).fetchone()
        self.assertEqual(task["reason"], f"review:{applicant}")
        db.execute("DELETE FROM deletion_tasks WHERE chat_id=? AND message_id=?", (chat_id, message_id))
        db.execute("DELETE FROM chat_messages WHERE chat_id=? AND message_id=?", (chat_id, message_id))
        db.commit()


    async def test_already_missing_message_clears_tracking_without_retry(self):
        chat_id, message_id = 10002, 987656
        track_chat_message(chat_id, message_id)
        enqueue_deletion(chat_id, message_id, "review:700099")

        class AlreadyMissingBot:
            async def delete_message(self, **kwargs):
                raise BadRequest("Message to delete not found")

        result = await delete_message_tracked(
            SimpleNamespace(bot=AlreadyMissingBot()), chat_id, message_id, "review:700099"
        )
        self.assertTrue(result)
        self.assertIsNone(db.execute(
            "SELECT id FROM deletion_tasks WHERE chat_id=? AND message_id=?",
            (chat_id, message_id),
        ).fetchone())
        self.assertIsNone(db.execute(
            "SELECT message_id FROM chat_messages WHERE chat_id=? AND message_id=?",
            (chat_id, message_id),
        ).fetchone())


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

    async def test_expiration_claims_state_before_deleting_review_evidence(self):
        user_id = 700007
        set_user(user_id, "pending", [99001])
        db.execute(
            "UPDATE users SET updated_at='2000-01-01T00:00:00+00:00' WHERE user_id=?",
            (user_id,),
        )
        db.commit()
        context = SimpleNamespace(bot=SimpleNamespace())

        with patch("bot.delete_review_messages", AsyncMock()) as deletion:
            self.assertEqual(await expire_pending_applications(context, days=30), 1)
        self.assertEqual(get_status(user_id), "expired")
        deletion.assert_not_awaited()
        task_ids = db.execute(
            "SELECT message_id FROM deletion_tasks WHERE chat_id=? AND reason=? ORDER BY message_id",
            (ADMIN_ID, f"review:{user_id}"),
        ).fetchall()
        self.assertEqual([row["message_id"] for row in task_ids], [99001])
        db.execute("DELETE FROM deletion_tasks WHERE chat_id=? AND reason=?", (ADMIN_ID, f"review:{user_id}"))
        db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        db.commit()

    async def test_expiration_losing_race_to_approval_preserves_review_evidence(self):
        user_id = 700008
        set_user(user_id, "pending", [99002, 99003])
        db.execute(
            "UPDATE users SET updated_at='2000-01-01T00:00:00+00:00' WHERE user_id=?",
            (user_id,),
        )
        db.commit()
        context = SimpleNamespace(bot=SimpleNamespace())
        def approval_wins(target):
            if target == user_id:
                self.assertTrue(transition_user(target, "pending", "approved"))
            return False

        with patch("bot.claim_expiration_and_queue_cleanup", side_effect=approval_wins) as claim:
            self.assertEqual(await expire_pending_applications(context, days=30), 0)
        self.assertEqual(get_status(user_id), "approved")
        claim.assert_called_once_with(user_id)
        row = db.execute("SELECT review_message_ids FROM users WHERE user_id=?", (user_id,)).fetchone()
        self.assertEqual(json.loads(row["review_message_ids"]), [99002, 99003])
        db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        db.commit()



class AdmissionRevocationSerializationTests(unittest.IsolatedAsyncioTestCase):
    def update(self, user_id):
        return SimpleNamespace(
            chat_join_request=SimpleNamespace(
                chat=SimpleNamespace(id=CHANNEL_ID),
                from_user=SimpleNamespace(
                    id=user_id, first_name="Test", last_name="Member", username=f"member{user_id}",
                ),
            )
        )

    async def test_revocation_waits_for_inflight_approved_admission(self):
        user_id = 700010
        set_user(user_id, "approved", [])
        admission_started = asyncio.Event()
        release_admission = asyncio.Event()
        events = []

        class FakeBot:
            async def approve_chat_join_request(self, chat_id, target):
                events.append("admit")
                admission_started.set()
                await release_admission.wait()

            async def decline_chat_join_request(self, chat_id, target):
                events.append("decline")

            async def ban_chat_member(self, chat_id, target):
                events.append("ban")

            async def unban_chat_member(self, chat_id, target, only_if_banned=True):
                events.append("unban")

        context = SimpleNamespace(bot=FakeBot())
        admission = asyncio.create_task(handle_join_request(self.update(user_id), context))
        await admission_started.wait()
        revocation = asyncio.create_task(revoke_account(context, user_id))
        await asyncio.sleep(0)
        self.assertFalse(revocation.done())
        release_admission.set()
        await admission
        await revocation
        self.assertEqual(events, ["admit", "ban", "unban"])
        self.assertEqual(get_status(user_id), "revoked")
        db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        db.commit()

    async def test_join_request_waits_for_revocation_then_is_declined(self):
        user_id = 700011
        set_user(user_id, "approved", [])
        db.execute(
            "INSERT INTO invite_links(user_id,invite_link,expires_at,updated_at,delivery_status) "
            "VALUES(?,?,?,?,?)",
            (user_id, "https://t.me/+serialized-revoke", "2099-01-01T00:00:00+00:00", now(), "sent"),
        )
        db.commit()
        revocation_started = asyncio.Event()
        release_revocation = asyncio.Event()
        events = []

        class FakeBot:
            async def revoke_chat_invite_link(self, chat_id, invite_link):
                events.append("revoke-link")
                revocation_started.set()
                await release_revocation.wait()

            async def approve_chat_join_request(self, chat_id, target):
                events.append("admit")

            async def decline_chat_join_request(self, chat_id, target):
                events.append("decline")

            async def ban_chat_member(self, chat_id, target):
                events.append("ban")

            async def unban_chat_member(self, chat_id, target, only_if_banned=True):
                events.append("unban")

        context = SimpleNamespace(bot=FakeBot())
        revocation = asyncio.create_task(revoke_account(context, user_id))
        await revocation_started.wait()
        admission = asyncio.create_task(handle_join_request(self.update(user_id), context))
        await asyncio.sleep(0)
        self.assertFalse(admission.done())
        release_revocation.set()
        await revocation
        await admission
        self.assertEqual(events, ["revoke-link", "ban", "unban", "decline"])
        self.assertEqual(get_status(user_id), "revoked")
        db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        db.commit()


class ExpirationRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_old_expiration_cleanup_cannot_erase_new_submission_review_ids(self):
        user_id = 700009
        set_user(user_id, "expired", [99011])
        enqueue_deletion(ADMIN_ID, 99011, f"review:{user_id}")
        # A later application is now active with different review evidence.
        set_user(user_id, "pending", [99111, 99112])

        class FakeBot:
            async def delete_message(self, **kwargs):
                return None

        await retry_deletions(SimpleNamespace(bot=FakeBot()))
        row = db.execute(
            "SELECT review_message_ids FROM users WHERE user_id=?", (user_id,)
        ).fetchone()
        self.assertEqual(json.loads(row["review_message_ids"]), [99111, 99112])
        self.assertEqual(
            db.execute(
                "SELECT COUNT(*) n FROM deletion_tasks WHERE chat_id=? AND message_id=?",
                (ADMIN_ID, 99011),
            ).fetchone()["n"],
            0,
        )
        db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        db.commit()


class ButtonEndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def test_pending_applicant_can_withdraw_and_start_fresh(self):
        user_id = 799991237
        set_user(user_id, "pending", [88101, 88102])
        save_session(user_id, "selfie", {"dob": "01/01/2000", "license_file": {"kind": "photo", "file_id": "private"}})

        class FakeBot:
            def __init__(self):
                self.deleted = []

            async def delete_message(self, **kwargs):
                self.deleted.append((kwargs["chat_id"], kwargs["message_id"]))
                return True

        fake_bot = FakeBot()
        query = SimpleNamespace(
            data="user:delete",
            from_user=SimpleNamespace(id=user_id),
            message=SimpleNamespace(message_id=77001, chat=SimpleNamespace(id=user_id)),
            answer=AsyncMock(),
        )
        with patch("bot.telegram_api", AsyncMock(return_value=True)):
            await callback_router(SimpleNamespace(callback_query=query), SimpleNamespace(bot=fake_bot))

        self.assertEqual(get_status(user_id), "new")
        self.assertEqual(get_session(user_id), (None, {}))
        self.assertEqual(fake_bot.deleted, [(10001, 88101), (10001, 88102)])
        row = db.execute("SELECT review_message_ids FROM users WHERE user_id=?", (user_id,)).fetchone()
        self.assertEqual(json.loads(row["review_message_ids"] or "[]"), [])
        self.assertEqual(query.answer.await_count, 1)
        db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        db.commit()

    async def test_withdrawal_succeeds_even_when_telegram_deletion_needs_retry(self):
        user_id = 799991238
        set_user(user_id, "pending", [88201])

        class FailingBot:
            async def delete_message(self, **kwargs):
                raise TelegramError("temporary Telegram deletion failure")

        query = SimpleNamespace(
            data="user:delete",
            from_user=SimpleNamespace(id=user_id),
            message=SimpleNamespace(message_id=77002, chat=SimpleNamespace(id=user_id)),
            answer=AsyncMock(),
        )
        with patch("bot.telegram_api", AsyncMock(return_value=True)):
            await callback_router(SimpleNamespace(callback_query=query), SimpleNamespace(bot=FailingBot()))

        self.assertEqual(get_status(user_id), "new")
        self.assertEqual(
            db.execute(
                "SELECT COUNT(*) n FROM deletion_tasks WHERE chat_id=? AND message_id=?",
                (10001, 88201),
            ).fetchone()["n"],
            1,
        )
        db.execute("DELETE FROM deletion_tasks WHERE chat_id=? AND message_id=?", (10001, 88201))
        db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        db.commit()

    def test_every_declared_inline_button_action_has_a_callback_branch(self):
        source = "\n".join(Path(__file__).with_name(name + ".py").read_text(encoding="utf-8")
            for name in ("bot", "applicant", "administration", "uploads", "operations", "invitations", "notifications", "moderation"))
        declared = set(__import__("re").findall(
            r"""callback_data\s*=\s*f?['"](?:user|admin):([a-z_]+)""", source
        ))
        re = __import__("re")
        handled = set(re.findall(r"""(?:if|elif) action == ['"]([a-z_]+)['"]""", source))
        for group in re.findall(r"""action in \(([^)]*)\)""", source):
            handled.update(re.findall(r"""['"]([a-z_]+)['"]""", group))
        self.assertTrue(declared, "No inline callback buttons were discovered")
        self.assertEqual(declared - handled, set(), f"Buttons without handlers: {sorted(declared - handled)}")

    def test_withdraw_button_is_only_shown_for_a_pending_application(self):
        set_user(799991239, "new", [])
        new_labels = [button.text for row in main_menu(799991239).inline_keyboard for button in row]
        self.assertNotIn("Withdraw request", new_labels)
        set_user(799991239, "pending", [88301])
        pending_labels = [button.text for row in main_menu(799991239).inline_keyboard for button in row]
        self.assertIn("Withdraw request", pending_labels)
        db.execute("DELETE FROM users WHERE user_id=?", (799991239,))
        db.commit()


    async def test_withdrawal_losing_race_does_not_delete_review_evidence(self):
        user_id = 799991240
        set_user(user_id, "pending", [88401, 88402])
        deletion = AsyncMock()
        with patch("bot.transition_user", return_value=False), patch("bot.delete_review_messages", deletion):
            result = await withdraw_application(SimpleNamespace(), user_id)
        self.assertEqual(result, "locked")
        deletion.assert_not_awaited()
        self.assertEqual(get_status(user_id), "pending")
        db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        db.commit()


class ApplicantUploadFlowTests(unittest.IsolatedAsyncioTestCase):
    def update(self, uid, message_id):
        user = SimpleNamespace(id=uid, username="applicant", full_name="Test Applicant")
        return SimpleNamespace(
            effective_user=user,
            effective_chat=SimpleNamespace(type="private", id=uid),
            message=SimpleNamespace(message_id=message_id),
        )

    async def test_license_then_selfie_submits_exactly_one_pending_application(self):
        uid = 799992300
        save_session(uid, "license", {"dob": "01/01/2000", "prompt_message_id": 7001})
        context = SimpleNamespace(bot=SimpleNamespace())
        with patch("bot.delete_message_tracked", AsyncMock()), patch("bot.edit_prompt", AsyncMock()):
            await process_upload(self.update(uid, 7002), context, {"kind": "photo", "file_id": "license-file"})
        stage, payload = get_session(uid)
        self.assertEqual(stage, "selfie")
        self.assertEqual(payload["license_file"], {"kind": "photo", "file_id": "license-file"})

        album = AsyncMock(return_value=[7101, 7102])
        with patch("bot.delete_message_tracked", AsyncMock()), patch("bot.send_review_album", album), patch("bot.edit_prompt", AsyncMock()):
            await process_upload(self.update(uid, 7003), context, {"kind": "photo", "file_id": "selfie-file"})
        self.assertEqual(get_status(uid), "pending")
        self.assertEqual(get_session(uid), (None, {}))
        album.assert_awaited_once()
        row = db.execute("SELECT review_message_ids FROM users WHERE user_id=?", (uid,)).fetchone()
        self.assertEqual(json.loads(row["review_message_ids"]), [7101, 7102])
        db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
        db.commit()

    async def test_concurrent_withdrawal_wins_over_late_submission_completion(self):
        uid = 799992302
        save_session(uid, "selfie", {
            "dob": "01/01/2000",
            "license_file": {"kind": "photo", "file_id": "license-file"},
        })
        context = SimpleNamespace(bot=SimpleNamespace())

        async def send_album_then_withdraw(*args, **kwargs):
            self.assertEqual(get_status(uid), "submitting")
            self.assertEqual(await withdraw_application(context, uid), "withdrawn")
            return [7301, 7302]

        album = AsyncMock(side_effect=send_album_then_withdraw)
        deletion = AsyncMock(return_value=True)
        with patch("bot.delete_message_tracked", deletion), patch("bot.send_review_album", album), patch("bot.edit_prompt", AsyncMock()):
            await process_upload(self.update(uid, 7303), context, {"kind": "photo", "file_id": "selfie-file"})
        self.assertEqual(get_status(uid), "new")
        self.assertEqual(get_session(uid), (None, {}))
        self.assertEqual(deletion.await_count, 3)
        db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
        db.commit()


    async def test_upload_reservation_cannot_overwrite_a_concurrent_pending_state(self):
        uid = 799992303
        set_user(uid, "new", [])
        save_session(uid, "selfie", {
            "dob": "01/01/2000",
            "license_file": {"kind": "photo", "file_id": "license-file"},
        })
        real_transition = transition_user
        first = True

        def race_into_pending(user_id, expected, target, review_ids=None):
            nonlocal first
            if first:
                first = False
                set_user(user_id, "pending", [7351, 7352])
            return real_transition(user_id, expected, target, review_ids)

        album = AsyncMock(return_value=[7353, 7354])
        with patch("bot.delete_message_tracked", AsyncMock()), \
             patch("bot.transition_user", side_effect=race_into_pending), \
             patch("bot.send_review_album", album), \
             patch("bot.send_ui_message", AsyncMock()):
            await process_upload(
                self.update(uid, 7355),
                SimpleNamespace(bot=SimpleNamespace()),
                {"kind": "photo", "file_id": "selfie-file"},
            )
        self.assertEqual(get_status(uid), "pending")
        album.assert_not_awaited()
        db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
        db.commit()

    async def test_post_submit_prompt_failure_does_not_rollback_pending_application(self):
        uid = 799992304
        set_user(uid, "new", [])
        save_session(uid, "selfie", {
            "dob": "01/01/2000",
            "license_file": {"kind": "photo", "file_id": "license-file"},
        })
        deletion = AsyncMock()
        with patch("bot.delete_message_tracked", deletion), \
             patch("bot.send_review_album", new=AsyncMock(return_value=[7361, 7362])), \
             patch("bot.edit_prompt", new=AsyncMock(side_effect=TelegramError("prompt edit failed"))), \
             patch("bot.upsert_ui_message", new=AsyncMock()) as fallback:
            await process_upload(
                self.update(uid, 7363),
                SimpleNamespace(bot=SimpleNamespace()),
                {"kind": "photo", "file_id": "selfie-file"},
            )
        self.assertEqual(get_status(uid), "pending")
        self.assertEqual(json.loads(get_user(uid)["review_message_ids"]), [7361, 7362])
        self.assertIsNotNone(get_review_evidence(uid))
        self.assertEqual(deletion.await_count, 1)  # only the applicant's upload
        fallback.assert_awaited_once()
        db.execute("DELETE FROM review_evidence WHERE user_id=?", (uid,))
        db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
        db.commit()

    async def test_cancel_waits_for_final_upload_and_cannot_claim_it_was_cancelled(self):
        uid = 799992305
        set_user(uid, "new", [])
        save_session(uid, "selfie", {
            "dob": "01/01/2000",
            "license_file": {"kind": "photo", "file_id": "license-file"},
        })
        upload_started = asyncio.Event()
        finish_upload = asyncio.Event()

        async def blocked_album(*args, **kwargs):
            upload_started.set()
            await finish_upload.wait()
            return [7371, 7372]

        query = SimpleNamespace(
            data="user:cancel",
            from_user=SimpleNamespace(id=uid),
            message=SimpleNamespace(message_id=7373, chat=SimpleNamespace(id=uid)),
            answer=AsyncMock(),
        )
        with patch("bot.delete_message_tracked", new=AsyncMock()), \
             patch("bot.send_review_album", new=AsyncMock(side_effect=blocked_album)), \
             patch("bot.edit_prompt", new=AsyncMock()), \
             patch("bot.edit_query", new=AsyncMock()) as edit:
            upload = asyncio.create_task(process_upload(
                self.update(uid, 7374),
                SimpleNamespace(bot=SimpleNamespace()),
                {"kind": "photo", "file_id": "selfie-file"},
            ))
            await upload_started.wait()
            cancel = asyncio.create_task(callback_router(
                SimpleNamespace(callback_query=query), SimpleNamespace(bot=SimpleNamespace())
            ))
            await asyncio.sleep(0)
            finish_upload.set()
            await asyncio.gather(upload, cancel)

        self.assertEqual(get_status(uid), "pending")
        self.assertEqual(json.loads(get_user(uid)["review_message_ids"]), [7371, 7372])
        self.assertIsNotNone(get_review_evidence(uid))
        self.assertIn("REQUEST ALREADY RECORDED", edit.await_args.args[1])
        db.execute("DELETE FROM review_evidence WHERE user_id=?", (uid,))
        db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
        db.commit()

    async def test_submission_recovery_rechecks_state_after_waiting_for_live_upload(self):
        from bot import submission_lock
        uid = 799992306
        album_ids = [7381, 7382]
        set_user(uid, "submitting", album_ids)
        db.execute(
            "UPDATE users SET updated_at='2000-01-01T00:00:00+00:00' WHERE user_id=?",
            (uid,),
        )
        db.commit()
        async with submission_lock(uid):
            recovery = asyncio.create_task(expire_pending_applications(SimpleNamespace(bot=SimpleNamespace())))
            await asyncio.sleep(0)
            self.assertTrue(transition_user(uid, "submitting", "pending", album_ids))
        await recovery
        self.assertEqual(get_status(uid), "pending")
        self.assertEqual(json.loads(get_user(uid)["review_message_ids"]), album_ids)
        db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.commit()

    async def test_duplicate_final_upload_cannot_create_second_review_album(self):
        uid = 799992301
        set_user(uid, "pending", [7201, 7202])
        save_session(uid, "selfie", {
            "dob": "01/01/2000",
            "license_file": {"kind": "photo", "file_id": "license-file"},
        })
        album = AsyncMock(return_value=[7203, 7204])
        with patch("bot.delete_message_tracked", AsyncMock()), patch("bot.send_review_album", album), patch("bot.send_ui_message", AsyncMock()):
            await process_upload(
                self.update(uid, 7205),
                SimpleNamespace(bot=SimpleNamespace()),
                {"kind": "photo", "file_id": "duplicate-selfie"},
            )
        album.assert_not_awaited()
        self.assertEqual(get_status(uid), "pending")
        db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
        db.commit()


class CallbackBehaviorMatrixTests(unittest.IsolatedAsyncioTestCase):
    """Exercise every user/admin callback family through the real callback router."""

    def query(self, data, uid, chat_id=None):
        return SimpleNamespace(
            data=data,
            from_user=SimpleNamespace(id=uid),
            message=SimpleNamespace(
                message_id=99001,
                chat=SimpleNamespace(id=chat_id if chat_id is not None else uid),
            ),
            answer=AsyncMock(),
        )

    async def test_user_callback_paths_execute_with_valid_state(self):
        user_id = 799992001
        cases = [
            ("user:start", "new", None, {}),
            ("user:resume", "new", "consent", {}),
            ("user:consent", "new", "consent", {}),
            ("user:dobyears:2", "new", "dob_year", {"year_page": 2}),
            ("user:dobyear:1990:2", "new", "dob_year", {"year_page": 2}),
            ("user:dobmonth:1", "new", "dob_month", {"dob_year": 1990, "year_page": 2}),
            ("user:dobbackmonth", "new", "dob_day", {"dob_year": 1990, "dob_month": 1, "year_page": 2}),
            ("user:dobday:1", "new", "dob_day", {"dob_year": 1990, "dob_month": 1, "year_page": 2}),
            ("user:cancel", "new", "consent", {}),
            ("user:status", "new", None, {}),
        ]
        for index, (data, status, stage, payload) in enumerate(cases):
            uid = user_id + index
            set_user(uid, status)
            if stage:
                save_session(uid, stage, payload)
            query = self.query(data, uid)
            with self.subTest(callback=data), patch("bot.edit_query", AsyncMock()):
                await callback_router(SimpleNamespace(callback_query=query), SimpleNamespace(bot=SimpleNamespace()))
            self.assertEqual(query.answer.await_count, 1)
            db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
            db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.commit()

    async def test_admin_callback_paths_execute_with_valid_state(self):
        admin_id = 10001
        target = 799992100
        actions = [
            "admin:home", "admin:pending:0", f"admin:applicant:{target}",
            f"admin:approve:{target}", f"admin:reject:{target}", "admin:allow",
            "admin:revoke", "admin:approved:0", f"admin:resend:{target}",
            "admin:cleanup", "admin:audit", "admin:stats",
        ]
        from contextlib import ExitStack
        for data in actions:
            needs_pending = any(token in data for token in (":applicant:", ":approve:", ":reject:"))
            set_user(target, "pending" if needs_pending else "approved")
            query = self.query(data, admin_id, admin_id)
            context = SimpleNamespace(bot=SimpleNamespace())
            with self.subTest(callback=data), ExitStack() as stack:
                stack.enter_context(patch("bot.edit_query", AsyncMock()))
                stack.enter_context(patch("bot.edit_ui_message", AsyncMock()))
                stack.enter_context(patch("bot.delete_review_messages", AsyncMock()))
                stack.enter_context(patch("bot.send_invitation", AsyncMock(return_value="sent")))
                stack.enter_context(patch("bot.send_ui_message", AsyncMock()))
                stack.enter_context(patch("bot.retry_deletions", AsyncMock()))
                await callback_router(SimpleNamespace(callback_query=query), context)
            self.assertEqual(query.answer.await_count, 1)
            db.execute("DELETE FROM sessions WHERE user_id=?", (admin_id,))
            db.execute("DELETE FROM invite_links WHERE user_id=?", (target,))
            db.execute("DELETE FROM users WHERE user_id=?", (target,))
        db.commit()

    async def test_non_admin_cannot_execute_admin_callbacks(self):
        uid = 799992200
        set_user(uid, "pending")
        query = self.query("admin:approve:799992200", uid)
        with patch("bot.edit_query", AsyncMock()) as edit:
            await callback_router(SimpleNamespace(callback_query=query), SimpleNamespace(bot=SimpleNamespace()))
        query.answer.assert_awaited_once_with("Not authorized.", show_alert=True)
        edit.assert_not_awaited()
        self.assertEqual(get_status(uid), "pending")
        db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.commit()

    def test_ensure_user_never_overwrites_existing_ban_or_decision(self):
        from bot import ensure_user
        uid = 799992399
        set_user(uid, "banned", [])
        ensure_user(uid)
        self.assertEqual(get_status(uid), "banned")
        db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.commit()

    def test_compare_and_set_rejects_duplicate_or_stale_transitions(self):
        uid = 799992201
        set_user(uid, "pending", [99101])
        self.assertTrue(transition_user(uid, "pending", "approved"))
        self.assertFalse(transition_user(uid, "pending", "rejected"))
        self.assertEqual(get_status(uid), "approved")
        db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.commit()

class DeletionRetryPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_old_applicant_upload_failure_notifies_applicant_to_delete_manually(self):
        chat_id, message_id = 10002, 99201
        enqueue_deletion(chat_id, message_id, "applicant_identity_upload")
        fake_bot = SimpleNamespace(
            delete_message=AsyncMock(side_effect=BadRequest(
                "Bad Request: message can't be deleted after 48 hours"
            ))
        )
        with patch("bot.send_ui_message", AsyncMock()) as notify:
            await retry_deletions(SimpleNamespace(bot=fake_bot))
        notify.assert_awaited_once()
        self.assertEqual(notify.await_args.args[0], chat_id)
        self.assertIn("delete that upload manually", notify.await_args.args[1])
        task = db.execute(
            "SELECT attempts FROM deletion_tasks WHERE chat_id=? AND message_id=?",
            (chat_id, message_id),
        ).fetchone()
        self.assertEqual(task["attempts"], MAX_DELETION_ATTEMPTS)
        db.execute(
            "DELETE FROM deletion_tasks WHERE chat_id=? AND message_id=?",
            (chat_id, message_id),
        )
        db.commit()

    async def test_telegram_48_hour_refusal_is_marked_permanent(self):
        chat_id, message_id = 10001, 99200
        enqueue_deletion(chat_id, message_id, "review:700010")
        row = db.execute(
            "SELECT id,attempts FROM deletion_tasks WHERE chat_id=? AND message_id=?",
            (chat_id, message_id),
        ).fetchone()
        record_deletion_failure(
            row,
            TelegramError("Bad Request: message can't be deleted after 48 hours"),
        )
        updated = db.execute(
            "SELECT attempts,last_error FROM deletion_tasks WHERE id=?", (row["id"],)
        ).fetchone()
        self.assertEqual(updated["attempts"], MAX_DELETION_ATTEMPTS)
        self.assertIn("48 hours", updated["last_error"])
        db.execute("DELETE FROM deletion_tasks WHERE id=?", (row["id"],))
        db.commit()

    async def test_retry_uses_backoff_and_stops_after_bounded_attempts(self):
        chat_id, message_id = 10001, 99201
        enqueue_deletion(chat_id, message_id, "retry-policy-test")
        row = db.execute(
            "SELECT id FROM deletion_tasks WHERE chat_id=? AND message_id=?",
            (chat_id, message_id),
        ).fetchone()

        class FailingBot:
            def __init__(self):
                self.calls = 0

            async def delete_message(self, **kwargs):
                self.calls += 1
                raise TelegramError("simulated temporary failure")

        fake = FailingBot()
        await retry_deletions(SimpleNamespace(bot=fake))
        task = db.execute(
            "SELECT attempts,next_attempt_at FROM deletion_tasks WHERE id=?",
            (row["id"],),
        ).fetchone()
        self.assertEqual(task["attempts"], 1)
        self.assertGreater(task["next_attempt_at"], now())

        db.execute(
            "UPDATE deletion_tasks SET attempts=?,next_attempt_at='' WHERE id=?",
            (MAX_DELETION_ATTEMPTS, row["id"]),
        )
        db.commit()
        await retry_deletions(SimpleNamespace(bot=fake))
        self.assertEqual(fake.calls, 1)
        db.execute("DELETE FROM deletion_tasks WHERE id=?", (row["id"],))
        db.commit()

    async def test_manual_review_deletion_ack_clears_reapplication_blocker(self):
        applicant, message_id = 700009, 99203
        set_user(applicant, "revoked", [message_id])
        enqueue_deletion(ADMIN_ID, message_id, f"review:{applicant}")
        task = db.execute(
            "SELECT id FROM deletion_tasks WHERE chat_id=? AND message_id=?",
            (ADMIN_ID, message_id),
        ).fetchone()
        db.execute(
            "UPDATE deletion_tasks SET attempts=? WHERE id=?",
            (MAX_DELETION_ATTEMPTS, task["id"]),
        )
        db.commit()
        set_setting(f"ui_message:{ADMIN_ID}:home", "99204")
        query = SimpleNamespace(
            data=f"admin:cleanup_ack:{task['id']}",
            from_user=SimpleNamespace(id=ADMIN_ID),
            message=SimpleNamespace(
                message_id=99204,
                chat=SimpleNamespace(id=ADMIN_ID),
            ),
            answer=AsyncMock(),
        )
        with patch("bot.edit_query", AsyncMock()):
            await callback_router(
                SimpleNamespace(callback_query=query),
                SimpleNamespace(bot=SimpleNamespace()),
            )
        row = db.execute(
            "SELECT review_message_ids FROM users WHERE user_id=?", (applicant,)
        ).fetchone()
        self.assertEqual(json.loads(row["review_message_ids"]), [])
        self.assertIsNone(db.execute(
            "SELECT id FROM deletion_tasks WHERE id=?", (task["id"],)
        ).fetchone())
        db.execute("DELETE FROM users WHERE user_id=?", (applicant,))
        db.commit()

    async def test_admin_cleanup_explicitly_requeues_exhausted_tasks(self):
        chat_id, message_id = 10001, 99202
        enqueue_deletion(chat_id, message_id, "manual-retry-test")
        db.execute(
            "UPDATE deletion_tasks SET attempts=?,next_attempt_at='2999-01-01T00:00:00+00:00' "
            "WHERE chat_id=? AND message_id=?",
            (MAX_DELETION_ATTEMPTS, chat_id, message_id),
        )
        db.commit()
        set_setting(f"ui_message:{ADMIN_ID}:home", "99203")
        query = SimpleNamespace(
            data="admin:cleanup",
            from_user=SimpleNamespace(id=10001),
            message=SimpleNamespace(
                message_id=99203,
                chat=SimpleNamespace(id=10001),
            ),
            answer=AsyncMock(),
        )
        with patch("bot.retry_deletions", AsyncMock()) as retry, patch("bot.edit_query", AsyncMock()):
            await callback_router(
                SimpleNamespace(callback_query=query),
                SimpleNamespace(bot=SimpleNamespace()),
            )
        row = db.execute(
            "SELECT attempts,next_attempt_at FROM deletion_tasks WHERE chat_id=? AND message_id=?",
            (chat_id, message_id),
        ).fetchone()
        self.assertEqual(row["attempts"], 0)
        self.assertGreater(row["next_attempt_at"], "2000-01-01T00:00:00+00:00")
        retry.assert_awaited_once()
        db.execute("DELETE FROM deletion_tasks WHERE chat_id=? AND message_id=?", (chat_id, message_id))
        db.commit()


class SecretRedactionTests(unittest.IsolatedAsyncioTestCase):
    def request_error(self, method, url):
        request = httpx.Request(method, url)
        response = httpx.Response(500, request=request)
        return httpx.HTTPStatusError("simulated failure", request=request, response=response)

    async def test_file_download_error_does_not_expose_bot_token(self):
        class FailingClient:
            async def get(self, url):
                raise self_error

        self_error = self.request_error(
            "GET", "https://api.telegram.org/file/bot123456:TEST_TOKEN/file.jpg"
        )
        with patch("bot.API_CLIENT", FailingClient()), patch(
            "bot.telegram_api", AsyncMock(return_value={"file_path": "file.jpg"})
        ):
            with self.assertRaises(TelegramError) as caught:
                await send_review_album(
                    10001,
                    ({"kind": "photo", "file_id": "photo-id"}, {"kind": "document", "file_id": "doc-id"}),
                    "REVIEW", [], None,
                )
        self.assertNotIn("123456:TEST_TOKEN", str(caught.exception))

    async def test_media_upload_error_does_not_expose_bot_token(self):
        class Download:
            content = b"image-bytes"

            def raise_for_status(self):
                return None

        class FailingClient:
            async def get(self, url):
                return Download()

            async def post(self, url, **kwargs):
                raise self_error

        self_error = self.request_error(
            "POST", "https://api.telegram.org/bot123456:TEST_TOKEN/sendMediaGroup"
        )
        with patch("bot.API_CLIENT", FailingClient()), patch(
            "bot.telegram_api", AsyncMock(return_value={"file_path": "file.jpg"})
        ):
            with self.assertRaises(TelegramError) as caught:
                await send_review_album(
                    10001,
                    ({"kind": "photo", "file_id": "photo-id"}, {"kind": "document", "file_id": "doc-id"}),
                    "REVIEW", [], None,
                )
        self.assertNotIn("123456:TEST_TOKEN", str(caught.exception))


class CallbackFailurePathTests(unittest.IsolatedAsyncioTestCase):
    def query(self, data, uid):
        return SimpleNamespace(
            data=data,
            from_user=SimpleNamespace(id=uid),
            message=SimpleNamespace(
                message_id=99009,
                chat=SimpleNamespace(id=uid),
            ),
            answer=AsyncMock(),
        )

    async def test_unknown_and_malformed_callbacks_are_visible_and_non_mutating(self):
        user_id = 799993006
        set_user(user_id, "new")
        context = SimpleNamespace(bot=SimpleNamespace())
        for data in ("user:unknown-action", "user:dobyear:not-a-number:2"):
            query = self.query(data, user_id)
            with self.subTest(callback=data), patch("bot.edit_query", AsyncMock()) as edit:
                await callback_router(SimpleNamespace(callback_query=query), context)
            query.answer.assert_awaited_once()
            edit.assert_awaited_once()
            self.assertEqual(get_status(user_id), "new")
            self.assertEqual(get_session(user_id), (None, {}))
        db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        db.commit()

    async def test_stale_day_callback_cannot_change_a_decided_account(self):
        user_id = 799993007
        set_user(user_id, "approved")
        query = self.query("user:dobday:1", user_id)
        with patch("bot.edit_query", AsyncMock()) as edit:
            await callback_router(
                SimpleNamespace(callback_query=query),
                SimpleNamespace(bot=SimpleNamespace()),
            )
        query.answer.assert_awaited_once()
        self.assertEqual(get_status(user_id), "approved")
        self.assertEqual(get_session(user_id), (None, {}))
        edit.assert_awaited_once()
        db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        db.commit()

    async def test_withdrawal_callback_cannot_reverse_an_administrator_decision(self):
        user_id = 799993008
        set_user(user_id, "approved", [99108])
        query = self.query("user:delete", user_id)
        with patch("bot.edit_query", AsyncMock()) as edit, patch("bot.delete_review_messages", AsyncMock()) as deletion:
            await callback_router(
                SimpleNamespace(callback_query=query),
                SimpleNamespace(bot=SimpleNamespace()),
            )
        query.answer.assert_awaited_once()
        self.assertEqual(get_status(user_id), "approved")
        deletion.assert_not_awaited()
        edit.assert_awaited_once()
        db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        db.commit()


class InvitationIdempotencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_duplicate_delivery_is_suppressed_and_explicit_resend_works(self):
        user_id = 799993005
        set_user(user_id, "approved", [])

        class FakeBot:
            def __init__(self):
                self.created = 0

            async def create_chat_invite_link(self, **kwargs):
                self.created += 1
                return SimpleNamespace(invite_link="https://t.me/+idempotency-test")

        fake = FakeBot()
        context = SimpleNamespace(bot=fake)
        api = AsyncMock(return_value={"message_id": 3001})
        with patch("bot.telegram_api", api):
            first, second = await asyncio.gather(
                send_invitation(context, user_id),
                send_invitation(context, user_id),
            )
            self.assertEqual((first, second), ("sent", "already_sent"))
            self.assertEqual(fake.created, 1)
            self.assertEqual(api.await_count, 1)  # one approval DM with the invitation button

            resent = await send_invitation(context, user_id, force=True)
            self.assertEqual(resent, "sent")
            self.assertEqual(fake.created, 1)
            self.assertEqual(api.await_count, 4)  # first send, then disable/delete prior DM and send one replacement

        row = db.execute(
            "SELECT delivery_status,notification_status FROM invite_links WHERE user_id=?", (user_id,)
        ).fetchone()
        self.assertEqual((row["delivery_status"], row["notification_status"]), ("sent", "sent"))
        db.execute("DELETE FROM invite_links WHERE user_id=?", (user_id,))
        db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        db.commit()


class InvitationRevocationRaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_link_created_during_revocation_is_revoked_not_delivered(self):
        user_id = 799993004
        set_user(user_id, "approved", [])

        class FakeBot:
            def __init__(self):
                self.revoked = []

            async def revoke_chat_invite_link(self, chat_id, invite_link):
                self.revoked.append((chat_id, invite_link))

        fake = FakeBot()
        context = SimpleNamespace(bot=fake)

        async def create_link_then_revoke(_context, target):
            self.assertEqual(target, user_id)
            db.execute(
                "INSERT INTO invite_links(user_id,invite_link,expires_at,updated_at,delivery_status) "
                "VALUES(?,?,?,?,?)",
                (target, "https://t.me/+race-test", "2099-01-01T00:00:00+00:00", now(), "pending"),
            )
            db.commit()
            set_user(target, "revoked", [])
            return "https://t.me/+race-test"

        with patch("bot.invitation_for", side_effect=create_link_then_revoke) as invitation, patch("bot.send_ui_message", AsyncMock()) as delivery:
            result = await send_invitation(context, user_id)
        self.assertEqual(result, "revoked")
        delivery.assert_not_awaited()
        self.assertEqual(fake.revoked, [(CHANNEL_ID, "https://t.me/+race-test")])
        self.assertIsNone(db.execute("SELECT user_id FROM invite_links WHERE user_id=?", (user_id,)).fetchone())
        db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        db.commit()


class RevocationSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_revocation_claims_denial_before_external_cleanup(self):
        user_id = 799993001
        set_user(user_id, "approved", [99101])
        db.execute(
            "INSERT INTO invite_links(user_id,invite_link,expires_at,updated_at,delivery_status) "
            "VALUES(?,?,?,?,?)",
            (user_id, "https://t.me/+revocation-test", "2099-01-01T00:00:00+00:00", now(), "sent"),
        )
        db.commit()

        class FakeBot:
            def __init__(self):
                self.revoked = []
                self.banned = []
                self.unbanned = []

            async def revoke_chat_invite_link(self, chat_id, invite_link):
                self.revoked.append((chat_id, invite_link))

            async def ban_chat_member(self, chat_id, user_id):
                self.banned.append((chat_id, user_id))

            async def unban_chat_member(self, chat_id, user_id, only_if_banned=True):
                self.unbanned.append((chat_id, user_id, only_if_banned))

        fake = FakeBot()
        context = SimpleNamespace(bot=fake)

        async def verify_revoked_before_cleanup(_context, target):
            self.assertEqual(target, user_id)
            self.assertEqual(get_status(target), "revoked")

        with patch("bot.delete_review_messages", side_effect=verify_revoked_before_cleanup):
            result = await revoke_account(context, user_id)

        self.assertEqual(result, {"status": "revoked", "removed": True, "invite_revoked": True})
        self.assertEqual(fake.revoked, [(CHANNEL_ID, "https://t.me/+revocation-test")])
        self.assertEqual(fake.banned, [(CHANNEL_ID, user_id)])
        self.assertEqual(fake.unbanned, [(CHANNEL_ID, user_id, True)])
        self.assertIsNone(db.execute("SELECT user_id FROM invite_links WHERE user_id=?", (user_id,)).fetchone())
        db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        db.commit()

    async def test_revocation_claims_denial_and_queues_removal_atomically(self):
        user_id = 799993002
        set_user(user_id, "approved", [99102])

        class FailingBot:
            async def ban_chat_member(self, chat_id, target):
                raise TelegramError("temporary failure")

        with patch("bot.delete_review_messages", AsyncMock()) as deletion:
            result = await revoke_account(SimpleNamespace(bot=FailingBot()), user_id)
        self.assertEqual(result["status"], "revoked")
        self.assertFalse(result["removed"])
        deletion.assert_awaited_once()
        self.assertEqual(get_status(user_id), "revoked")
        task = db.execute(
            "SELECT user_id FROM community_removal_tasks WHERE user_id=?", (user_id,)
        ).fetchone()
        self.assertIsNotNone(task)
        db.execute("DELETE FROM community_removal_tasks WHERE user_id=?", (user_id,))
        db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        db.commit()

    async def test_failed_invite_revocation_keeps_record_but_denies_admission(self):
        user_id = 799993003
        set_user(user_id, "approved", [])
        db.execute(
            "INSERT INTO invite_links(user_id,invite_link,expires_at,updated_at,delivery_status) "
            "VALUES(?,?,?,?,?)",
            (user_id, "https://t.me/+revocation-failure", "2099-01-01T00:00:00+00:00", now(), "sent"),
        )
        db.commit()

        class FakeBot:
            async def revoke_chat_invite_link(self, chat_id, invite_link):
                raise TelegramError("simulated Telegram failure")

            async def ban_chat_member(self, chat_id, user_id):
                return True

            async def unban_chat_member(self, chat_id, user_id, only_if_banned=True):
                return True

        with patch("bot.delete_review_messages", AsyncMock()):
            result = await revoke_account(SimpleNamespace(bot=FakeBot()), user_id)
        self.assertFalse(result["invite_revoked"])
        self.assertTrue(result["removed"])
        self.assertEqual(get_status(user_id), "revoked")
        self.assertIsNotNone(db.execute("SELECT user_id FROM invite_links WHERE user_id=?", (user_id,)).fetchone())
        self.assertIsNotNone(db.execute(
            "SELECT user_id FROM community_removal_tasks WHERE user_id=?", (user_id,)
        ).fetchone())
        db.execute(
            "UPDATE community_removal_tasks SET next_attempt_at=? WHERE user_id=?",
            (now(), user_id),
        )
        db.commit()

        class RecoveringBot:
            async def revoke_chat_invite_link(self, chat_id, invite_link):
                return True

            async def ban_chat_member(self, chat_id, target):
                return True

            async def unban_chat_member(self, chat_id, target, only_if_banned=True):
                return True

        await retry_community_removals(SimpleNamespace(bot=RecoveringBot()))
        self.assertIsNone(db.execute(
            "SELECT user_id FROM invite_links WHERE user_id=?", (user_id,)
        ).fetchone())
        self.assertIsNone(db.execute(
            "SELECT user_id FROM community_removal_tasks WHERE user_id=?", (user_id,)
        ).fetchone())
        db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        db.commit()


class AdminRevocationConfirmationTests(unittest.IsolatedAsyncioTestCase):
    def make_update(self, callback_data):
        set_setting(f"ui_message:{ADMIN_ID}:home", "991")
        query = SimpleNamespace(
            data=callback_data,
            from_user=SimpleNamespace(id=ADMIN_ID),
            message=SimpleNamespace(chat=SimpleNamespace(id=ADMIN_ID), message_id=991),
            answer=AsyncMock(),
        )
        return SimpleNamespace(callback_query=query), query

    async def test_revoke_confirmation_executes_only_matching_pending_target(self):
        target = 799995001
        save_session(ADMIN_ID, "admin_revoke_confirm", {"target_id": target, "target_status": get_status(target)})
        update, query = self.make_update(f"admin:revoke_confirm:{target}")
        result = {"status": "revoked", "removed": True, "invite_revoked": True}
        with patch("bot.revoke_account", new=AsyncMock(return_value=result)) as revoke, \
             patch("bot.telegram_api", new=AsyncMock(return_value=True)):
            await callback_router(update, SimpleNamespace())
        revoke.assert_awaited_once()
        self.assertEqual(revoke.await_args.args[1], target)
        self.assertEqual(revoke.await_args.kwargs["actor_id"], ADMIN_ID)
        self.assertIsNone(get_session(ADMIN_ID)[0])
        query.answer.assert_awaited_once()

    async def test_revoke_confirmation_runs_full_removal_and_reapplication_ready_flow(self):
        target = 799995005
        record_profile(SimpleNamespace(id=target, first_name="Revoked", last_name="Member", username="revokedmember"))
        set_user(target, "approved", [])
        save_session(ADMIN_ID, "admin_revoke_confirm", {"target_id": target, "target_status": "approved"})
        update, query = self.make_update(f"admin:revoke_confirm:{target}")

        class FakeBot:
            def __init__(self):
                self.banned = []
                self.unbanned = []
            async def ban_chat_member(self, chat_id, uid):
                self.banned.append((chat_id, uid))
            async def unban_chat_member(self, chat_id, uid, only_if_banned=True):
                self.unbanned.append((chat_id, uid, only_if_banned))

        fake = FakeBot()
        with patch("bot.delete_review_messages", new=AsyncMock()), \
             patch("bot.send_ui_message", new=AsyncMock(return_value={"message_id": 1601})) as notify, \
             patch("bot.telegram_api", new=AsyncMock(return_value=True)):
            await callback_router(update, SimpleNamespace(bot=fake))

        self.assertEqual(fake.banned, [(CHANNEL_ID, target)])
        self.assertEqual(fake.unbanned, [(CHANNEL_ID, target, True)])
        self.assertEqual(get_status(target), "revoked")
        self.assertIsNone(db.execute(
            "SELECT user_id FROM community_removal_tasks WHERE user_id=?", (target,)
        ).fetchone())
        self.assertIsNotNone(get_setting(f"reapplication_ready_notified:{target}"))
        notify.assert_awaited_once()
        self.assertIn("YOU CAN REAPPLY", notify.await_args.args[1])
        self.assertIsNone(get_session(ADMIN_ID)[0])
        db.execute("DELETE FROM users WHERE user_id=?", (target,))
        db.execute("DELETE FROM user_profiles WHERE user_id=?", (target,))
        db.execute("DELETE FROM settings WHERE key=?", (f"reapplication_ready_notified:{target}",))
        db.commit()

    async def test_revoke_confirmation_rejects_mismatched_target(self):
        save_session(ADMIN_ID, "admin_revoke_confirm", {"target_id": 799995002})
        update, _ = self.make_update("admin:revoke_confirm:799995003")
        with patch("bot.revoke_account", new=AsyncMock()) as revoke, \
             patch("bot.telegram_api", new=AsyncMock(return_value=True)):
            await callback_router(update, SimpleNamespace())
        revoke.assert_not_awaited()
        self.assertIsNone(get_session(ADMIN_ID)[0])

    async def test_cancel_revocation_does_not_change_account(self):
        target = 799995004
        set_user(target, "approved")
        save_session(ADMIN_ID, "admin_revoke_confirm", {"target_id": target})
        update, _ = self.make_update("admin:revoke_cancel")
        with patch("bot.revoke_account", new=AsyncMock()) as revoke, \
             patch("bot.telegram_api", new=AsyncMock(return_value=True)):
            await callback_router(update, SimpleNamespace())
        revoke.assert_not_awaited()
        self.assertEqual(get_status(target), "approved")
        self.assertIsNone(get_session(ADMIN_ID)[0])
        db.execute("DELETE FROM users WHERE user_id=?", (target,))
        db.commit()


class SingleWorkerGuardTests(unittest.TestCase):
    def test_postgres_lock_allows_first_worker(self):
        with patch.object(db, "backend", "postgres"), patch("bot.db.execute") as execute:
            execute.return_value.fetchone.return_value = {"acquired": True}
            acquire_worker_lock()
            execute.assert_called_once_with(
                "SELECT pg_try_advisory_lock(?) AS acquired", (731942680114,)
            )

    def test_postgres_lock_rejects_second_worker(self):
        with patch.object(db, "backend", "postgres"), patch("bot.db.execute") as execute:
            execute.return_value.fetchone.return_value = {"acquired": False}
            with self.assertRaisesRegex(RuntimeError, "Another production worker"):
                acquire_worker_lock()


class DurableCommunityRemovalTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_revocation_is_durable_and_retried(self):
        user_id = 799994001
        set_user(user_id, "approved", [])

        class FailingBot:
            async def ban_chat_member(self, chat_id, target):
                raise TelegramError("temporary Telegram failure")

        with patch("bot.delete_review_messages", AsyncMock()):
            result = await revoke_account(SimpleNamespace(bot=FailingBot()), user_id)

        self.assertFalse(result["removed"])
        self.assertEqual(get_status(user_id), "revoked")
        task = db.execute(
            "SELECT attempts,last_error FROM community_removal_tasks WHERE user_id=?",
            (user_id,),
        ).fetchone()
        self.assertIsNotNone(task)
        self.assertEqual(task["attempts"], 1)
        self.assertEqual(task["last_error"], "TelegramError")
        db.execute(
            "UPDATE community_removal_tasks SET next_attempt_at=? WHERE user_id=?",
            (now(), user_id),
        )
        db.commit()

        class RecoveringBot:
            def __init__(self):
                self.banned = []
                self.unbanned = []

            async def ban_chat_member(self, chat_id, target):
                self.banned.append((chat_id, target))

            async def unban_chat_member(self, chat_id, target, only_if_banned=True):
                self.unbanned.append((chat_id, target, only_if_banned))

        bot = RecoveringBot()
        with patch("bot.reapplication_cleanup_pending", side_effect=lambda uid: uid != user_id), \
             patch("bot.send_ui_message", new=AsyncMock(return_value={"message_id": 1602})) as notify:
            await retry_community_removals(SimpleNamespace(bot=bot))
        self.assertEqual(bot.banned, [(CHANNEL_ID, user_id)])
        reapplication_notices = [
            call.args[1] for call in notify.await_args_list
            if "YOU CAN REAPPLY" in call.args[1]
        ]
        self.assertEqual(len(reapplication_notices), 1)
        self.assertIsNotNone(get_setting(f"reapplication_ready_notified:{user_id}"))
        self.assertEqual(bot.unbanned, [(CHANNEL_ID, user_id, True)])
        self.assertIsNone(db.execute(
            "SELECT user_id FROM community_removal_tasks WHERE user_id=?", (user_id,)
        ).fetchone())
        db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        db.execute("DELETE FROM settings WHERE key=?", (f"reapplication_ready_notified:{user_id}",))
        db.commit()



class PermanentBanAndAdminControlsTests(unittest.IsolatedAsyncioTestCase):
    def make_update(self, callback_data):
        set_setting(f"ui_message:{ADMIN_ID}:home", "992")
        query = SimpleNamespace(data=callback_data, from_user=SimpleNamespace(id=ADMIN_ID),
            message=SimpleNamespace(chat=SimpleNamespace(id=ADMIN_ID), message_id=992), answer=AsyncMock())
        return SimpleNamespace(callback_query=query), query

    async def test_ban_confirmation_executes_only_matching_target(self):
        target = 799996001
        record_profile(SimpleNamespace(id=target, first_name="Known", last_name="User", username="knownuser"))
        save_session(ADMIN_ID, "admin_ban_confirm", {"target_id": target, "target_status": get_status(target)})
        update, query = self.make_update(f"admin:ban_confirm:{target}")
        with patch("bot.ban_account", new=AsyncMock(return_value={"banned": True})) as ban, patch("bot.telegram_api", new=AsyncMock(return_value=True)):
            await callback_router(update, SimpleNamespace())
        self.assertEqual(ban.await_args.args[1], target)
        self.assertEqual(ban.await_args.kwargs["actor_id"], ADMIN_ID)
        self.assertIsNone(get_session(ADMIN_ID)[0])
        query.answer.assert_awaited_once()

    async def test_ban_account_rejects_unknown_id_without_changing_state_or_calling_telegram(self):
        target = 799996013
        class FakeBot:
            async def ban_chat_member(self, chat_id, uid):
                raise AssertionError("Telegram must not be called for an unknown account")
        with self.assertRaisesRegex(ValueError, "never interacted"):
            await ban_account(SimpleNamespace(bot=FakeBot()), target)
        self.assertEqual(get_status(target), "new")
        self.assertIsNone(get_user(target))
        self.assertIsNone(db.execute(
            "SELECT user_id FROM community_removal_tasks WHERE user_id=?", (target,)
        ).fetchone())

    async def test_ban_confirmation_rejects_account_without_interaction_profile(self):
        target = 799996016
        save_session(ADMIN_ID, "admin_ban_confirm", {"target_id": target, "target_status": "new"})
        update, _ = self.make_update(f"admin:ban_confirm:{target}")
        with patch("bot.edit_query", new=AsyncMock()) as edit, \
             patch("bot.ban_account", new=AsyncMock()) as ban, \
             patch("bot.telegram_api", new=AsyncMock(return_value=True)):
            await callback_router(update, SimpleNamespace())
        ban.assert_not_awaited()
        self.assertIsNone(get_session(ADMIN_ID)[0])
        self.assertEqual(get_status(target), "new")
        self.assertIn("ACCOUNT NOT KNOWN", edit.await_args.args[1])

    async def test_forged_member_selection_cannot_confirm_unknown_ban(self):
        target = 799996015
        update, _ = self.make_update(f"admin:select:ban:{target}:0")
        with patch("bot.edit_query", new=AsyncMock()) as edit, \
             patch("bot.ban_account", new=AsyncMock()) as ban, \
             patch("bot.telegram_api", new=AsyncMock(return_value=True)):
            await callback_router(update, SimpleNamespace())
        ban.assert_not_awaited()
        self.assertIsNone(get_session(ADMIN_ID)[0])
        self.assertEqual(get_status(target), "new")
        self.assertIn("ACCOUNT NOT KNOWN", edit.await_args.args[1])

    async def test_forged_ban_target_callback_cannot_create_confirmation_for_unknown_id(self):
        target = 799996014
        update, query = self.make_update(f"admin:ban_target:{target}")
        with patch("bot.edit_query", new=AsyncMock()) as edit, \
             patch("bot.ban_account", new=AsyncMock()) as ban, \
             patch("bot.telegram_api", new=AsyncMock(return_value=True)):
            await callback_router(update, SimpleNamespace())
        ban.assert_not_awaited()
        self.assertIsNone(get_session(ADMIN_ID)[0])
        self.assertEqual(get_status(target), "new")
        self.assertIn("ACCOUNT NOT KNOWN", edit.await_args.args[1])

    async def test_ban_confirmation_rejects_mismatched_target_and_replay(self):
        target = 799996002
        save_session(ADMIN_ID, "admin_ban_confirm", {"target_id": target})
        update, _ = self.make_update(f"admin:ban_confirm:{target + 1}")
        with patch("bot.ban_account", new=AsyncMock()) as ban, patch("bot.telegram_api", new=AsyncMock(return_value=True)):
            await callback_router(update, SimpleNamespace())
            replay, _ = self.make_update(f"admin:ban_confirm:{target}")
            await callback_router(replay, SimpleNamespace())
        ban.assert_not_awaited()
        self.assertIsNone(get_session(ADMIN_ID)[0])

    async def test_cancel_ban_leaves_account_unchanged(self):
        target = 799996004
        set_user(target, "approved")
        save_session(ADMIN_ID, "admin_ban_confirm", {"target_id": target})
        update, _ = self.make_update("admin:ban_cancel")
        with patch("bot.ban_account", new=AsyncMock()) as ban, patch("bot.telegram_api", new=AsyncMock(return_value=True)):
            await callback_router(update, SimpleNamespace())
        ban.assert_not_awaited()
        self.assertEqual(get_status(target), "approved")
        self.assertIsNone(get_session(ADMIN_ID)[0])
        db.execute("DELETE FROM users WHERE user_id=?", (target,)); db.commit()

    async def test_banned_account_cannot_restart_verification(self):
        from bot import begin_verification
        target = 799996005
        set_user(target, "banned")
        query = SimpleNamespace(message=SimpleNamespace(message_id=993))
        with patch("bot.edit_query", new=AsyncMock()) as edit:
            await begin_verification(query, target)
        self.assertEqual(get_status(target), "banned")
        self.assertIsNone(get_session(target)[0])
        self.assertIn("DECISION ALREADY RECORDED", edit.await_args.args[1])
        db.execute("DELETE FROM users WHERE user_id=?", (target,)); db.commit()

    async def test_start_handles_banned_status_without_reopening_application(self):
        from bot import start
        target = 799996008
        set_user(target, "banned")
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(type="private", id=target),
            effective_user=SimpleNamespace(id=target),
            effective_message=SimpleNamespace(chat=SimpleNamespace(id=target), message_id=9931),
        )
        with patch("bot.upsert_ui_message", new=AsyncMock()) as upsert:
            await start(update, SimpleNamespace(
                args=["verify"], bot=SimpleNamespace(delete_message=AsyncMock())
            ))
        self.assertEqual(get_status(target), "banned")
        self.assertIn("ACCOUNT BANNED", upsert.await_args.args[3])
        db.execute("DELETE FROM users WHERE user_id=?", (target,)); db.commit()

    async def test_dashboard_preserves_approved_invite_retry_and_adds_controls(self):
        from bot import admin_menu
        payloads = [b.callback_data for row in admin_menu().inline_keyboard for b in row]
        for expected in ("admin:approved:0", "admin:status", "admin:ban", "admin:unban"):
            self.assertIn(expected, payloads)

    async def test_retry_reloads_action_after_lock(self):
        target = 799996006
        set_user(target, "revoked")
        db.execute("INSERT INTO community_removal_tasks(user_id,attempts,created_at,next_attempt_at,action) VALUES(?,0,?,?,'remove')", (target, now(), now())); db.commit()
        class SwitchingLock:
            async def __aenter__(self):
                set_user(target, "banned")
                db.execute("UPDATE community_removal_tasks SET action='ban',attempts=0,next_attempt_at=? WHERE user_id=?", (now(), target)); db.commit()
            async def __aexit__(self, exc_type, exc, tb): return False
        class FakeBot:
            def __init__(self): self.banned=[]; self.unbanned=[]
            async def ban_chat_member(self, chat_id, uid): self.banned.append((chat_id,uid))
            async def unban_chat_member(self, chat_id, uid, only_if_banned=True): self.unbanned.append((chat_id,uid))
        fake=FakeBot()
        with patch("bot.account_action_lock", return_value=SwitchingLock()):
            await retry_community_removals(SimpleNamespace(bot=fake))
        self.assertEqual(fake.banned, [(CHANNEL_ID,target)])
        self.assertEqual(fake.unbanned, [])
        self.assertIsNone(db.execute("SELECT user_id FROM community_removal_tasks WHERE user_id=?", (target,)).fetchone())
        db.execute("DELETE FROM users WHERE user_id=?", (target,)); db.commit()

    async def test_retry_respects_backoff_updated_while_waiting_for_lock(self):
        target = 799996010
        set_user(target, "revoked")
        db.execute("INSERT INTO community_removal_tasks(user_id,attempts,created_at,next_attempt_at,action) VALUES(?,0,?,?,'remove')", (target, now(), now())); db.commit()
        class SwitchingLock:
            async def __aenter__(self):
                future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
                db.execute("UPDATE community_removal_tasks SET next_attempt_at=? WHERE user_id=?", (future, target)); db.commit()
            async def __aexit__(self, exc_type, exc, tb): return False
        class FakeBot:
            def __init__(self): self.banned=[]
            async def ban_chat_member(self, chat_id, uid): self.banned.append((chat_id,uid))
        fake=FakeBot()
        with patch("bot.account_action_lock", return_value=SwitchingLock()):
            await retry_community_removals(SimpleNamespace(bot=fake))
        self.assertEqual(fake.banned, [])
        self.assertIsNotNone(db.execute("SELECT user_id FROM community_removal_tasks WHERE user_id=?", (target,)).fetchone())
        db.execute("DELETE FROM community_removal_tasks WHERE user_id=?", (target,))
        db.execute("DELETE FROM users WHERE user_id=?", (target,)); db.commit()

    async def test_permanent_ban_and_unban_never_reauthorizes(self):
        target=799996007
        record_profile(SimpleNamespace(id=target, first_name="Known", last_name="User", username="knownuser"))
        class FakeBot:
            def __init__(self): self.banned=[]; self.unbanned=[]
            async def ban_chat_member(self, chat_id, uid): self.banned.append((chat_id,uid))
            async def unban_chat_member(self, chat_id, uid, only_if_banned=True): self.unbanned.append((chat_id,uid,only_if_banned))
        fake=FakeBot(); set_user(target,"approved")
        with patch("bot.delete_review_messages", AsyncMock()), \
             patch("bot.replace_user_dashboard", new=AsyncMock(return_value=1204)):
            result=await ban_account(SimpleNamespace(bot=fake),target)
            self.assertTrue(result["banned"]); self.assertEqual(get_status(target),"banned")
            self.assertTrue(await unban_account(SimpleNamespace(bot=fake),target))
        self.assertEqual(get_status(target),"new")
        self.assertEqual(fake.unbanned,[(CHANNEL_ID,target,True)])
        db.execute("DELETE FROM users WHERE user_id=?",(target,)); db.commit()


    async def test_unban_is_durable_and_retry_never_rebans(self):
        target = 799996011
        class FirstCallFailsBot:
            async def unban_chat_member(self, chat_id, uid, only_if_banned=True):
                raise TelegramError("temporary unban failure")
            async def ban_chat_member(self, chat_id, uid):
                raise AssertionError("unban retry must never re-ban")
        class RecoveringBot:
            def __init__(self): self.unbanned = []
            async def unban_chat_member(self, chat_id, uid, only_if_banned=True):
                self.unbanned.append((chat_id, uid, only_if_banned))
            async def ban_chat_member(self, chat_id, uid):
                raise AssertionError("unban retry must never re-ban")
        set_user(target, "banned")
        db.execute(
            "INSERT INTO community_removal_tasks(user_id,attempts,created_at,next_attempt_at,action) "
            "VALUES(?,0,?,?,'ban') ON CONFLICT(user_id) DO UPDATE SET action='ban',attempts=0,next_attempt_at=excluded.next_attempt_at",
            (target, now(), now()),
        )
        db.commit()
        with patch("bot.replace_user_dashboard", new=AsyncMock(return_value=1205)):
            self.assertEqual(await unban_account(SimpleNamespace(bot=FirstCallFailsBot()), target), "queued")
        self.assertEqual(get_status(target), "unbanning")
        task = db.execute("SELECT action,attempts FROM community_removal_tasks WHERE user_id=?", (target,)).fetchone()
        self.assertEqual(task["action"], "unban")
        db.execute("UPDATE community_removal_tasks SET next_attempt_at=? WHERE user_id=?", (now(), target))
        db.commit()
        fake = RecoveringBot()
        with patch("bot.replace_user_dashboard", new=AsyncMock(return_value=1206)):
            await retry_community_removals(SimpleNamespace(bot=fake))
        self.assertEqual(fake.unbanned, [(CHANNEL_ID, target, True)])
        self.assertIsNone(db.execute("SELECT user_id FROM community_removal_tasks WHERE user_id=?", (target,)).fetchone())
        self.assertEqual(get_status(target), "new")
        db.execute("DELETE FROM users WHERE user_id=?", (target,))
        db.commit()

    async def test_unban_retry_does_not_drop_task_when_invite_revocation_fails(self):
        target = 799996012
        class FakeBot:
            def __init__(self): self.unbanned = []
            async def unban_chat_member(self, chat_id, uid, only_if_banned=True):
                self.unbanned.append(uid)
            async def revoke_chat_invite_link(self, chat_id, invite_link):
                raise TelegramError("invite revoke failed")
        set_user(target, "revoked")
        db.execute("INSERT INTO invite_links(user_id,invite_link,expires_at,updated_at) VALUES(?,?,?,?)",
                   (target, "https://t.me/+stale", now(), now()))
        db.execute("INSERT INTO community_removal_tasks(user_id,attempts,created_at,next_attempt_at,action) VALUES(?,0,?,?,'unban')",
                   (target, now(), now()))
        db.commit()
        fake = FakeBot()
        await retry_community_removals(SimpleNamespace(bot=fake))
        self.assertEqual(fake.unbanned, [target])
        task = db.execute("SELECT action,last_error FROM community_removal_tasks WHERE user_id=?", (target,)).fetchone()
        self.assertEqual((task["action"], task["last_error"]), ("unban", "InviteRevocationPending"))
        self.assertEqual(get_status(target), "revoked")
        db.execute("DELETE FROM invite_links WHERE user_id=?", (target,))
        db.execute("DELETE FROM community_removal_tasks WHERE user_id=?", (target,))
        db.execute("DELETE FROM users WHERE user_id=?", (target,))
        db.commit()

    async def test_failed_ban_is_durable_and_retry_does_not_unban(self):
        target=799996009
        record_profile(SimpleNamespace(id=target, first_name="Known", last_name="User", username="knownuser"))
        class FailingBot:
            async def ban_chat_member(self, chat_id, uid): raise TelegramError("temporary")
        set_user(target,"approved")
        with patch("bot.delete_review_messages", AsyncMock()), \
             patch("bot.replace_user_dashboard", new=AsyncMock(return_value=1207)):
            result=await ban_account(SimpleNamespace(bot=FailingBot()),target)
        self.assertFalse(result["banned"]); self.assertEqual(get_status(target),"banned")
        task=db.execute("SELECT action,attempts FROM community_removal_tasks WHERE user_id=?",(target,)).fetchone()
        self.assertEqual(task["action"],"ban"); self.assertEqual(task["attempts"],1)
        db.execute("UPDATE community_removal_tasks SET next_attempt_at=? WHERE user_id=?",(now(),target)); db.commit()
        class RecoveringBot:
            def __init__(self): self.banned=[]; self.unbanned=[]
            async def ban_chat_member(self, chat_id, uid): self.banned.append((chat_id,uid))
            async def unban_chat_member(self, chat_id, uid, only_if_banned=True): self.unbanned.append((chat_id,uid))
        fake=RecoveringBot()
        await retry_community_removals(SimpleNamespace(bot=fake))
        self.assertEqual(fake.banned,[(CHANNEL_ID,target)]); self.assertEqual(fake.unbanned,[])
        db.execute("DELETE FROM users WHERE user_id=?",(target,)); db.commit()



class ReviewEvidenceRetentionTests(unittest.IsolatedAsyncioTestCase):
    async def test_decision_clears_evidence_even_if_legacy_keep_flag_is_set(self):
        uid = 700013
        set_user(uid, "pending", [99301])
        db.execute("UPDATE users SET keep_review=1 WHERE user_id=?", (uid,))
        db.commit()
        case = set_review_evidence(uid, "01/01/2000", (
            {"kind": "photo", "file_id": "retention-license"},
            {"kind": "photo", "file_id": "retention-selfie"},
        ))
        query = SimpleNamespace(
            data=f"admin:reject:{uid}:{case}",
            from_user=SimpleNamespace(id=ADMIN_ID),
            message=SimpleNamespace(
                message_id=99301,
                chat=SimpleNamespace(id=ADMIN_ID),
            ),
            answer=AsyncMock(),
        )
        with patch("bot.delete_review_messages", AsyncMock()) as delete_review, \
             patch("bot.send_ui_message", AsyncMock()):
            await callback_router(
                SimpleNamespace(callback_query=query),
                SimpleNamespace(bot=SimpleNamespace()),
            )
        self.assertIsNone(db.execute(
            "SELECT user_id FROM review_evidence WHERE user_id=?", (uid,)
        ).fetchone())
        delete_review.assert_awaited_once()
        db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.commit()


class DirectMembershipRemovalRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_member_seen_during_unban_is_removed_then_reset_to_new(self):
        uid = 700012
        set_user(uid, "unbanning")
        db.execute(
            "INSERT INTO community_removal_tasks(user_id,attempts,created_at,next_attempt_at,action) "
            "VALUES(?,0,?,?,'unban')",
            (uid, now(), now()),
        )
        db.commit()
        user = SimpleNamespace(
            id=uid, is_bot=False, first_name="Unban", last_name="Race",
            username="unban_race_test",
        )
        update = SimpleNamespace(chat_member=SimpleNamespace(
            chat=SimpleNamespace(id=CHANNEL_ID),
            new_chat_member=SimpleNamespace(user=user, status="member", is_member=True),
        ))
        fake_bot = SimpleNamespace(
            ban_chat_member=AsyncMock(return_value=True),
            unban_chat_member=AsyncMock(return_value=True),
            revoke_chat_invite_link=AsyncMock(return_value=True),
        )

        await handle_chat_member(update, SimpleNamespace(bot=fake_bot))

        self.assertEqual(get_status(uid), "new")
        self.assertIsNone(db.execute(
            "SELECT user_id FROM community_removal_tasks WHERE user_id=?", (uid,)
        ).fetchone())
        fake_bot.ban_chat_member.assert_awaited_once_with(CHANNEL_ID, uid)
        fake_bot.unban_chat_member.assert_awaited_once_with(
            CHANNEL_ID, uid, only_if_banned=True,
        )
        db.execute("DELETE FROM user_profiles WHERE user_id=?", (uid,))
        db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.commit()

    async def test_transient_direct_join_removal_is_persisted_and_retried(self):
        uid = 700011
        set_user(uid, "pending")
        user = SimpleNamespace(
            id=uid, is_bot=False, first_name="Direct", last_name="Join",
            username="direct_join_test",
        )
        change = SimpleNamespace(
            chat=SimpleNamespace(id=CHANNEL_ID),
            new_chat_member=SimpleNamespace(user=user, status="member", is_member=True),
        )
        update = SimpleNamespace(chat_member=change)
        fake_bot = SimpleNamespace(
            ban_chat_member=AsyncMock(side_effect=[
                TelegramError("temporary Telegram failure"), True,
            ]),
            unban_chat_member=AsyncMock(return_value=True),
            revoke_chat_invite_link=AsyncMock(return_value=True),
        )
        context = SimpleNamespace(bot=fake_bot)

        with patch("bot.send_ui_message", AsyncMock()):
            await handle_chat_member(update, context)

        queued = db.execute(
            "SELECT action,attempts FROM community_removal_tasks WHERE user_id=?",
            (uid,),
        ).fetchone()
        self.assertEqual((queued["action"], queued["attempts"]), ("direct_remove", 1))

        db.execute(
            "UPDATE community_removal_tasks SET next_attempt_at='' WHERE user_id=?",
            (uid,),
        )
        db.commit()
        await retry_community_removals(context, only_user_id=uid)

        self.assertIsNone(db.execute(
            "SELECT user_id FROM community_removal_tasks WHERE user_id=?", (uid,)
        ).fetchone())
        self.assertEqual(fake_bot.ban_chat_member.await_count, 2)
        fake_bot.unban_chat_member.assert_awaited_once_with(
            CHANNEL_ID, uid, only_if_banned=True,
        )
        db.execute("DELETE FROM user_profiles WHERE user_id=?", (uid,))
        db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.commit()


class CommunityRemovalFailureAlertTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_revocation_and_permanent_ban_both_alert_admin(self):
        for uid, status, action in (
            (700021, "revoked", "remove"),
            (700022, "banned", "ban"),
        ):
            db.execute("DELETE FROM community_removal_tasks WHERE user_id=?", (uid,))
            db.execute("DELETE FROM users WHERE user_id=?", (uid,))
            set_user(uid, status)
            db.execute(
                "INSERT INTO community_removal_tasks(user_id,attempts,created_at,next_attempt_at,action) "
                "VALUES(?,0,?,? ,?)",
                (uid, now(), now(), action),
            )
            db.commit()

            class FailingBot:
                async def ban_chat_member(self, chat_id, target):
                    raise TelegramError("temporary removal failure")

            with patch("bot.send_ui_message", AsyncMock()) as alert:
                await retry_community_removals(
                    SimpleNamespace(bot=FailingBot()), only_user_id=uid
                )

            alert.assert_awaited_once()
            message = alert.await_args.args[1]
            self.assertIn(str(uid), message)
            self.assertIn("Retry 1", message)
            self.assertIn(action, message)
            task = db.execute(
                "SELECT attempts FROM community_removal_tasks WHERE user_id=?", (uid,)
            ).fetchone()
            self.assertEqual(task["attempts"], 1)
            db.execute("DELETE FROM community_removal_tasks WHERE user_id=?", (uid,))
            db.execute("DELETE FROM users WHERE user_id=?", (uid,))
            db.commit()


    async def test_removal_and_ban_alert_again_when_retries_are_exhausted(self):
        for uid, status, action in (
            (700023, "revoked", "remove"),
            (700024, "banned", "ban"),
        ):
            db.execute("DELETE FROM community_removal_tasks WHERE user_id=?", (uid,))
            db.execute("DELETE FROM users WHERE user_id=?", (uid,))
            set_user(uid, status)
            db.execute(
                "INSERT INTO community_removal_tasks(user_id,attempts,created_at,next_attempt_at,action) "
                "VALUES(?,?,?,?,?)",
                (uid, MAX_DELETION_ATTEMPTS - 1, now(), now(), action),
            )
            db.commit()

            class FailingBot:
                async def ban_chat_member(self, chat_id, target):
                    raise TelegramError("permanent removal failure")

            with patch("bot.send_ui_message", AsyncMock()) as alert:
                await retry_community_removals(
                    SimpleNamespace(bot=FailingBot()), only_user_id=uid
                )

            alert.assert_awaited_once()
            message = alert.await_args.args[1]
            self.assertIn(str(uid), message)
            self.assertIn(f"Retry {MAX_DELETION_ATTEMPTS}", message)
            self.assertIn(action, message)
            task = db.execute(
                "SELECT attempts FROM community_removal_tasks WHERE user_id=?", (uid,)
            ).fetchone()
            self.assertEqual(task["attempts"], MAX_DELETION_ATTEMPTS)
            db.execute("DELETE FROM community_removal_tasks WHERE user_id=?", (uid,))
            db.execute("DELETE FROM users WHERE user_id=?", (uid,))
            db.commit()


class ApplicantStatusNotificationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Isolate the global notice outbox from earlier test classes.
        db.execute("DELETE FROM settings WHERE key LIKE ?", ("user_status_notice:%",))
        db.commit()

    async def test_ban_account_notifies_a_user_who_has_never_applied(self):
        uid = 799997114
        record_profile(SimpleNamespace(id=uid, first_name="Never", last_name="Applied", username="neverapplied"))

        class FakeBot:
            async def ban_chat_member(self, chat_id, target):
                return True

        with patch("bot.delete_review_messages", new=AsyncMock()), \
             patch("bot.replace_user_dashboard", new=AsyncMock(return_value=1501)) as replace:
            result = await ban_account(SimpleNamespace(bot=FakeBot()), uid)
        self.assertTrue(result["banned"])
        self.assertEqual(get_status(uid), "banned")
        replace.assert_awaited_once()
        self.assertIn("permanently banned", replace.await_args.args[2])
        db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.execute("DELETE FROM settings WHERE key LIKE ?", (f"user_status_notice:{uid}:%",))
        db.commit()

    async def test_ban_notice_creates_dashboard_for_user_who_never_applied(self):
        uid = 799997101
        db.execute("DELETE FROM settings WHERE key LIKE ?", (f"user_status_notice:{uid}:%",))
        db.execute("DELETE FROM settings WHERE key=?", (f"ui_message:{uid}:home",))
        set_user(uid, "banned")
        with patch("bot.replace_user_dashboard", new=AsyncMock(return_value=1201)) as replace:
            self.assertTrue(await deliver_user_status_notice(uid, "banned"))
            self.assertFalse(await deliver_user_status_notice(uid, "banned"))
        replace.assert_awaited_once()
        self.assertEqual(replace.await_args.args[0:2], (uid, uid))
        self.assertIn("permanently banned", replace.await_args.args[2])
        self.assertIsNone(replace.await_args.args[3])
        self.assertEqual(get_setting(f"user_status_notice:{uid}:banned"), "sent")
        self.assertEqual(get_status(uid), "banned")
        db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.execute("DELETE FROM settings WHERE key LIKE ?", (f"user_status_notice:{uid}:%",))
        db.execute("DELETE FROM settings WHERE key=?", (f"ui_message:{uid}:home",))
        db.commit()

    async def test_failed_notice_delivery_is_retried_without_duplicate_dashboard(self):
        uid = 799997111
        set_user(uid, "banned")
        db.execute("DELETE FROM settings WHERE key LIKE ?", (f"user_status_notice:{uid}:%",))
        with patch("bot.replace_user_dashboard", new=AsyncMock(side_effect=[
            TelegramError("temporary delivery failure"), 1402,
        ])) as replace:
            self.assertFalse(await deliver_user_status_notice(uid, "banned"))
            self.assertEqual(get_setting(f"user_status_notice:{uid}:banned"), "pending")
            await retry_pending_user_status_notices()
        self.assertEqual(replace.await_count, 2)
        self.assertEqual(get_setting(f"user_status_notice:{uid}:banned"), "sent")
        db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.execute("DELETE FROM settings WHERE key LIKE ?", (f"user_status_notice:{uid}:%",))
        db.commit()

    async def test_permanently_undeliverable_notice_is_not_retried_each_sweep(self):
        uid = 799997116
        set_user(uid, "banned")
        db.execute("DELETE FROM settings WHERE key LIKE ?", (f"user_status_notice:{uid}:%",))
        permanent_error = TelegramError("Forbidden: bot can't initiate conversation with a user")
        with patch("bot.replace_user_dashboard", new=AsyncMock(side_effect=permanent_error)) as replace:
            self.assertFalse(await deliver_user_status_notice(uid, "banned"))
            self.assertEqual(get_setting(f"user_status_notice:{uid}:banned"), "undeliverable")
            await retry_pending_user_status_notices()
            await retry_pending_user_status_notices()
        replace.assert_awaited_once()
        self.assertEqual(get_setting(f"user_status_notice:{uid}:banned"), "undeliverable")
        db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.execute("DELETE FROM settings WHERE key LIKE ?", (f"user_status_notice:{uid}:%",))
        db.commit()

    async def test_ambiguous_telegram_send_is_not_automatically_duplicated(self):
        uid = 799997113
        set_user(uid, "banned")
        db.execute("DELETE FROM settings WHERE key LIKE ?", (f"user_status_notice:{uid}:%",))
        with patch("bot.replace_user_dashboard", new=AsyncMock(
            side_effect=TelegramError("STATUS_NOTICE_DELIVERY_AMBIGUOUS")
        )) as replace:
            self.assertFalse(await deliver_user_status_notice(uid, "banned"))
            self.assertEqual(get_setting(f"user_status_notice:{uid}:banned"), "sending")
            await retry_pending_user_status_notices()
        replace.assert_awaited_once()
        self.assertEqual(get_setting(f"user_status_notice:{uid}:banned"), "sending")
        db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.execute("DELETE FROM settings WHERE key LIKE ?", (f"user_status_notice:{uid}:%",))
        db.commit()

    async def test_stale_ban_notice_is_discarded_after_account_is_reinstated(self):
        uid = 799997112
        set_user(uid, "new")
        set_setting(f"user_status_notice:{uid}:banned", "pending")
        set_setting(f"user_status_notice:{uid}:reinstated", "sent")
        with patch("bot.replace_user_dashboard", new=AsyncMock()) as replace:
            await retry_pending_user_status_notices()
        replace.assert_not_awaited()
        self.assertIsNone(get_setting(f"user_status_notice:{uid}:banned"))
        self.assertEqual(get_setting(f"user_status_notice:{uid}:reinstated"), "sent")
        db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.commit()

    async def test_reinstatement_notice_is_sent_for_user_with_no_application(self):
        uid = 799997102
        db.execute("DELETE FROM settings WHERE key LIKE ?", (f"user_status_notice:{uid}:%",))
        db.execute("DELETE FROM settings WHERE key=?", (f"ui_message:{uid}:home",))
        set_user(uid, "new")
        with patch("bot.replace_user_dashboard", new=AsyncMock(return_value=1202)) as replace:
            self.assertTrue(await deliver_user_status_notice(uid, "reinstated"))
        replace.assert_awaited_once()
        self.assertEqual(replace.await_args.args[0:2], (uid, uid))
        self.assertIn("ban has been lifted", replace.await_args.args[2])
        labels = [button.text for row in replace.await_args.args[3].inline_keyboard for button in row]
        self.assertEqual(labels, ["Start verification"])
        self.assertEqual(get_setting(f"user_status_notice:{uid}:reinstated"), "sent")
        db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.execute("DELETE FROM settings WHERE key LIKE ?", (f"user_status_notice:{uid}:%",))
        db.execute("DELETE FROM settings WHERE key=?", (f"ui_message:{uid}:home",))
        db.commit()

    async def test_queued_unban_sends_reinstatement_only_after_telegram_confirms(self):
        uid = 799997103
        db.execute("DELETE FROM settings WHERE key LIKE ?", (f"user_status_notice:{uid}:%",))
        set_user(uid, "unbanning")
        db.execute(
            "INSERT INTO community_removal_tasks(user_id,attempts,created_at,next_attempt_at,action) "
            "VALUES(?,0,?,?,'unban') ON CONFLICT(user_id) DO UPDATE SET "
            "attempts=0,next_attempt_at=excluded.next_attempt_at,action='unban'",
            (uid, now(), now()),
        )
        db.commit()

        class FakeBot:
            async def unban_chat_member(self, chat_id, target, only_if_banned=True):
                return True

        with patch("bot.replace_user_dashboard", new=AsyncMock(return_value=1203)) as replace:
            await retry_community_removals(SimpleNamespace(bot=FakeBot()), only_user_id=uid)
        self.assertEqual(get_status(uid), "new")
        replace.assert_awaited_once()
        self.assertIn("ban has been lifted", replace.await_args.args[2])
        self.assertEqual(get_setting(f"user_status_notice:{uid}:reinstated"), "sent")
        db.execute("DELETE FROM community_removal_tasks WHERE user_id=?", (uid,))
        db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.execute("DELETE FROM settings WHERE key LIKE ?", (f"user_status_notice:{uid}:%",))
        db.execute("DELETE FROM settings WHERE key=?", (f"ui_message:{uid}:home",))
        db.commit()

    async def test_blocked_dashboard_has_no_applicant_actions(self):
        from bot import main_menu
        for uid, status in ((799997104, "banned"), (799997105, "unbanning")):
            set_user(uid, status)
            self.assertEqual(len(main_menu(uid).inline_keyboard), 0)
            db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.commit()

    async def test_never_applied_dashboard_is_explicit_and_offers_start(self):
        from bot import send_home
        uid = 799997108
        set_user(uid, "new")
        message = SimpleNamespace(chat=SimpleNamespace(id=uid))
        with patch("bot.upsert_ui_message", new=AsyncMock()) as upsert:
            await send_home(message, uid)
        self.assertIn("VERIFICATION NOT STARTED", upsert.await_args.args[3])
        self.assertIn("have not submitted", upsert.await_args.args[3])
        labels = [button.text for row in upsert.await_args.args[4].inline_keyboard for button in row]
        self.assertIn("Start verification", labels)
        db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.commit()

    async def test_applicant_dashboard_distinguishes_expired_and_in_progress(self):
        from bot import send_home
        message = SimpleNamespace(chat=SimpleNamespace(id=799997109))
        expired_uid = 799997109
        active_uid = 799997110
        set_user(expired_uid, "expired")
        set_user(active_uid, "new")
        save_session(active_uid, "license", {"prompt_message_id": 1401})
        with patch("bot.upsert_ui_message", new=AsyncMock()) as upsert:
            await send_home(message, expired_uid)
            self.assertIn("APPLICATION EXPIRED", upsert.await_args.args[3])
            await send_home(SimpleNamespace(chat=SimpleNamespace(id=active_uid)), active_uid)
            self.assertIn("VERIFICATION IN PROGRESS", upsert.await_args.args[3])
        db.execute("DELETE FROM users WHERE user_id IN (?,?)", (expired_uid, active_uid))
        db.execute("DELETE FROM sessions WHERE user_id IN (?,?)", (expired_uid, active_uid))
        db.commit()

    async def test_notification_creates_first_dashboard_when_none_exists(self):
        uid = 799997115
        db.execute("DELETE FROM settings WHERE key=?", (f"ui_message:{uid}:home",))
        with patch("bot.send_ui_message", new=AsyncMock(return_value={"message_id": 1502})) as send:
            result = await replace_user_dashboard(uid, uid, "<h2>ACCOUNT BANNED</h2>")
        self.assertEqual(result, 1502)
        send.assert_awaited_once_with(uid, "<h2>ACCOUNT BANNED</h2>", None)
        self.assertEqual(get_setting(f"ui_message:{uid}:home"), "1502")
        db.execute("DELETE FROM settings WHERE key=?", (f"ui_message:{uid}:home",))
        db.commit()

    async def test_status_notification_deletes_old_dashboard_before_sending_replacement(self):
        uid = 799997106
        old_id, new_id = 1301, 1302
        set_setting(f"ui_message:{uid}:home", str(old_id))
        with patch("bot.disable_message_keyboard", new=AsyncMock(return_value=True)) as disable, \
             patch("bot.delete_message_api_tracked", new=AsyncMock(return_value=True)) as delete, \
             patch("bot.send_ui_message", new=AsyncMock(return_value={"message_id": new_id})) as send:
            result = await replace_user_dashboard(uid, uid, "<h2>ACCOUNT BANNED</h2>")
        self.assertEqual(result, new_id)
        disable.assert_awaited_once_with(uid, old_id)
        delete.assert_awaited_once_with(uid, old_id, f"ui:{uid}:home")
        send.assert_awaited_once()
        self.assertEqual(get_setting(f"ui_message:{uid}:home"), str(new_id))
        db.execute("DELETE FROM settings WHERE key=?", (f"ui_message:{uid}:home",))
        db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.commit()

    async def test_permanent_dashboard_replacement_rejections_are_terminal(self):
        # A permanent rejection can occur while disabling or deleting an
        # existing dashboard, before sendMessage is attempted. Both paths must
        # preserve Telegram's Forbidden error for terminal classification.
        for uid, failing_step in ((799997117, "disable"), (799997118, "delete")):
            set_user(uid, "banned")
            set_setting(f"user_status_notice:{uid}:banned", "pending")
            set_setting(f"ui_message:{uid}:home", "1601")
            permanent_error = TelegramError("Forbidden: bot was blocked by the user")
            with patch("bot.disable_message_keyboard", new=AsyncMock(
                side_effect=permanent_error if failing_step == "disable" else None
            )), patch("bot.delete_message_api_tracked", new=AsyncMock(
                side_effect=permanent_error if failing_step == "delete" else None
            )), patch("bot.send_ui_message", new=AsyncMock(return_value={"message_id": 1602})):
                self.assertFalse(await deliver_user_status_notice(uid, "banned"))
            self.assertEqual(get_setting(f"user_status_notice:{uid}:banned"), "undeliverable")
            db.execute("DELETE FROM users WHERE user_id=?", (uid,))
            db.execute("DELETE FROM settings WHERE key LIKE ?", (f"user_status_notice:{uid}:%",))
            db.execute("DELETE FROM settings WHERE key=?", (f"ui_message:{uid}:home",))
        db.commit()

    async def test_status_notification_reuses_dashboard_when_telegram_48_hour_limit_blocks_delete(self):
        uid = 799997107
        old_id = 1303
        set_setting(f"ui_message:{uid}:home", str(old_id))
        with patch("bot.disable_message_keyboard", new=AsyncMock(return_value=True)), \
             patch("bot.delete_message_api_tracked", new=AsyncMock(side_effect=TelegramError("Message can't be deleted for more than 48 hours"))), \
             patch("bot.edit_ui_message", new=AsyncMock(return_value=True)) as edit, \
             patch("bot.send_ui_message", new=AsyncMock()) as send:
            result = await replace_user_dashboard(uid, uid, "<h2>ACCOUNT REINSTATED</h2>")
        self.assertEqual(result, old_id)
        edit.assert_awaited_once_with(uid, old_id, "<h2>ACCOUNT REINSTATED</h2>", None)
        send.assert_not_awaited()
        self.assertEqual(get_setting(f"ui_message:{uid}:home"), str(old_id))
        db.execute("DELETE FROM settings WHERE key=?", (f"ui_message:{uid}:home",))
        db.execute("DELETE FROM users WHERE user_id=?", (uid,))
        db.commit()


if __name__ == "__main__":
    unittest.main()
