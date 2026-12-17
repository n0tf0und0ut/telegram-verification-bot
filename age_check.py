from datetime import date, datetime
from zoneinfo import ZoneInfo


DEFAULT_COMMUNITY_TIMEZONE = "America/New_York"


def community_today(timezone_name: str = DEFAULT_COMMUNITY_TIMEZONE, now: datetime | None = None) -> date:
    """Return the calendar date in the community timezone, not UTC."""
    zone = ZoneInfo(timezone_name)
    instant = now.astimezone(zone) if now is not None else datetime.now(zone)
    return instant.date()


def parse_dob_and_age(raw: str, today: date) -> tuple[date, int]:
    """Parse a US-style MM/DD/YYYY date and return it with completed age."""
    try:
        dob = datetime.strptime(raw, "%m/%d/%Y").date()
    except (TypeError, ValueError) as exc:
        raise ValueError("Date must use MM/DD/YYYY, for example 04/23/2000.") from exc
    if dob.strftime("%m/%d/%Y") != raw or dob > today:
        raise ValueError("Date must be a valid MM/DD/YYYY value that is not in the future.")
    age = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
    return dob, age


def session_dob_is_eligible(raw: str | None, today: date) -> bool:
    """Return whether a saved session DOB is valid under the current 21+ rule."""
    if not raw:
        return False
    try:
        _, age = parse_dob_and_age(raw, today)
    except (TypeError, ValueError):
        return False
    return age >= 21
