import json
import logging
import os
import sqlite3
from datetime import date, datetime, timedelta, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters
from age_check import parse_dob_and_age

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
# Remove DOB values persisted by earlier versions. New submissions are not stored in SQLite.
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
        # Best effort only: Telegram may reject deletion or the message may be too old.
        log.warning("Could not delete applicant message %s for user %s", message.message_id, uid)


def consent_markup(uid):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("I agree — continue", callback_data=f"consent:yes:{uid}"),
        InlineKeyboardButton("Cancel", callback_data=f"consent:no:{uid}")
    ]])


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        await update.effective_message.reply_text("Open a private chat with me to complete verification.")
        return
    uid = update.effective_user.id
    status = get_status(uid)
    if status == "approved":
        await update.message.reply_text("Your verification is approved. Use /access for a channel invitation.")
        return
    if status == "pending":
        await update.message.reply_text("Your application is already submitted and awaiting review.")
        return
    if status == "rejected":
        await update.message.reply_text("Your application was not approved. Contact the channel administrator.")
        return
    context.user_data.clear()
    await update.message.reply_text(
        "18+ CHANNEL VERIFICATION\\n\\n"
        "You must be at least 18 years old to request access. "
        "Press the button below to review the requirements and begin.",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("Start Verification", callback_data=f"begin:{uid}")
        ]])
    )


async def begin_verification(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if str(q.from_user.id) != q.data.split(":", 1)[1]:
        await q.answer("This button is not for your account.", show_alert=True)
        return
    uid = q.from_user.id
    status = get_status(uid)
    if status != "new":
        await q.answer()
        await q.edit_message_text(
            "Your verification is already " + ("approved." if status == "approved" else
            "awaiting review." if status == "pending" else "not approved.")
        )
        return
    await q.answer()
    context.user_data.clear()
    context.user_data["stage"] = "consent"
    await q.edit_message_text(
        "AGE VERIFICATION · 18+\\n\\n"
        "To request access, you must be at least 18.\\n\\n"
        "WHAT YOU WILL SUBMIT\\n"
        "1. Your date of birth.\\n"
        "2. A photo of the front of your driver's license.\\n"
        "3. A selfie showing your face.\\n\\n"
        "HOW REVIEW WORKS\\n"
        "Your date of birth and images will be sent to the channel administrator's private "
        "Telegram chat for manual review. The administrator will compare your date of birth "
        "with your ID and check that the selfie matches the ID photo. This bot does not "
        "authenticate documents or perform liveness checks.\\n\\n"
        "PRIVACY\\n"
        "Telegram bot chats are not end-to-end encrypted. The administrator can view or save "
        "what you submit. The bot attempts to delete review messages after a decision, but "
        "Telegram may retain copies outside the bot's control. Use /delete_me to withdraw a "
        "pending application and request deletion of review messages.\\n\\n"
        "The bot also attempts to delete your submitted messages from this chat after processing, "
        "but Telegram may refuse. Continue only if you consent to sharing these materials with the "
        "channel administrator. You can use /cancel before submission.",
        reply_markup=consent_markup(uid)
    )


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
    set_user(uid, status if status in ("approved", "rejected") else "new")
    context.user_data.clear()
    await update.message.reply_text(
        "The bot has attempted to delete administrator review messages and cleared bot-held "
        "application data. Your approved/rejected status is unchanged. Telegram or the "
        "administrator may retain copies outside the bot's control.")


async def access(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if get_status(update.effective_user.id) != "approved":
        await update.message.reply_text("You must be approved before requesting access.")
        return
    try:
        link = await context.bot.create_chat_invite_link(
            chat_id=CHANNEL_ID, member_limit=1,
            expire_date=datetime.now(timezone.utc) + timedelta(hours=24))
        await update.message.reply_text("Your one-use invitation (expires in 24 hours):\n" + link.invite_link)
    except Exception:
        log.exception("Could not create invite link")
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
        set_keep_review(uid, False)  # New applications default to deletion.
        set_user(uid, "pending", review_ids)
        context.user_data.clear()
        await update.message.reply_text(
            "APPLICATION SUBMITTED\n\nYour information has been sent to the channel administrator "
            "for manual review. Your status is pending. You will receive a message when a decision "
            "is made.\n\nUse /delete_me to withdraw your pending application and request deletion.")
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
    await q.answer("Approved" if action == "approve" else "Rejected")
    # Retention is an explicit administrator choice. Default is deletion.
    row = get_user(uid)
    keep_review = bool(row[2]) if row else False
    if keep_review:
        set_user(uid, status, json.loads(row[1] or "[]"))
    else:
        await delete_review_messages(context, uid)
        set_user(uid, status)
    try:
        await q.edit_message_reply_markup(reply_markup=None)
    except Exception:
        log.info("Review keyboard unavailable for applicant %s", uid)
    try:
        if status == "approved":
            await context.bot.send_message(uid, "VERIFICATION APPROVED\n\nSend /access to receive your one-use channel invitation.")
        else:
            await context.bot.send_message(uid, "VERIFICATION NOT APPROVED\n\nContact the channel administrator if you believe this is an error.")
    except Exception:
        log.exception("Could not notify applicant %s", uid)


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
    app.add_handler(CommandHandler("pending", pending))
    app.add_handler(CommandHandler("stats", stats))
    app.add_handler(CommandHandler("purge", purge))
    app.add_handler(CallbackQueryHandler(begin_verification, pattern=r"^begin:\\d+$"))
    app.add_handler(CallbackQueryHandler(consent_action, pattern=r"^consent:"))
    app.add_handler(CallbackQueryHandler(admin_actions, pattern=r"^(approve|reject|retain):"))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.run_polling()


if __name__ == "__main__":
    main()
