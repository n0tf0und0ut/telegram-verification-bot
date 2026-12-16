from datetime import date


def parse_dob_and_age(raw: str, today: date) -> tuple[date, int]:
    """Parse strict YYYY-MM-DD input and return the date plus completed age."""
    dob = date.fromisoformat(raw)
    if dob.isoformat() != raw or dob > today:
        raise ValueError("Date must be a valid YYYY-MM-DD value that is not in the future.")
    age = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
    return dob, age
