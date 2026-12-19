"""Consent notice advertises only the bot's actual retention controls."""
import ast
from pathlib import Path
import unittest


class PrivacyNoticeTests(unittest.TestCase):
    def test_notice_has_retention_withdrawal_and_a_private_contact_before_consent(self):
        source = Path(__file__).with_name("bot.py")
        tree = ast.parse(source.read_text(encoding="utf-8"))
        fn = next(fn for fn in tree.body if isinstance(fn, ast.FunctionDef) and fn.name == "consent_text")
        namespace = {}
        exec(compile(ast.Module(body=[fn], type_ignores=[]), str(source), "exec"), namespace)
        text = namespace["consent_text"]()
        for wording in ("21+", "24 hours", "48 hours", "Withdraw request", "contact the community administrator privately", "Do not send your ID again"):
            self.assertIn(wording, text)

    def test_public_onboarding_is_strictly_21_and_uses_the_nonreset_link(self):
        text = Path(__file__).with_name("VERIFICATION_CHANNEL_POST.md").read_text()
        self.assertIn("adults aged 21 or older", text)
        self.assertNotIn("18+", text)
        self.assertIn("Continue verification", text)
        self.assertIn("`https://t.me/YOUR_BOT_USERNAME`", text)
        self.assertIn("Do not publish", text)
