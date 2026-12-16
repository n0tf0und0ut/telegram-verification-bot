import json
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatJoinRequestHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from age_check import parse_dob_and_age
from admission import join_request_decision

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
CHANNEL_ID = int(os.environ["CHANNEL_ID"])
DB_PATH = os.environ.get("DB_PATH", "verification.sqlite3")

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.execute("""CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'new',
    dob TEXT,
    updated_at TEXT NOT NULL,
    review_message_ids TEXT,
    keep_review INTEGER NOT NULL DEFAULT 0
)""")
columns = {r[1] for r in db.execute("PRAGMA table_info(users)")}
if "review_message_ids" not in columns:
    db.execute("ALTER TABLE users ADD COLUMN review_message_ids TEXT")
if "keep_review" not in columns:
    db.execute("ALTER TABLE users ADD COLUMN keep_review INTEGER NOT NULL DEFAULT 0")
# Remove DOB values persisted by earlier versions. New DOB values are not stored in SQLite.
db.execute("UPDATE users SET dob=NULL")
db.commit()


def set_user(uid, status, review_ids=None):
    db.execute("""INSERT INTO users(user_id,status,dob,updated_at,review_message_ids)
        VALUES(?,?,NULL,?,?) ON CONFLICT(user_id) DO UPDATE SET
        status=excluded.status,dob=NULL,updated_at=excluded.updated_at,
        review_message_ids=excluded.review_message_ids""",
        (uid, status, datetime.now(timezone.utc).isoformat(), json.dumps(review_ids or [])))
    db.commit()


def get_user(uid):
    return db.execute("SELECT status,review_message_ids,keep_review FROM users WHERE user_id=?", (uid,)).fetchone()


def set_keep_review(uid, keep):
    db.execute("UPDATE users SET keep_review=?,updated_at=? WHERE user_id=?",
               (1 if keep else 0, datetime.now(timezone.utc).isoformat(), uid))
    db.commit()


def get_status(uid):
    row = get_user(uid)
    return row[0] if row else "new"


def is_admin(uid):
    return uid == ADMIN_ID


async def delete_review_messages(context, uid):
    row = get_user(uid)
    if not row or not row[1]:
        return
    try:
        ids = json.loads(row[1])
    except (TypeError, json.JSONDecodeError):
        ids = []
    for mid in ids:
        try:
            await context.bot.delete_message(ADMIN_ID, mid)
        except Exception:
            log.warning("Could not delete admin review message %s for applicant %s", mid, uid)


async def try_delete_applicant_message(message, uid):
    try:
        await message.delete()
    except Exception:
        log.warning("Could not delete applicant message %s for user %s", message.message_id, uid)


def consent_markup(uid):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("Continue", callback_data=f"consent:yes:{uid}"),
        InlineKeyboardButton("Cancel", callback_data=f"consent:no:{uid}")
    ]])


async def make_request_link(context, expires_hours=24):
    """Create a join-request link; admission is authorized against the applicant's Telegram ID."""
    kwargs = {"chat_id": CHANNEL_ID, "creates_join_request": True}
    if expires_hours is not None:
        kwargs["expire_date"] = datetime.now(timezone.utc) + timedelta(hours=expires_hours)
    return await context.bot.create_chat_invite_link(**kwargs)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        await update.effective_message.reply_text("Open a private chat with me to complete verification.")
        return
    uid = update.effective_user.id
    status = get_status(uid)
    if status == "approved":
        await update.message.reply_text("Your verification is approved. Use /access to receive your community invitation.")
        return
    if status == "pending":
        await update.message.reply_text("Your application is already submitted and awaiting review.")
        return
    if status == "rejected":
        await update.message.reply_text("Your application was not approved. Contact the channel administrator.")
        return
    if status == "revoked":
        await update.message.reply_text("Your access authorization has been revoked. Contact the channel administrator.")
        return
    context.user_data.clear()
    context.user_data["stage"] = "consent"
    await update.message.reply_text(
        "AGE VERIFICATION · 18+\n\n"
        "Access to this channel is restricted to adults.\n\n"
        "You’ll need to submit:\n\n"
        "1. Your date of birth.\n"
        "2. A photo of your driver’s license.\n"
        "3. A selfie.\n\n"
        "Your submission will be sent to the channel administrator for manual review.\n\n"
        "Privacy: Your information may be viewed or saved by the administrator. "
        "Telegram bot chats are not end-to-end encrypted.\n\n"
        "Continue only if you consent to submitting these materials.",
        reply_markup=consent_markup(uid))


