"""Invitations handlers. The entry point supplies the shared bot runtime."""
from datetime import datetime, timezone
from html import escape

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError

from config import ADMIN_ID, CHANNEL_ID
from database import db


async def send_approval_notification(runtime, uid, force=False):
    """Replace the pending status message with one private approval DM and access button."""
    row = db.execute(
        "SELECT invite_link,expires_at,notification_status FROM invite_links WHERE user_id=?",
        (uid,),
    ).fetchone()
    if not row:
        return "no_invitation"
    state = row["notification_status"]
    if state == "sent" and not force:
        return "already_sent"
    if state == "sending" and not force:
        return "in_progress"
    if state == "failed" and not force:
        return "failed"
    if runtime.get_status(uid) != "approved":
        return "not_approved"
    try:
        expires_at = datetime.fromisoformat(row["expires_at"])
    except (TypeError, ValueError):
        return "invalid_invitation"
    if expires_at <= datetime.now(timezone.utc):
        return "expired_invitation"

    db.execute(
        "UPDATE invite_links SET notification_status='sending',updated_at=? WHERE user_id=?",
        (runtime.now(), uid),
    )
    db.commit()

    home_key = f"ui_message:{uid}:home"
    previous_message_id = runtime.get_setting(home_key)
    if previous_message_id:
        try:
            previous_id = int(previous_message_id)
        except (TypeError, ValueError):
            runtime.log.warning("Invalid prior applicant home-message reference for %s", uid)
            previous_id = None
        if previous_id is not None:
            try:
                await runtime.disable_message_keyboard(uid, previous_id)
            except TelegramError as exc:
                db.execute(
                    "UPDATE deletion_tasks SET reason='approved_status_replaced',next_attempt_at=? "
                    "WHERE chat_id=? AND message_id=?",
                    (runtime.now(), uid, previous_id),
                )
                db.commit()
                runtime.enqueue_deletion(uid, previous_id, "approved_status_replaced")
                db.execute(
                    "UPDATE invite_links SET notification_status='failed',updated_at=? WHERE user_id=?",
                    (runtime.now(), uid),
                )
                db.commit()
                runtime.audit(ADMIN_ID, uid, "approval_notification_failed", "previous_message_keyboard_cleanup_failed")
                runtime.log.warning("Could not disable previous status message for applicant %s: %s", uid, type(exc).__name__)
                return "failed"
            try:
                await runtime.delete_message_api_tracked(uid, previous_id, "approved_status_replaced")
            except TelegramError as exc:
                db.execute(
                    "UPDATE invite_links SET notification_status='failed',updated_at=? WHERE user_id=?",
                    (runtime.now(), uid),
                )
                db.commit()
                runtime.audit(ADMIN_ID, uid, "approval_notification_failed", "previous_message_deletion_failed")
                runtime.log.warning("Could not remove previous status message for applicant %s: %s", uid, type(exc).__name__)
                return "failed"
        db.execute("DELETE FROM settings WHERE key=?", (home_key,))
        db.commit()

    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("REQUEST CHANNEL ACCESS", url=row["invite_link"])
    ]])
    try:
        message = await runtime.send_ui_message(
            uid,
            "<h2>VERIFICATION APPROVED</h2>"
            "<p>Your verification has been approved.</p>"
            "<p>You are now authorized to request access to the channel. "
            "Use the private invitation below to submit your access request.</p>"
            "<footer>This private invitation expires in 24 hours.</footer>",
            reply_markup=markup,
        )
        runtime.set_setting(home_key, message["message_id"])
    except TelegramError as exc:
        db.execute(
            "UPDATE invite_links SET notification_status='failed',updated_at=? WHERE user_id=?",
            (runtime.now(), uid),
        )
        db.commit()
        runtime.audit(ADMIN_ID, uid, "approval_notification_failed", type(exc).__name__)
        runtime.log.warning("Approval notification failed for applicant %s (%s)", uid, type(exc).__name__)
        return "failed"
    db.execute(
        "UPDATE invite_links SET notification_status='sent',updated_at=? WHERE user_id=?",
        (runtime.now(), uid),
    )
    db.commit()
    runtime.audit(ADMIN_ID, uid, "approval_notification_sent")
    return "sent"


