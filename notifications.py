"""Notifications handlers. The entry point supplies the shared bot runtime."""
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import Forbidden

from database import db


def is_permanent_status_notice_delivery_error(runtime, exc):
    """Return true for Telegram rejections that cannot succeed without user action."""
    message = str(exc).strip().lower()
    return (
        isinstance(exc, Forbidden)
        or message.startswith("forbidden")
        or "bot can't initiate conversation with a user" in message
        or "bot was blocked by the user" in message
        or "user is deactivated" in message
        or "chat not found" in message
        or "bot can't send messages to bots" in message
    )


def queue_user_status_notice(runtime, uid, status):
    """Queue within the caller's status-transition transaction; never commit here."""
    db.execute(
        "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO NOTHING",
        (f"user_status_notice:{uid}:{status}", "pending"),
    )


async def deliver_user_status_notice(runtime, uid, status):
    """Use the canonical applicant dashboard as the ban/reinstatement notification."""
    notice_key = f"user_status_notice:{uid}:{status}"
    if status == "banned" and runtime.get_status(uid) != "banned":
        db.execute("DELETE FROM settings WHERE key=?", (notice_key,))
        db.commit()
        return False
    if status == "reinstated" and runtime.get_status(uid) != "new":
        db.execute("DELETE FROM settings WHERE key=?", (notice_key,))
        db.commit()
        return False
    if status == "banned":
        html = (
            "<h2>ACCOUNT BANNED</h2>"
            "<p>Your account has been permanently banned. You cannot submit a verification application or request access.</p>"
        )
        markup = None
    elif status == "reinstated":
        html = (
            "<h2>ACCOUNT REINSTATED</h2>"
            "<p>Your ban has been lifted. You may now start a new verification application.</p>"
        )
        markup = InlineKeyboardMarkup([[
            InlineKeyboardButton("Start verification", callback_data="user:start")
        ]])
    else:
        raise ValueError("Unsupported applicant status notification.")

    if runtime.get_setting(notice_key) in ("sent", "sending"):
        return False
    runtime.set_setting(notice_key, "sending")
    try:
        await runtime.replace_user_dashboard(uid, uid, html, markup)
    except Exception as exc:
        # Telegram's explicit API rejection is retryable. A network timeout while
        # sendMessage is in flight is ambiguous, so keep 'sending' and avoid a
        # duplicate notification that Telegram may already have delivered.
        if "STATUS_NOTICE_DELIVERY_AMBIGUOUS" in str(exc):
            # Telegram may have accepted the message; retrying could duplicate it.
            pass
        elif runtime.is_permanent_status_notice_delivery_error(exc):
            # A 403 / nonexistent private chat cannot be fixed by a timer. Keep
            # a terminal state until the user opens the bot; /start then renders
            # the current account state directly in the canonical dashboard.
            runtime.set_setting(notice_key, "undeliverable")
        else:
            runtime.set_setting(notice_key, "pending")
        runtime.log.warning("Could not deliver %s notice to user %s: %s", status, uid, type(exc).__name__)
        return False
    runtime.set_setting(notice_key, "sent")
    return True


async def retry_pending_user_status_notices(runtime, ):
    rows = db.execute(
        "SELECT key FROM settings WHERE key LIKE ? AND value=?",
        ("user_status_notice:%", "pending"),
    ).fetchall()
    for row in rows:
        parts = row["key"].split(":")
        if len(parts) != 3:
            continue
        try:
            uid = int(parts[1])
        except ValueError:
            continue
        # Serialize retries with ban/unban transitions so an old pending notice
        # cannot race a newer account state and deliver contradictory text.
        async with runtime.account_action_lock():
            await runtime.deliver_user_status_notice(uid, parts[2])