async def consent_action(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    parts = q.data.split(":")
    if len(parts) != 3 or int(parts[2]) != q.from_user.id:
        await q.answer("This confirmation is not for your account.", show_alert=True)
        return
    await q.answer()
    if parts[1] == "no":
        context.user_data.clear()
        await q.edit_message_text("Verification cancelled. Nothing was submitted.")
        return
    if context.user_data.get("stage") != "consent":
        await q.edit_message_text("This session expired. Send /start to begin again.")
        return
    context.user_data["stage"] = "dob"
    await q.edit_message_text(
        "STEP 1 OF 3 · DATE OF BIRTH\n\n"
        "Enter your date of birth as YYYY-MM-DD (example: 2000-04-23).\n"
        "It is used to check the 18+ requirement and included in the administrator's review "
        "message. It is not stored in the bot database.\n\nSend /cancel to stop.")


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("Verification cancelled. No application was submitted. Use /start to begin again.")


async def delete_me(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    status = get_status(uid)
    await delete_review_messages(context, uid)
    set_user(uid, status if status in ("approved", "rejected", "revoked") else "new")
    context.user_data.clear()
    await update.message.reply_text(
        "The bot has attempted to delete administrator review messages and cleared bot-held "
        "application data. Your approved/rejected status is unchanged. Telegram or the "
        "administrator may retain copies outside the bot's control.")


async def access(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if get_status(uid) != "approved":
        await update.message.reply_text("You must be approved before requesting access.")
        return
    try:
        link = await make_request_link(context, expires_hours=24)
        await update.message.reply_text(
            "Your community invitation (valid for 24 hours):\n" + link.invite_link +
            "\n\nOnly your approved Telegram account will be admitted.")
    except Exception:
        log.exception("Could not create invite link for applicant %s", uid)
        await update.message.reply_text("I couldn't create an invitation. Contact the administrator.")


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_admin(update.effective_user.id):
        return
    if context.user_data.get("stage") != "dob":
        await update.message.reply_text("Use /start to begin verification or /cancel to stop.")
        return
    raw = update.message.text.strip()
    await try_delete_applicant_message(update.message, update.effective_user.id)
    try:
        dob, age = parse_dob_and_age(raw, datetime.now(timezone.utc).date())
    except ValueError:
        await update.message.reply_text("Enter a valid date as YYYY-MM-DD (example: 2000-04-23).")
        return
    if age < 18:
        context.user_data.clear()
        set_user(update.effective_user.id, "rejected")
        await update.message.reply_text("You do not meet the 18+ requirement. This application cannot continue.")
        return
    context.user_data["dob"] = raw
    context.user_data["stage"] = "license"
    await update.message.reply_text(
        "STEP 2 OF 3 · DRIVER'S LICENSE\n\n"
        "Send a clear photo of the FRONT of your driver's license. Make sure the date of "
        "birth and ID photo are readable. Do not send the back of the card.\n\nSend /cancel to stop.")


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    stage = context.user_data.get("stage")
    if stage == "license":
        context.user_data["license_file_id"] = update.message.photo[-1].file_id
        await try_delete_applicant_message(update.message, uid)
        context.user_data["stage"] = "selfie"
        await update.message.reply_text(
            "STEP 3 OF 3 · SELFIE\n\nSend a clear, recent selfie with your face fully visible. "
            "Do not use filters or sunglasses. Your application is not submitted until you send it.\n\n"
            "Send /cancel to stop.")
        return
    if stage != "selfie":
        await update.message.reply_text("Use /start to begin verification or /cancel to stop.")
        return
    selfie_file_id = update.message.photo[-1].file_id
    await try_delete_applicant_message(update.message, uid)
    dob = context.user_data.get("dob")
    license_id = context.user_data.get("license_file_id")
    if not dob or not license_id:
        context.user_data.clear()
        await update.message.reply_text("Your session is incomplete. Send /start to begin again.")
        return

    user = update.effective_user
    username = "@" + user.username if user.username else "(no username)"
    review_ids = []
    try:
        m = await context.bot.send_message(
            ADMIN_ID,
            "NEW 18+ VERIFICATION\n\n"
            f"Name: {user.full_name}\nUsername: {username}\nTelegram ID: {uid}\n"
            f"Date of birth entered: {dob}\n\n"
            "Manually compare the date of birth and photos. This bot does not verify document authenticity.")
        review_ids.append(m.message_id)
        m = await context.bot.send_photo(ADMIN_ID, license_id, caption=f"LICENSE FRONT · Applicant {uid}")
        review_ids.append(m.message_id)
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("Approve", callback_data=f"approve:{uid}"),
            InlineKeyboardButton("Reject", callback_data=f"reject:{uid}")
        ], [InlineKeyboardButton("Keep review messages", callback_data=f"retain:{uid}")]])
        m = await context.bot.send_photo(
            ADMIN_ID, selfie_file_id,
            caption=f"SELFIE · Applicant {uid}", reply_markup=keyboard)
        review_ids.append(m.message_id)
        set_user(uid, "pending", review_ids)
        set_keep_review(uid, False)
        context.user_data.clear()
        await update.message.reply_text(
            "APPLICATION SUBMITTED\n\nYour information has been sent to the channel administrator "
            "for manual review. Your status is pending. You will receive a message when a decision "
            "is made. Review is manual; the bot does not authenticate documents or perform liveness checks.\n\n"
            "Use /delete_me to withdraw your pending application and request deletion.")
    except Exception:
        log.exception("Admin notification failed for applicant %s", uid)
        for mid in review_ids:
            try:
                await context.bot.delete_message(ADMIN_ID, mid)
            except Exception:
                log.warning("Could not clean up partial review message %s", mid)
        await update.message.reply_text("Submission failed. It was not recorded as pending. Try again later.")