async def send_invitation(runtime, context, uid, force=False):
    # One polling process per token is required; this lock serializes invitation
    # creation/delivery with revocation and join-request admission.
    async with runtime.account_action_lock():
        return await runtime._send_invitation_locked(context, uid, force=force)


async def _send_invitation_locked(runtime, context, uid, force=False):
    if runtime.get_status(uid) != "approved":
        raise ValueError("Only approved accounts can receive invitations.")
    existing = db.execute(
        "SELECT delivery_status FROM invite_links WHERE user_id=?", (uid,)
    ).fetchone()
    if existing:
        delivery_status = existing["delivery_status"]
        if delivery_status == "sending" and not force:
            return "in_progress"
        if delivery_status == "sent" and not force:
            return "already_sent"
        if delivery_status == "manual" and not force:
            return "manual"
        if delivery_status == "failed" and not force:
            return "delivery_failed"
    try:
        link = await runtime.invitation_for(context, uid)
    except TelegramError as exc:
        runtime.log.exception("Could not create invitation for approved account %s", uid)
        try:
            await runtime.send_ui_message(ADMIN_ID,
                f"<h3>INVITATION CREATION FAILED</h3><p>{runtime.member_label(uid)}</p><footer>Fix community invite permissions, then use Resend invitation.</footer>")
        except TelegramError:
            runtime.log.exception("Could not alert administrator about invite creation failure")
        runtime.audit(ADMIN_ID, uid, "invitation_creation_failed", str(exc)[:500])
        return "creation_failed"
    # Invitation creation is an external side effect. Re-check authorization
    # after it completes so a concurrent revocation cannot result in delivery
    # of a still-active join-request link.
    if runtime.get_status(uid) != "approved":
        invite = db.execute(
            "SELECT invite_link FROM invite_links WHERE user_id=?", (uid,)
        ).fetchone()
        if invite and invite["invite_link"] == link:
            try:
                await context.bot.revoke_chat_invite_link(CHANNEL_ID, link)
            except TelegramError:
                runtime.log.exception("Could not revoke invitation created during concurrent revocation for %s", uid)
            else:
                db.execute("DELETE FROM invite_links WHERE user_id=?", (uid,))
                db.commit()
        return "revoked"
    db.execute(
        "UPDATE invite_links SET delivery_status='sending',updated_at=? WHERE user_id=?",
        (runtime.now(), uid),
    )
    db.commit()
    notification = await runtime.send_approval_notification(uid, force=force)
    if notification == "sent":
        db.execute(
            "UPDATE invite_links SET delivery_status='sent',updated_at=? WHERE user_id=?",
            (runtime.now(), uid),
        )
        db.commit()
        runtime.audit(ADMIN_ID, uid, "invitation_published", "approval_dm_with_access_request_button")
        return "sent"

    db.execute(
        "UPDATE invite_links SET delivery_status='failed',updated_at=? WHERE user_id=?",
        (runtime.now(), uid),
    )
    db.commit()
    try:
        await runtime.send_ui_message(
            ADMIN_ID,
            f"<h3>INVITATION DELIVERY FAILED</h3><p>{runtime.member_label(uid)}</p>"
            f"<p><a href=\"{escape(link, quote=True)}\">Open invitation link</a></p>"
            "<footer>The private invitation expires in 24 hours. Use Resend invitation after resolving delivery.</footer>",
        )
    except TelegramError:
        runtime.log.exception("Could not deliver invitation fallback to administrator")
    runtime.audit(ADMIN_ID, uid, "invitation_delivery_failed", notification)
    return f"notification_{notification}"
