import unittest

from admission import join_request_decision


class AdmissionTests(unittest.TestCase):
    def test_approved_account_is_admitted(self):
        self.assertEqual(join_request_decision("approved"), "approve")

    def test_pending_account_is_denied(self):
        self.assertEqual(join_request_decision("pending"), "decline")

    def test_new_account_is_denied(self):
        self.assertEqual(join_request_decision("new"), "decline")

    def test_rejected_account_is_denied(self):
        self.assertEqual(join_request_decision("rejected"), "decline")

    def test_revoked_account_is_denied(self):
        self.assertEqual(join_request_decision("revoked"), "decline")

    def test_unknown_status_is_denied(self):
        self.assertEqual(join_request_decision("unexpected"), "decline")


if __name__ == "__main__":
    unittest.main()
