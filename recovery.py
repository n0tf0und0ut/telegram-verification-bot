"""Persist the request, never a prior authorization decision."""

import logging
from datetime import datetime, timedelta, timezone

from telegram.error import Forbidden, RetryAfter, TelegramError

from admission import join_request_decision

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 6


def enqueue(db, uid, stamp):
    db.execute(
        """INSERT INTO join_tasks(user_id,stamp,attempts,due) VALUES(?,?,0,'')
        ON CONFLICT(user_id) DO UPDATE SET stamp=excluded.stamp,attempts=0,due=''
        WHERE join_tasks.stamp < excluded.stamp""",
        (uid, stamp),
    )
    db.commit()


async def deliver(db, bot, channel, uid, get_status):
    """Caller serializes this with moderation changes, including on retries."""
    row = db.execute("SELECT * FROM join_tasks WHERE user_id=?", (uid,)).fetchone()
    now = datetime.now(timezone.utc)
    if not row or row["attempts"] >= MAX_ATTEMPTS or row["due"] > now.isoformat():
        return
    method = (
        bot.approve_chat_join_request
        if join_request_decision(get_status(uid)) == "approve"
        else bot.decline_chat_join_request
    )
    try:
        await method(channel, uid)
    except TelegramError as exc:
        attempts = MAX_ATTEMPTS if isinstance(exc, Forbidden) else row["attempts"] + 1
        delay = 30 * 2 ** (attempts - 1)
        if isinstance(exc, RetryAfter):
            wait = exc.retry_after
            delay = max(
                delay, wait.total_seconds() if isinstance(wait, timedelta) else wait
            )
        db.execute(
            "UPDATE join_tasks SET attempts=?,due=? WHERE user_id=? AND stamp=?",
            (attempts, (now + timedelta(seconds=delay)).isoformat(), uid, row["stamp"]),
        )
        log.warning("Join decision deferred (%s)", type(exc).__name__)
    else:
        db.execute(
            "DELETE FROM join_tasks WHERE user_id=? AND stamp=?", (uid, row["stamp"])
        )
    db.commit()


async def sweep(jobs):
    failures = []
    for name, operation in jobs:
        try:
            await operation()
        except Exception:
            log.exception("Maintenance failed: %s", name)
            failures.append(name)
    return failures
