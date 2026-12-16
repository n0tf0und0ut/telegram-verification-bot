import unittest
from datetime import date

from age_check import parse_dob_and_age


class AgeCheckTests(unittest.TestCase):
    def test_exactly_eighteen_is_eligible(self):
        dob, age = parse_dob_and_age("2008-12-15", date(2026, 12, 15))
        self.assertEqual(dob, date(2008, 12, 15))
        self.assertEqual(age, 18)

    def test_day_before_eighteenth_birthday_is_underage(self):
        _, age = parse_dob_and_age("2008-12-16", date(2026, 12, 15))
        self.assertEqual(age, 17)

    def test_future_date_is_rejected(self):
        with self.assertRaises(ValueError):
            parse_dob_and_age("2026-12-16", date(2026, 12, 15))

    def test_non_iso_format_is_rejected(self):
        for value in ("12/15/2000", "2000-1-01", "not-a-date"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    parse_dob_and_age(value, date(2026, 12, 15))

    def test_invalid_calendar_date_is_rejected(self):
        with self.assertRaises(ValueError):
            parse_dob_and_age("2001-02-29", date(2026, 12, 15))


if __name__ == "__main__":
    unittest.main()
