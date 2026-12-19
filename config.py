import os

from age_check import DEFAULT_COMMUNITY_TIMEZONE, community_today

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
CHANNEL_ID = int(os.environ["CHANNEL_ID"])
COMMUNITY_TIMEZONE = os.environ.get("COMMUNITY_TIMEZONE", DEFAULT_COMMUNITY_TIMEZONE)
# Validate the configured IANA zone at startup instead of failing mid-application.
community_today(COMMUNITY_TIMEZONE)


def local_community_date():
    """Use the configured community calendar for age eligibility."""
    return community_today(COMMUNITY_TIMEZONE)
