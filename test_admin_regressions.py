import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

# Initializes the isolated test database and bot environment before importing bot.
import test_persistence  # noqa: F401
from telegram.error import TelegramError
from bot import (
    ADMIN_ID, db, admin_menu, ban_account, get_session, get_status,
    admin_callback, record_profile, retry_community_removals, save_session, set_user, select_member, show_member_selector,
    unban_account, set_review_evidence, get_review_evidence,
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

    async def test_revoke_selector_confirmation_preserves_selected_status(self):
        admin = ADMIN_ID
        target = 881007
        set_user(target, "approved")
        self.profile(target, "Revoke", "revoke_target")
        selection_query = SimpleNamespace(
            from_user=SimpleNamespace(id=admin),
            answer=AsyncMock(),
        )
        with patch("bot.edit_query", new=AsyncMock()):
            await select_member(selection_query, SimpleNamespace(), "revoke", target, 0)

        stage, payload = get_session(admin)
        self.assertEqual(stage, "admin_revoke_confirm")
        self.assertEqual(payload["target_id"], target)
        self.assertEqual(payload["target_status"], "approved")

        confirm_query = SimpleNamespace(
            from_user=SimpleNamespace(id=admin),
            answer=AsyncMock(),
        )
        with (patch("bot.edit_query", new=AsyncMock()) as edit,
              patch("bot.revoke_account", new=AsyncMock(return_value={
                  "status": "revoked", "removed": True, "invite_revoked": True,
              })) as revoke):
            await admin_callback(
                confirm_query, SimpleNamespace(), "revoke_confirm",
                ["admin", "revoke_confirm", str(target)],
            )
        revoke.assert_awaited_once()
        self.assertEqual(revoke.await_args.args[1], target)
        self.assertIn("ACCESS REVOKED", edit.await_args.args[1])
        self.assertIsNone(get_session(admin)[0])

    async def test_ban_selector_confirmation_preserves_selected_status(self):
        admin = ADMIN_ID
        target = 881008
        set_user(target, "approved")
        self.profile(target, "Ban", "ban_target")
        selection_query = SimpleNamespace(
            from_user=SimpleNamespace(id=admin),
            answer=AsyncMock(),
        )
        with patch("bot.edit_query", new=AsyncMock()):
            await select_member(selection_query, SimpleNamespace(), "ban", target, 0)

        stage, payload = get_session(admin)
        self.assertEqual(stage, "admin_ban_confirm")
        self.assertEqual(payload["target_status"], "approved")

        confirm_query = SimpleNamespace(
            from_user=SimpleNamespace(id=admin),
            answer=AsyncMock(),
        )
        with (patch("bot.edit_query", new=AsyncMock()) as edit,
              patch("bot.ban_account", new=AsyncMock(return_value={"banned": True})) as ban):
            await admin_callback(
                confirm_query, SimpleNamespace(), "ban_confirm",
                ["admin", "ban_confirm", str(target)],
            )
        ban.assert_awaited_once()
        self.assertEqual(ban.await_args.args[1], target)
        self.assertIn("Permanent ban applied", edit.await_args.args[1])
        self.assertIsNone(get_session(admin)[0])

    async def test_stale_revoke_confirmation_is_rejected_after_status_changes(self):
        admin = ADMIN_ID
        target = 881004
        set_user(target, "approved")
        save_session(admin, "admin_revoke_confirm", {
            "target_id": target, "target_name": "Test Member", "target_status": "approved",
        })
        set_user(target, "banned")
        query = SimpleNamespace(
            from_user=SimpleNamespace(id=admin),
            answer=AsyncMock(),
        )
        with (patch("bot.edit_query", new=AsyncMock()) as edit,
              patch("bot.revoke_account", new=AsyncMock()) as revoke):
            await admin_callback(query, SimpleNamespace(), "revoke_confirm", ["admin", "revoke_confirm", str(target)])
        revoke.assert_not_awaited()
        self.assertIn("CONFIRMATION EXPIRED", edit.await_args.args[1])
        self.assertIsNone(get_session(admin)[0])

    async def test_stale_ban_confirmation_is_rejected_after_status_changes(self):
        admin = ADMIN_ID
        target = 881005
        set_user(target, "approved")
        save_session(admin, "admin_ban_confirm", {
            "target_id": target, "target_name": "Test Member", "target_status": "approved",
        })
        set_user(target, "revoked")
        query = SimpleNamespace(
            from_user=SimpleNamespace(id=admin),
            answer=AsyncMock(),
        )
        with (patch("bot.edit_query", new=AsyncMock()) as edit,
              patch("bot.ban_account", new=AsyncMock()) as ban):
            await admin_callback(query, SimpleNamespace(), "ban_confirm", ["admin", "ban_confirm", str(target)])
        ban.assert_not_awaited()
        self.assertIn("INVALID BAN TARGET", edit.await_args.args[1])
        self.assertIsNone(get_session(admin)[0])

    async def test_permanent_ban_clears_in_progress_verification_session(self):
        target = 881006
        self.profile(target, "Known member", "knownmember")
        set_user(target, "approved")
        save_session(target, "selfie", {
            "dob": "01/02/2000", "license_file": {"kind": "photo", "file_id": "private-license"},
            "prompt_message_id": 883,
        })
        class FakeBot:
            async def ban_chat_member(self, chat_id, user_id):
                return True
        with patch("bot.delete_review_messages", new=AsyncMock()):
            result = await ban_account(SimpleNamespace(bot=FakeBot()), target)
        self.assertTrue(result["banned"])
        self.assertEqual(get_status(target), "banned")
        self.assertIsNone(get_session(target)[0])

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
        query = SimpleNamespace(
            from_user=SimpleNamespace(id=ADMIN_ID),
            message=SimpleNamespace(chat=SimpleNamespace(id=ADMIN_ID), message_id=881),
        )
        empty = SimpleNamespace(fetchall=lambda: [])
        banned_row = {
            "user_id": 881001, "first_name": "Banned Person",
            "last_name": "", "username": "", "status": "banned",
        }
        with patch("bot.db.execute", side_effect=[empty, SimpleNamespace(fetchall=lambda: [banned_row])]) as execute, \
             patch("bot.edit_query", new=AsyncMock()) as edit:
            await show_member_selector(query, SimpleNamespace(bot=SimpleNamespace()), "unban", 0)
        selector_sql = execute.call_args_list[1].args[0]
        self.assertIn("u.status='banned'", selector_sql)
        markup = edit.await_args.kwargs["reply_markup"]
        buttons = [button for row in markup.inline_keyboard for button in row]
        targets = [button.callback_data for button in buttons if button.callback_data and button.callback_data.startswith("admin:select:")]
        self.assertEqual(targets, ["admin:select:unban:881001:0"])
        selector_labels = " ".join(button.text for button in buttons)
        self.assertIn("Profile A", selector_labels)
        self.assertNotIn("881001", selector_labels)

    async def test_unban_selector_is_empty_when_no_accounts_are_banned(self):
        query = SimpleNamespace(
            from_user=SimpleNamespace(id=ADMIN_ID),
            message=SimpleNamespace(chat=SimpleNamespace(id=ADMIN_ID), message_id=882),
        )
        empty = SimpleNamespace(fetchall=lambda: [])
        with patch("bot.db.execute", side_effect=[empty, empty]) as execute, \
             patch("bot.edit_query", new=AsyncMock()) as edit:
            await show_member_selector(query, SimpleNamespace(bot=SimpleNamespace()), "unban", 0)
        selector_sql = execute.call_args_list[1].args[0]
        self.assertIn("u.status='banned'", selector_sql)
        html = edit.await_args.args[1]
        markup = edit.await_args.kwargs["reply_markup"]
        buttons = [button for row in markup.inline_keyboard for button in row]
        self.assertIn("No banned members to unban", html)
        self.assertEqual([button.callback_data for button in buttons], ["admin:home"])

    async def test_successful_unban_resets_account_to_new_and_clears_session(self):
        target = 881001
        set_user(target, "banned")
        save_session(target, "selfie", {"dob": "2000-01-01", "prompt_message_id": 44})
        set_review_evidence(target, "01/02/2000", [
            {"kind": "photo", "file_id": "license"}, {"kind": "photo", "file_id": "selfie"},
        ])

        class FakeBot:
            async def unban_chat_member(self, chat_id, user_id, only_if_banned=True):
                return True

        result = await unban_account(SimpleNamespace(bot=FakeBot()), target)
        self.assertIs(result, True)
        self.assertEqual(get_status(target), "new")
        self.assertIsNone(get_session(target)[0])
        self.assertIsNone(get_review_evidence(target))
        self.assertIsNone(db.execute(
            "SELECT user_id FROM community_removal_tasks WHERE user_id=?", (target,)
        ).fetchone())

    async def test_invite_cleanup_failure_keeps_unbanned_account_closed_until_retry(self):
        target = 881003
        set_user(target, "banned")
        db.execute(
            "INSERT INTO invite_links(user_id,invite_link,expires_at,updated_at,delivery_status) "
            "VALUES(?,?,?,?,?)",
            (target, "https://t.me/+old-invite", "2099-01-01T00:00:00+00:00", "2026-12-16T00:00:00+00:00", "sent"),
        )
        db.commit()

        class InitiallyFailingBot:
            async def unban_chat_member(self, chat_id, user_id, only_if_banned=True):
                return True

            async def revoke_chat_invite_link(self, chat_id, invite_link):
                raise TelegramError("temporary invite cleanup failure")

        result = await unban_account(SimpleNamespace(bot=InitiallyFailingBot()), target)
        self.assertEqual(result, "queued")
        self.assertEqual(get_status(target), "unbanning")
        self.assertIsNotNone(db.execute(
            "SELECT invite_link FROM invite_links WHERE user_id=?", (target,)
        ).fetchone())

        db.execute(
            "UPDATE community_removal_tasks SET next_attempt_at=? WHERE user_id=?",
            ("", target),
        )
        db.commit()

        class RecoveredBot:
            async def unban_chat_member(self, chat_id, user_id, only_if_banned=True):
                return True

            async def revoke_chat_invite_link(self, chat_id, invite_link):
                return True

        await retry_community_removals(SimpleNamespace(bot=RecoveredBot()))
        self.assertEqual(get_status(target), "new")
        self.assertIsNone(db.execute(
            "SELECT user_id FROM invite_links WHERE user_id=?", (target,)
        ).fetchone())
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
