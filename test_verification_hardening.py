"""Synthetic records only. Exercise the same entry points on both CI databases."""

import json
import os
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import test_persistence  # establishes isolated environment
import bot
import evidence
import recovery
from telegram.error import TelegramError


class KeyTests(unittest.TestCase):
    def test_missing_or_invalid_configuration(self):
        for value in ("", "01", "bad-key"):
            with (
                patch.dict(os.environ, EVIDENCE_KEYS=value),
                self.assertRaises(RuntimeError),
            ):
                evidence.Vault.configured()

    def test_legacy_migration_rotation_and_wrong_key_rollback(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        db = bot.Database(conn, "sqlite")
        db.execute("CREATE TABLE sessions(user_id INTEGER PRIMARY KEY,payload TEXT)")
        db.execute(
            "CREATE TABLE review_evidence(user_id INTEGER PRIMARY KEY,dob TEXT,assets TEXT,created_at TEXT)"
        )
        db.execute("INSERT INTO sessions VALUES(7,'{}')")
        files = [dict(kind="photo", file_id=x) for x in ("front", "selfie")]
        db.execute(
            "INSERT INTO review_evidence VALUES(7,?,?,?)",
            ("01/01/1990", json.dumps(files), bot.now()),
        )
        db.commit()
        first, second = os.urandom(32), os.urandom(32)
        evidence.migrate(db, evidence.Vault([first]))
        old = db.execute("SELECT * FROM review_evidence").fetchone()
        self.assertTrue(old["dob"].startswith("v1:"))
        with self.assertRaises(ValueError):
            evidence.migrate(db, evidence.Vault([second]))
        self.assertEqual(old, db.execute("SELECT * FROM review_evidence").fetchone())
        original = evidence.review(db, evidence.Vault([first]), 7)
        evidence.migrate(db, evidence.Vault([second, first]))
        rotated = evidence.review(db, evidence.Vault([second]), 7)
        self.assertEqual(rotated, original)
        self.assertEqual(rotated["assets"], files)
        self.assertIsNone(evidence.review(db, evidence.Vault([first]), 7))
        payload = db.execute("SELECT payload FROM sessions").fetchone()[0]
        self.assertEqual(evidence.Vault([second]).open("payload:7", payload), "{}")
        with self.assertRaises(ValueError):
            evidence.Vault([second]).open("payload:8", payload)


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    uid = 539003031

    def setUp(self):
        self.addCleanup(self.clean)
        self.clean()

    def clean(self):
        with bot.db.transaction():
            for table in (
                "sessions",
                "users",
                "review_evidence",
                "join_tasks",
                "invite_links",
            ):
                bot.db.execute("DELETE FROM " + table + " WHERE user_id=?", (self.uid,))
            bot.db.execute(
                "DELETE FROM deletion_tasks WHERE reason=?", (f"review:{self.uid}",)
            )
            bot.db.execute("DELETE FROM audit_events WHERE target_id=?", (self.uid,))

    def seed(self, dob="01/01/2000"):
        bot.set_user(self.uid, "pending", [33311, 33312])
        return bot.set_review_evidence(
            self.uid, dob, [dict(kind="photo", file_id=x) for x in ("front", "selfie")]
        )

    async def refuse(self, case):
        q = SimpleNamespace(
            from_user=SimpleNamespace(id=bot.ADMIN_ID),
            message=SimpleNamespace(
                chat=SimpleNamespace(id=bot.ADMIN_ID), message_id=33311
            ),
            answer=AsyncMock(),
        )
        with (
            patch("bot.edit_query", AsyncMock()),
            patch("bot.send_invitation", AsyncMock()) as invite,
        ):
            await bot.admin_callback(
                q, None, "approve", ["admin", "approve", str(self.uid), case]
            )
            invite.assert_not_awaited()
        self.assertNotEqual(bot.get_status(self.uid), "approved")

    async def test_replaced_missing_and_underage_cases(self):
        old = self.seed()
        current = self.seed()
        await self.refuse(old)
        bot.clear_review_evidence(self.uid)
        await self.refuse(current)
        await self.refuse(self.seed(bot.local_community_date().strftime("%m/%d/%Y")))

    async def test_pending_deadline_survives_dashboard_refresh(self):
        case = self.seed()
        bot.db.execute(
            "UPDATE review_evidence SET created_at='2000-01-01T00:00:00+00:00' WHERE user_id=?",
            (self.uid,),
        )
        bot.db.commit()
        await self.refuse(case)
        self.assertEqual(bot.get_status(self.uid), "expired")
        self.assertIsNone(bot.read_case(self.uid))

    async def test_dob_and_assets_are_sealed_and_tampering_fails_closed(self):
        case = self.seed()
        row = bot.db.execute(
            "SELECT * FROM review_evidence WHERE user_id=?", (self.uid,)
        ).fetchone()
        self.assertNotIn("01/01/2000", row["dob"])
        self.assertNotIn("selfie", row["assets"])
        bot.db.execute(
            "UPDATE review_evidence SET assets=? WHERE user_id=?",
            (row["dob"], self.uid),
        )
        bot.db.commit()
        await self.refuse(case)

    async def test_retry_rechecks_current_status(self):
        api = AsyncMock()
        api.approve_chat_join_request.side_effect = TelegramError("temporary")
        bot.set_user(self.uid, "approved")
        recovery.enqueue(bot.db, self.uid, bot.now())
        await recovery.deliver(bot.db, api, bot.CHANNEL_ID, self.uid, bot.get_status)
        bot.set_user(self.uid, "revoked")
        bot.db.execute("UPDATE join_tasks SET due='' WHERE user_id=?", (self.uid,))
        bot.db.commit()
        await bot.retry_joins(SimpleNamespace(bot=api))
        api.decline_chat_join_request.assert_awaited_once_with(bot.CHANNEL_ID, self.uid)
        self.assertIsNone(
            bot.db.execute(
                "SELECT 1 FROM join_tasks WHERE user_id=?", (self.uid,)
            ).fetchone()
        )

    async def test_cleanup_survives_unrelated_failure(self):
        ok = AsyncMock()
        with self.assertLogs("recovery", level="ERROR"):
            failed = await recovery.sweep(
                [("bad", AsyncMock(side_effect=RuntimeError())), ("ok", ok)]
            )
        self.assertEqual(failed, ["bad"])
        ok.assert_awaited_once()

    async def test_replace_id_and_correct_date(self):
        bot.save_session(
            self.uid,
            "selfie",
            dict(
                prompt_message_id=42, dob="01/01/1990", license_file={"file_id": "old"}
            ),
        )
        q = SimpleNamespace(
            from_user=SimpleNamespace(id=self.uid),
            message=SimpleNamespace(message_id=42),
            answer=AsyncMock(),
        )
        with patch("bot.edit_query", AsyncMock()):
            for action, expected in [
                ("replaceid", "license"),
                ("correctdob", "dob_year"),
            ]:
                q.data = "user:" + action
                await bot.dispatch_callback(SimpleNamespace(callback_query=q), None)
                stage, data = bot.get_session(self.uid)
                self.assertEqual(stage, expected)
                self.assertNotIn("license_file", data)
            self.assertNotIn("dob", data)

    async def test_refresh_checks_status_and_reuses_active_link(self):
        q = SimpleNamespace(
            from_user=SimpleNamespace(id=self.uid),
            data="user:refreshinvite",
            answer=AsyncMock(),
        )
        update = SimpleNamespace(callback_query=q)
        with (
            patch("bot.edit_query", AsyncMock()) as edit,
            patch(
                "bot._send_invitation_locked", AsyncMock(return_value="sent")
            ) as send,
        ):
            await bot.dispatch_callback(update, None)
            send.assert_not_awaited()
            bot.set_user(self.uid, "approved")
            bot.db.execute(
                "INSERT INTO invite_links(user_id, invite_link, expires_at, updated_at, delivery_status) VALUES(?,?,?,?,?)",
                (
                    self.uid,
                    "https://t.me/+synthetic",
                    "2099-01-01T00:00:00+00:00",
                    bot.now(),
                    "sent",
                ),
            )
            bot.db.commit()
            await bot.dispatch_callback(update, None)
            send.assert_not_awaited()
            self.assertEqual(
                edit.await_args.args[2].inline_keyboard[0][0].url,
                "https://t.me/+synthetic",
            )
            bot.db.execute(
                "UPDATE invite_links SET expires_at=? WHERE user_id=?",
                ("2000-01-01T00:00:00+00:00", self.uid),
            )
            bot.db.commit()
            await bot.dispatch_callback(update, None)
            send.assert_awaited_once_with(None, self.uid, force=True)

    async def test_diagnostics_and_bounded_retry(self):
        import operations
        from telegram.error import Forbidden

        api = SimpleNamespace(
            id=1,
            get_chat_member=AsyncMock(
                return_value=SimpleNamespace(
                    can_invite_users=True, can_restrict_members=False
                )
            ),
            decline_chat_join_request=AsyncMock(side_effect=Forbidden("synthetic")),
        )
        recovery.enqueue(bot.db, self.uid, bot.now())
        for _ in range(2):
            await recovery.deliver(
                bot.db, api, bot.CHANNEL_ID, self.uid, bot.get_status
            )
        api.decline_chat_join_request.assert_awaited_once()
        health, _ = await operations.status(bot.db, api, bot.CHANNEL_ID, True)
        self.assertIn("Invitations · enabled", health)
        self.assertIn("Removals · check permission", health)
        issues, buttons = await operations.status(bot.db, api, bot.CHANNEL_ID, False)
        self.assertIn("Join retries stopped", issues)
        self.assertIn(
            "admin:retryjoins",
            [b.callback_data for row in buttons.inline_keyboard for b in row],
        )

    async def test_session_expiry_is_enforced_before_next_sweep(self):
        bot.save_session(self.uid, "license", dict(dob="01/01/1990"))
        bot.db.execute(
            "UPDATE sessions SET updated_at=? WHERE user_id=?",
            ("2000-01-01T00:00:00+00:00", self.uid),
        )
        bot.db.commit()
        self.assertEqual(bot.get_session(self.uid), (None, {}))
        self.assertIsNone(
            bot.db.execute(
                "SELECT * FROM sessions WHERE user_id=?", (self.uid,)
            ).fetchone()
        )
