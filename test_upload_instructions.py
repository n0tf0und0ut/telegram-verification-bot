"""Regression tests for applicant identity-upload instructions."""

from pathlib import Path
import unittest


class UploadInstructionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = "\n".join(Path(__file__).with_name(name + ".py").read_text(encoding="utf-8")
            for name in ("bot", "applicant", "administration", "uploads", "operations", "invitations", "notifications", "moderation"))

    def test_id_gallery_instruction_is_used_for_initial_and_resumed_prompts(self):
        instruction = (
            "Tap the attachment icon (📎), select Gallery or Photos, and upload "
            "a clear photo of the front of your ID."
        )
        self.assertEqual(self.source.count(instruction), 2)
        self.assertNotIn("Send a clear image of the front of your driver's license.", self.source)

    def test_selfie_gallery_instruction_is_used_for_initial_and_resumed_prompts(self):
        instruction = (
            "Tap the attachment icon (📎), select Gallery or Photos, and upload "
            "a clear selfie showing your face."
        )
        self.assertEqual(self.source.count(instruction), 2)
        self.assertNotIn("Send a clear, recent selfie with your face fully visible.", self.source)

    def test_only_front_of_id_is_requested(self):
        self.assertEqual(self.source.count("front of your ID"), 2)
        self.assertNotIn("back of your ID", self.source)


if __name__ == "__main__":
    unittest.main()