async def admin_actions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_admin(q.from_user.id):
        await q.answer("Not authorized.", show_alert=True)
        return
    action, uid_text = q.data.split(":", 1)
    uid = int(uid_text)
    if action == "retain":
        row = get_user(uid)
        if not row or row[0] != "pending":
            await q.answer("This application is no longer pending.", show_alert=True)
            return
        keep = not bool(row[2])
        set_keep_review(uid, keep)
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("Approve", callback_data=f"approve:{uid}"),
            InlineKeyboardButton("Reject", callback_data=f"reject:{uid}")
        ], [InlineKeyboardButton("Keep review messages: ON" if keep else "Keep review messages: OFF",
                                 callback_data=f"retain:{uid}")]])
        try:
            await q.edit_message_reply_markup(reply_markup=keyboard)
        except Exception:
            log.exception("Could not update retention control for applicant %s", uid)
        await q.answer("Review messages will be kept after the decision." if keep else "Review messages will be deleted after the decision.")
        return
    if get_status(uid) != "pending":
        await q.answer("This application is no longer pending.", show_alert=True)
        return
    status = "approved" if action == "approve" else "rejected"
    row = get_user(uid)
    keep_review = bool(row[2]) if row else False
    review_ids = json.loads(row[1] or "[]") if row and row[1] else []
    if not keep_review:
        await delete_review_messages(context, uid)
        review_ids = []
    set_user(uid, status, review_ids)
    await q.answer("Approved" if action == "approve" else "Rejected")
    try:
        await q.edit_message_reply_markup(reply_markup=None)
    except Exception:
        log.info("Review keyboard unavailable for applicant %s", uid)
    if status == "approved":
        try:
            link = await make_request_link(context, expires_hours=24)
            await context.bot.send_message(
                uid,
                "VERIFICATION APPROVED\n\n"
                "Your application has been approved. Use this invitation to request entry to The Bus Stop "
                "within 24 hours:\n" + link.invite_link +
                "\n\nAdmission is checked against your Telegram account; forwarding the link will not authorize another account.")
        except Exception:
            log.exception("Could not deliver approved invitation to applicant %s", uid)
            try:
                await context.bot.send_message(
                    ADMIN_ID,
                    f"Applicant {uid} was approved, but I could not deliver the invitation. "
                    "They must start the bot before I can message them; use /access after they do.")
            except Exception:
                log.exception("Could not alert administrator about failed invite delivery")
    else:
        try:
            await context.bot.send_message(uid, "VERIFICATION NOT APPROVED\n\nContact the channel administrator if you believe this is an error.")
        except Exception:
            log.exception("Could not notify applicant %s", uid)


