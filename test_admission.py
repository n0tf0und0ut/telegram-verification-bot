import unittest

from admission import direct_membership_decision, join_request_decision


class AdmissionTests(unittest.TestCase):
    def test_only_approved_accounts_are_kept_after_direct_add(self):
        self.assertEqual(direct_membership_decision("approved"), "keep")
        for status in ("new", "pending", "rejected", "expired", "revoked", "banned", "unexpected"):
            with self.subTest(status=status):
                self.assertEqual(direct_membership_decision(status), "remove")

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
