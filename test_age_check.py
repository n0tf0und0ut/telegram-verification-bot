import unittest
from datetime import date, datetime, timezone

from age_check import community_today, parse_dob_and_age, session_dob_is_eligible


class CommunityTimezoneTests(unittest.TestCase):
    def test_default_timezone_is_us_eastern(self):
        instant = datetime(2026, 1, 1, 2, 0, tzinfo=timezone.utc)
        self.assertEqual(community_today(now=instant), date(2025, 12, 31))

    def test_eastern_timezone_switches_to_daylight_time(self):
        instant = datetime(2026, 7, 1, 2, 0, tzinfo=timezone.utc)
        self.assertEqual(community_today("America/New_York", instant), date(2026, 6, 30))

    def test_age_boundary_uses_local_calendar_date_not_utc_date(self):
        instant = datetime(2026, 1, 1, 2, 0, tzinfo=timezone.utc)
        self.assertEqual(community_today("America/New_York", instant), date(2025, 12, 31))

    def test_timezone_is_configurable(self):
        instant = datetime(2026, 1, 1, 2, 0, tzinfo=timezone.utc)
        self.assertEqual(community_today("UTC", instant), date(2026, 1, 1))


class AgeCheckTests(unittest.TestCase):
    def test_exactly_twenty_one_is_eligible(self):
        dob, age = parse_dob_and_age("12/15/2005", date(2026, 12, 15))
        self.assertEqual(dob, date(2005, 12, 15))
        self.assertEqual(age, 21)

    def test_day_before_twenty_first_birthday_is_underage(self):
        _, age = parse_dob_and_age("12/16/2005", date(2026, 12, 15))
        self.assertEqual(age, 20)

    def test_exactly_twenty_is_underage(self):
        _, age = parse_dob_and_age("12/15/2006", date(2026, 12, 15))
        self.assertEqual(age, 20)

    def test_future_date_is_rejected(self):
        with self.assertRaises(ValueError):
            parse_dob_and_age("12/16/2026", date(2026, 12, 15))

    def test_non_us_format_is_rejected(self):
        for value in ("2000-12-15", "12-15-2000", "1/2/2000", "not-a-date"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    parse_dob_and_age(value, date(2026, 12, 15))

    def test_invalid_calendar_date_is_rejected(self):
        with self.assertRaises(ValueError):
            parse_dob_and_age("02/29/2001", date(2026, 12, 15))


if __name__ == "__main__":
    unittest.main()


class SavedSessionEligibilityTests(unittest.TestCase):
    def test_current_format_and_exactly_21_are_accepted(self):
        self.assertTrue(session_dob_is_eligible("12/16/2005", date(2026, 12, 16)))

    def test_under_21_saved_session_is_rejected(self):
        self.assertFalse(session_dob_is_eligible("12/17/2005", date(2026, 12, 16)))

    def test_legacy_iso_session_is_rejected_and_must_restart(self):
        self.assertFalse(session_dob_is_eligible("2000-01-01", date(2026, 12, 16)))

    def test_missing_or_malformed_saved_dob_is_rejected(self):
        for value in (None, "", "not-a-date", "02/29/2001"):
            with self.subTest(value=value):
                self.assertFalse(session_dob_is_eligible(value, date(2026, 12, 16)))
