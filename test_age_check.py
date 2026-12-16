import unittest
from datetime import date

from age_check import parse_dob_and_age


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
