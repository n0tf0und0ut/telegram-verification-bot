import logging
import os
import unittest
from unittest.mock import AsyncMock, patch

import httpx

os.environ.setdefault("EVIDENCE_KEYS", os.urandom(32).hex())
os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_ID", "1")
os.environ.setdefault("CHANNEL_ID", "-1001")
os.environ.setdefault("DB_PATH", ":memory:")

import bot
from telegram.error import BadRequest, Forbidden, TelegramError


class TransportHardening(unittest.IsolatedAsyncioTestCase):
    async def test_missing_message_is_a_typed_idempotent_delete(self):
        response = httpx.Response(400, json={
            "ok": False, "error_code": 400, "description": "Bad Request: message to delete not found"
        })
        with patch.object(bot, "API_CLIENT", AsyncMock(post=AsyncMock(return_value=response))):
            with self.assertRaisesRegex(BadRequest, "message to delete not found"):
                await bot.telegram_api("deleteMessage", {"chat_id": 5, "message_id": 6})
            self.assertTrue(await bot.delete_message_api_tracked(5, 6, "synthetic-test"))

    async def test_keyboard_preserves_permanent_outcome(self):
        response = httpx.Response(403, json={
            "ok": False, "error_code": 403, "description": "Forbidden"
        })
        with patch.object(bot, "API_CLIENT", AsyncMock(post=AsyncMock(return_value=response))):
            with self.assertRaises(Forbidden) as error:
                await bot.disable_message_keyboard(5, 6)
        self.assertTrue(bot.is_permanent_status_notice_delivery_error(error.exception))

    async def test_unconfirmed_transport_errors_suppress_exception_chain(self):
        with patch.object(bot, "API_CLIENT", AsyncMock(post=AsyncMock(side_effect=httpx.ReadTimeout("internal details")))):
            with self.assertRaisesRegex(TelegramError, "Telegram API request failed: ReadTimeout") as error:
                await bot.telegram_api("sendMessage", {})
        self.assertTrue(error.exception.__suppress_context__)

    def test_log_filter_drops_exception_chains_and_redacts_configured_values(self):
        try:
            raise ValueError("internal details")
        except ValueError:
            import sys
            record = logging.LogRecord("bot", logging.WARNING, __file__, 1,
                                       "Connection %s", ("synthetic-secret",), sys.exc_info())
        with patch.object(bot, "TOKEN", "synthetic-secret"):
            self.assertTrue(bot.SafeLogFilter().filter(record))
        self.assertEqual(record.getMessage(), "Connection [redacted] (ValueError)")
        self.assertIsNone(record.exc_info)
        self.assertGreaterEqual(logging.getLogger("httpx").level, logging.WARNING)