async def handle_join_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    request = update.chat_join_request
    if request.chat.id != CHANNEL_ID:
        return
    uid = request.from_user.id
    status = get_status(uid)
    decision = join_request_decision(status)
    try:
        if decision == "approve":
            await context.bot.approve_chat_join_request(chat_id=CHANNEL_ID, user_id=uid)
            log.info("Approved community join request for authorized user %s", uid)
        else:
            await context.bot.decline_chat_join_request(chat_id=CHANNEL_ID, user_id=uid)
            log.warning("Declined community join request for unauthorized user %s (status=%s)", uid, status)
    except Exception:
        log.exception("Could not process community join request for user %s", uid)


async def allow_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    if len(context.args) != 1 or not context.args[0].isdigit():
        await update.message.reply_text("Usage: /allow TELEGRAM_USER_ID")
        return
    uid = int(context.args[0])
    set_user(uid, "approved")
    await update.message.reply_text(
        f"Telegram account {uid} is now authorized. They can use the community entry-request link. "
        "They do not need to start or interact with this bot.")


async def revoke_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    if len(context.args) != 1 or not context.args[0].isdigit():
        await update.message.reply_text("Usage: /revoke TELEGRAM_USER_ID")
        return
    uid = int(context.args[0])
    set_user(uid, "revoked")
    try:
        await context.bot.ban_chat_member(chat_id=CHANNEL_ID, user_id=uid)
        await context.bot.unban_chat_member(chat_id=CHANNEL_ID, user_id=uid, only_if_banned=True)
        detail = " They have also been removed from the community if they were a member."
    except Exception:
        log.exception("Could not remove revoked user %s from the channel", uid)
        detail = " Their future join requests will be declined; I could not confirm removal from the channel."
    await update.message.reply_text(f"Authorization revoked for {uid}.{detail}")


async def entry_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    try:
        link = await make_request_link(context, expires_hours=None)
        await update.message.reply_text(
            "COMMUNITY ENTRY-REQUEST LINK\n\n" + link.invite_link +
            "\n\nYou can pin this in the verification channel or share it directly. "
            "The bot admits only Telegram accounts already marked approved; everyone else is declined.")
    except Exception:
        log.exception("Could not create community entry-request link")
        await update.message.reply_text("Could not create the entry link. Check the bot's channel permissions.")


async def pending(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    rows = db.execute("SELECT user_id,updated_at FROM users WHERE status='pending' ORDER BY updated_at").fetchall()
    body = "\n".join(f"{uid} — {stamp}" for uid, stamp in rows) if rows else "None"
    await update.message.reply_text("PENDING APPLICATIONS\n\n" + body)


async def purge(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    if len(context.args) != 1 or not context.args[0].isdigit():
        await update.message.reply_text("Usage: /purge TELEGRAM_USER_ID")
        return
    uid = int(context.args[0])
    row = get_user(uid)
    if not row:
        await update.message.reply_text("No application record found for that user ID.")
        return
    await delete_review_messages(context, uid)
    set_user(uid, row[0])
    await update.message.reply_text(f"Attempted to delete retained review messages for applicant {uid}.")


async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    rows = db.execute("SELECT status,COUNT(*) FROM users GROUP BY status").fetchall()
    body = "\n".join(f"{status}: {count}" for status, count in rows) if rows else "No applications yet."
    await update.message.reply_text("VERIFICATION COUNTS\n\n" + body)


def main():
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("delete_me", delete_me))
    app.add_handler(CommandHandler("access", access))
    app.add_handler(CommandHandler("allow", allow_user))
    app.add_handler(CommandHandler("revoke", revoke_user))
    app.add_handler(CommandHandler("entry_link", entry_link))
    app.add_handler(CommandHandler("pending", pending))
    app.add_handler(CommandHandler("stats", stats))
    app.add_handler(CommandHandler("purge", purge))
    app.add_handler(CallbackQueryHandler(consent_action, pattern=r"^consent:"))
    app.add_handler(CallbackQueryHandler(admin_actions, pattern=r"^(approve|reject|retain):"))
    app.add_handler(ChatJoinRequestHandler(handle_join_request))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
