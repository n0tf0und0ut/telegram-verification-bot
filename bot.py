import json
import logging
import os
import sqlite3
from datetime import date, datetime, timedelta, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application, CallbackQueryHandler, ChatJoinRequestHandler, ChatMemberHandler,
    CommandHandler, ContextTypes, MessageHandler, filters,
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
db.row_factory = sqlite3.Row
db.execute("PRAGMA journal_mode=WAL")
db.execute("PRAGMA foreign_keys=ON")
db.executescript("""
CREATE TABLE IF NOT EXISTS users (
 user_id INTEGER PRIMARY KEY, status TEXT NOT NULL DEFAULT 'new',
 dob TEXT, updated_at TEXT NOT NULL, review_message_ids TEXT,
 keep_review INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL DEFAULT 'application'
);
CREATE TABLE IF NOT EXISTS sessions (
 user_id INTEGER PRIMARY KEY, stage TEXT NOT NULL, payload TEXT NOT NULL DEFAULT '{}',
 updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
""")
cols = {r["name"] for r in db.execute("PRAGMA table_info(users)")}
for name, declaration in (
    ("review_message_ids", "TEXT"),
    ("keep_review", "INTEGER NOT NULL DEFAULT 0"),
    ("source", "TEXT NOT NULL DEFAULT 'application'"),
):
    if name not in cols:
        db.execute(f"ALTER TABLE users ADD COLUMN {name} {declaration}")
# DOB is deliberately never retained. Old values from previous releases are cleared.
db.execute("UPDATE users SET dob=NULL")
db.commit()


def now():
    return datetime.now(timezone.utc).isoformat()


def get_user(uid):
    return db.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()


def get_status(uid):
    row = get_user(uid)
    return row["status"] if row else "new"


def set_user(uid, status, review_ids=None, source=None):
    previous = get_user(uid)
    keep = previous["keep_review"] if previous else 0
    src = source or (previous["source"] if previous else "application")
    ids = json.dumps(review_ids if review_ids is not None else (
        json.loads(previous["review_message_ids"] or "[]") if previous else []
    ))
    db.execute("""
      INSERT INTO users(user_id,status,dob,updated_at,review_message_ids,keep_review,source)
      VALUES(?,?,NULL,?,?,?,?)
      ON CONFLICT(user_id) DO UPDATE SET status=excluded.status,dob=NULL,
      updated_at=excluded.updated_at,review_message_ids=excluded.review_message_ids,
      keep_review=excluded.keep_review,source=excluded.source
    """, (uid, status, now(), ids, keep, src))
    db.commit()


def is_admin(uid):
    return uid == ADMIN_ID


def get_setting(key):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def set_setting(key, value):
    db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, str(value)))
    db.commit()


def get_session(uid):
    row = db.execute("SELECT stage,payload FROM sessions WHERE user_id=?", (uid,)).fetchone()
    if not row:
        return None, {}
    try:
        return row["stage"], json.loads(row["payload"] or "{}")
    except (TypeError, json.JSONDecodeError):
        return row["stage"], {}


def save_session(uid, stage, payload=None):
    db.execute("""
      INSERT INTO sessions(user_id,stage,payload,updated_at) VALUES(?,?,?,?)
      ON CONFLICT(user_id) DO UPDATE SET stage=excluded.stage,
      payload=excluded.payload,updated_at=excluded.updated_at
    """, (uid, stage, json.dumps(payload or {}), now()))
    db.commit()


def clear_session(uid):
    db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
    db.commit()


def main_menu(uid):
    if is_admin(uid):
        return admin_menu()
    status = get_status(uid)
    stage, _ = get_session(uid)
    buttons = []
    if status == "new":
        buttons.append([InlineKeyboardButton(
            "Continue verification" if stage else "Start verification",
            callback_data="user:resume" if stage else "user:start")])
    buttons.append([InlineKeyboardButton("Application status", callback_data="user:status")])
    if status in ("new", "pending"):
        buttons.append([InlineKeyboardButton("Withdraw / delete my application", callback_data="user:delete")])
    return InlineKeyboardMarkup(buttons)


def admin_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Pending applications", callback_data="admin:pending:0")],
        [InlineKeyboardButton("Authorize trusted user", callback_data="admin:allow"),
         InlineKeyboardButton("Revoke access", callback_data="admin:revoke")],
        [InlineKeyboardButton("Approved users", callback_data="admin:approved:0"),
         InlineKeyboardButton("Statistics", callback_data="admin:stats")],
        [InlineKeyboardButton("Verification channel invite", callback_data="admin:verifyinvite")],
    ])


def cancel_button():
    return InlineKeyboardMarkup([[InlineKeyboardButton("Cancel", callback_data="user:cancel")]])


def consent_markup():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("I agree — continue", callback_data="user:consent")],
        [InlineKeyboardButton("Cancel", callback_data="user:cancel")],
    ])


def admin_back():
    return InlineKeyboardMarkup([[InlineKeyboardButton("Back to dashboard", callback_data="admin:home")]])


async def send_home(message, uid, edit=False):
    text = "THE BUS STOP · ADMIN" if is_admin(uid) else "THE BUS STOP · AGE VERIFICATION"
    if edit:
        await message.edit_message_text(text + "\n\nChoose an option.", reply_markup=main_menu(uid))
    else:
        await message.reply_text(text + "\n\nChoose an option.", reply_markup=main_menu(uid))


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        await update.effective_message.reply_text("Open a private chat with the bot.")
        return
    uid = update.effective_user.id
    if is_admin(uid):
        await send_home(update.effective_message, uid)
        return
    status = get_status(uid)
    if status == "pending":
        await update.message.reply_text("Your application is awaiting review.", reply_markup=main_menu(uid))
    elif status == "approved":
        await update.message.reply_text("Your application is approved. Your invitation was sent when the administrator approved it.", reply_markup=main_menu(uid))
    elif status in ("rejected", "revoked"):
        await update.message.reply_text(
            "Your application was not approved." if status == "rejected" else "Your access authorization has been revoked.",
            reply_markup=main_menu(uid))
    else:
        await send_home(update.effective_message, uid)


async def delete_review_messages(context, uid):
    row = get_user(uid)
    if not row:
        return
    try:
        ids = json.loads(row["review_message_ids"] or "[]")
    except (TypeError, json.JSONDecodeError):
        ids = []
    failed = []
    for mid in ids:
        try:
            await context.bot.delete_message(ADMIN_ID, mid)
        except TelegramError:
            failed.append(mid)
            log.warning("Could not delete admin review message %s for applicant %s", mid, uid)
    return failed


async def make_request_link(context, expires_hours=24):
    args = {"chat_id": CHANNEL_ID, "creates_join_request": True}
    if expires_hours:
        args["expire_date"] = datetime.now(timezone.utc) + timedelta(hours=expires_hours)
    return await context.bot.create_chat_invite_link(**args)


async def begin_verification(q, uid):
    if get_status(uid) in ("pending", "approved", "rejected", "revoked"):
        await q.edit_message_text("This account already has a recorded decision.", reply_markup=main_menu(uid))
        return
    clear_session(uid)
    save_session(uid, "consent")
    await q.edit_message_text(
        "AGE VERIFICATION · 18+\n\nTo request access, you must be at least 18.\n\n"
        "You will submit your date of birth, a photo of the FRONT of your driver's license, "
        "and a selfie showing your face.\n\nYour materials go directly to the administrator for manual review. "
        "The bot does not authenticate documents or perform liveness checks. Telegram bot chats are not end-to-end encrypted. "
        "The administrator may view or save submitted materials.\n\nContinue only if you consent.",
        reply_markup=consent_markup())


async def show_pending(q, page=0):
    rows = db.execute(
        "SELECT user_id,updated_at FROM users WHERE status='pending' ORDER BY updated_at LIMIT 8 OFFSET ?",
        (page * 8,)).fetchall()
    buttons = []
    for row in rows:
        buttons.append([InlineKeyboardButton(
            f"Review applicant {row['user_id']}", callback_data=f"admin:applicant:{row['user_id']}")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("Previous", callback_data=f"admin:pending:{page-1}"))
    if len(rows) == 8:
        nav.append(InlineKeyboardButton("Next", callback_data=f"admin:pending:{page+1}"))
    if nav:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton("Dashboard", callback_data="admin:home")])
    body = "\n".join(f"• {r['user_id']} · {r['updated_at'][:16]}" for r in rows) or "No pending applications."
    await q.edit_message_text("PENDING APPLICATIONS\n\n" + body, reply_markup=InlineKeyboardMarkup(buttons))


async def admin_callback(q, context, action, parts):
    uid = q.from_user.id
    if not is_admin(uid):
        await q.answer("Not authorized.", show_alert=True)
        return
    await q.answer()
    if action == "home":
        clear_session(uid)
        await send_home(q, uid, edit=True)
    elif action == "pending":
        await show_pending(q, int(parts[2]))
    elif action == "applicant":
        applicant = int(parts[2])
        row = get_user(applicant)
        if not row or row["status"] != "pending":
            await q.edit_message_text("That application is no longer pending.", reply_markup=admin_back())
            return
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("Approve", callback_data=f"admin:approve:{applicant}"),
             InlineKeyboardButton("Reject", callback_data=f"admin:reject:{applicant}")],
            [InlineKeyboardButton("Back to pending", callback_data="admin:pending:0")],
        ])
        await q.edit_message_text(
            f"APPLICATION · {applicant}\n\nStatus: pending\nSubmitted: {row['updated_at']}\n\n"
            "The date of birth and images were sent to your private review chat. Use the decision buttons below.",
            reply_markup=keyboard)
    elif action in ("approve", "reject"):
        applicant = int(parts[2])
        row = get_user(applicant)
        if not row or row["status"] != "pending":
            await q.edit_message_text("This application has already been decided.", reply_markup=admin_back())
            return
        status = "approved" if action == "approve" else "rejected"
        keep = bool(row["keep_review"])
        if not keep:
            await delete_review_messages(context, applicant)
        set_user(applicant, status, [] if not keep else None)
        await context.bot.send_message(
            ADMIN_ID, f"Applicant {applicant}: {status.upper()}.",
            reply_markup=admin_back())
        try:
            if status == "approved":
                link = await make_request_link(context)
                await context.bot.send_message(
                    applicant,
                    "VERIFICATION APPROVED\n\nYour application is approved. Request entry to The Bus Stop using this invitation within 24 hours:\n"
                    + link.invite_link + "\n\nAdmission is checked against your Telegram account.")
            else:
                await context.bot.send_message(applicant, "Your verification was not approved. Contact the administrator if you believe this is an error.")
        except TelegramError:
            log.exception("Could not notify applicant %s after %s", applicant, status)
            await context.bot.send_message(ADMIN_ID, f"Applicant {applicant} was marked {status}, but I could not deliver their notification/invitation. They may have blocked the bot or Telegram rejected delivery. The approval status is saved; resolve delivery separately.")
    elif action in ("allow", "revoke"):
        save_session(uid, "admin_" + action)
        await q.edit_message_text(
            ("Enter the numeric Telegram user ID to authorize as a trusted exception." if action == "allow"
             else "Enter the numeric Telegram user ID whose access should be revoked."),
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Cancel", callback_data="admin:home")]]))
    elif action == "verifyinvite":
        channel_id = get_setting("verification_channel_id")
        if not channel_id:
            await q.edit_message_text(
                "The verification channel is not connected yet. Add this bot as an administrator to the private verification channel. I will detect it and publish the onboarding post automatically.",
                reply_markup=admin_back())
            return
        invite = get_setting("verification_channel_invite")
        if not invite:
            created = await context.bot.create_chat_invite_link(
                chat_id=int(channel_id), name="The Bus Stop verification lobby")
            invite = created.invite_link
            set_setting("verification_channel_invite", invite)
        await q.edit_message_text(
            "PRIVATE VERIFICATION CHANNEL INVITE\n\n" + invite +
            "\n\nShare this link only with people you want to enter the private verification lobby.",
            reply_markup=admin_back())
    elif action == "approved":
        rows = db.execute("SELECT user_id,source FROM users WHERE status='approved' ORDER BY updated_at DESC LIMIT 30").fetchall()
        body = "\n".join(f"• {r['user_id']} · {r['source']}" for r in rows) or "No approved accounts."
        await q.edit_message_text("APPROVED ACCOUNTS\n\n" + body, reply_markup=admin_back())
    elif action == "stats":
        rows = db.execute("SELECT status,COUNT(*) n FROM users GROUP BY status").fetchall()
        body = "\n".join(f"{r['status']}: {r['n']}" for r in rows) or "No records."
        await q.edit_message_text("VERIFICATION STATISTICS\n\n" + body, reply_markup=admin_back())


async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    data = q.data or ""
    parts = data.split(":")
    if parts[0] == "admin":
        await admin_callback(q, context, parts[1], parts)
        return
    if parts[0] != "user":
        await q.answer()
        return
    uid = q.from_user.id
    await q.answer()
    action = parts[1]
    if action == "start":
        await begin_verification(q, uid)
    elif action == "resume":
        stage, _ = get_session(uid)
        if stage == "consent":
            await q.edit_message_text(
                "AGE VERIFICATION · 18+\\n\\nYou will submit your date of birth, the front of your driver's license, "
                "and a selfie. Your materials go directly to the administrator for manual review. "
                "Telegram bot chats are not end-to-end encrypted. Continue only if you consent.",
                reply_markup=consent_markup())
        elif stage == "dob":
            await q.edit_message_text("STEP 1 OF 3 · DATE OF BIRTH\\n\\nEnter your date of birth as YYYY-MM-DD.", reply_markup=cancel_button())
        elif stage == "license":
            await q.edit_message_text("STEP 2 OF 3 · DRIVER'S LICENSE\\n\\nSend a clear photo of the FRONT of your driver's license.", reply_markup=cancel_button())
        elif stage == "selfie":
            await q.edit_message_text("STEP 3 OF 3 · SELFIE\\n\\nSend a clear, recent selfie with your face fully visible.", reply_markup=cancel_button())
        else:
            await q.edit_message_text("No verification session is in progress.", reply_markup=main_menu(uid))
    elif action == "consent":
        stage, payload = get_session(uid)
        if stage != "consent":
            await q.edit_message_text("This session has expired. Return to the menu to start again.", reply_markup=main_menu(uid))
            return
        save_session(uid, "dob", payload)
        await q.edit_message_text(
            "STEP 1 OF 3 · DATE OF BIRTH\n\nEnter your date of birth as YYYY-MM-DD (example: 2000-04-23).",
            reply_markup=cancel_button())
    elif action == "cancel":
        clear_session(uid)
        await q.edit_message_text("Verification cancelled. No application was submitted.", reply_markup=main_menu(uid))
    elif action == "status":
        status = get_status(uid)
        messages = {
            "new": "No application has been submitted.",
            "pending": "Your application is awaiting administrator review.",
            "approved": "Your application is approved. Your invitation was sent when approved.",
            "rejected": "Your application was not approved.",
            "revoked": "Your access authorization has been revoked.",
        }
        await q.edit_message_text("APPLICATION STATUS\n\n" + messages.get(status, "Status unavailable."), reply_markup=main_menu(uid))
    elif action == "delete":
        row = get_user(uid)
        if row and row["status"] in ("approved", "rejected", "revoked"):
            await q.edit_message_text("Your decision record is retained to enforce admission and prevent unauthorized access. No pending application data remains.", reply_markup=main_menu(uid))
            return
        await delete_review_messages(context, uid)
        clear_session(uid)
        if row:
            set_user(uid, "new", [])
        await q.edit_message_text(
            "The bot cleared your pending application state and attempted to delete administrator review messages. "
            "Telegram or separately saved copies may remain outside the bot's control.",
            reply_markup=main_menu(uid))


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    raw = (update.message.text or "").strip()
    if is_admin(uid):
        stage, _ = get_session(uid)
        if stage in ("admin_allow", "admin_revoke"):
            if not raw.isdigit():
                await update.message.reply_text("That is not a numeric Telegram user ID. Try again or use Cancel.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Cancel", callback_data="admin:home")]]))
                return
            target = int(raw)
            clear_session(uid)
            if stage == "admin_allow":
                await delete_review_messages(context, target)
                set_user(target, "approved", [], source="trusted_exception")
                await update.message.reply_text(f"Account {target} is authorized as a trusted exception. They do not need to start or message the bot.", reply_markup=admin_menu())
            else:
                await delete_review_messages(context, target)
                set_user(target, "revoked", [], source="revoked")
                try:
                    await context.bot.ban_chat_member(CHANNEL_ID, target)
                    await context.bot.unban_chat_member(CHANNEL_ID, target, only_if_banned=True)
                    detail = " They were removed from the community."
                except TelegramError:
                    log.exception("Could not remove revoked user %s", target)
                    detail = " Future join requests will be declined; removal could not be confirmed."
                await update.message.reply_text(f"Access revoked for {target}.{detail}", reply_markup=admin_menu())
            return
        return

    stage, payload = get_session(uid)
    if stage != "dob":
        await update.message.reply_text("Use the buttons below to continue.", reply_markup=main_menu(uid))
        return
    try:
        dob, age = parse_dob_and_age(raw, datetime.now(timezone.utc).date())
    except ValueError:
        try:
            await update.message.delete()
        except TelegramError:
            log.warning("Could not delete invalid DOB message from user %s", uid)
        await update.effective_chat.send_message("Enter a valid date in YYYY-MM-DD format.", reply_markup=cancel_button())
        return
    try:
        await update.message.delete()
    except TelegramError:
        log.warning("Could not delete DOB message from user %s", uid)
    if age < 18:
        clear_session(uid)
        set_user(uid, "rejected")
        await update.effective_chat.send_message("You do not meet the 18+ requirement.", reply_markup=main_menu(uid))
        return
    payload["dob"] = raw
    save_session(uid, "license", payload)
    await update.effective_chat.send_message(
        "STEP 2 OF 3 · DRIVER'S LICENSE\n\nSend a clear photo of the FRONT of your driver's license. "
        "Make sure the date of birth and ID photo are readable.", reply_markup=cancel_button())


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if is_admin(uid):
        return
    stage, payload = get_session(uid)
    if stage not in ("license", "selfie"):
        await update.message.reply_text("Use the buttons below to begin verification.", reply_markup=main_menu(uid))
        return
    file_id = update.message.photo[-1].file_id
    try:
        await update.message.delete()
    except TelegramError:
        log.warning("Could not delete submitted photo message from user %s", uid)
    if stage == "license":
        payload["license_file_id"] = file_id
        save_session(uid, "selfie", payload)
        await update.effective_chat.send_message(
            "STEP 3 OF 3 · SELFIE\n\nSend a clear, recent selfie with your face fully visible. "
            "Do not use filters or sunglasses.", reply_markup=cancel_button())
        return
    license_id = payload.get("license_file_id")
    dob = payload.get("dob")
    if not license_id or not dob:
        clear_session(uid)
        await update.effective_chat.send_message("Your submission session is incomplete. Start again from the menu.", reply_markup=main_menu(uid))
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
            "Compare the DOB with the license and selfie. Manual review only; authenticity is not verified.")
        review_ids.append(m.message_id)
        m = await context.bot.send_photo(ADMIN_ID, license_id, caption=f"LICENSE FRONT · Applicant {uid}")
        review_ids.append(m.message_id)
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("Approve", callback_data=f"admin:approve:{uid}"),
             InlineKeyboardButton("Reject", callback_data=f"admin:reject:{uid}")],
        ])
        m = await context.bot.send_photo(ADMIN_ID, file_id, caption=f"SELFIE · Applicant {uid}", reply_markup=keyboard)
        review_ids.append(m.message_id)
        set_user(uid, "pending", review_ids)
        clear_session(uid)
        await update.effective_chat.send_message(
            "APPLICATION SUBMITTED\n\nYour materials were sent privately for manual review. "
            "You will receive a message when a decision is made.",
            reply_markup=main_menu(uid))
    except TelegramError:
        log.exception("Could not submit review for applicant %s", uid)
        for mid in review_ids:
            try:
                await context.bot.delete_message(ADMIN_ID, mid)
            except TelegramError:
                pass
        await update.effective_chat.send_message("Submission could not be delivered. Your application was not marked pending. Please retry later.", reply_markup=main_menu(uid))



async def publish_verification_lobby(context, channel_id):
    """Create or refresh the private lobby's pinned onboarding post."""
    set_setting("verification_channel_id", channel_id)
    community_link = get_setting("community_entry_link")
    if not community_link:
        community_link = (await make_request_link(context, expires_hours=None)).invite_link
        set_setting("community_entry_link", community_link)
    me = await context.bot.get_me()
    body = (
        "THE BUS STOP · PRIVATE VERIFICATION\n\n"
        "NEW HERE?\n"
        "Tap Start verification to complete the 18+ review privately with the bot.\n"
        f"https://t.me/{me.username}?start=verify\n\n"
        "ALREADY APPROVED OR TRUSTED BY AN ADMINISTRATOR?\n"
        "Request entry to the private community here. Every request is checked against the approved Telegram account list; forwarding this link does not authorize another account.\n"
        + community_link + "\n\n"
        "Do not post your date of birth, identification, or selfie in this channel."
    )
    post_id = get_setting("verification_post_id")
    if post_id:
        try:
            try:
                await context.bot.edit_message_text(
                    chat_id=channel_id, message_id=int(post_id), text=body,
                    disable_web_page_preview=True)
            except BadRequest as exc:
                if "message is not modified" not in str(exc).lower():
                    raise
            await context.bot.pin_chat_message(chat_id=channel_id, message_id=int(post_id), disable_notification=True)
            return
        except TelegramError:
            log.info("Stored verification post unavailable; publishing a replacement.")
    message = await context.bot.send_message(channel_id, body, disable_web_page_preview=True)
    set_setting("verification_post_id", message.message_id)
    await context.bot.pin_chat_message(chat_id=channel_id, message_id=message.message_id, disable_notification=True)


async def handle_bot_membership(update: Update, context: ContextTypes.DEFAULT_TYPE):
    change = update.my_chat_member
    if not change or change.chat.type != "channel":
        return
    if change.chat.id == CHANNEL_ID or change.from_user.id != ADMIN_ID:
        return
    if change.new_chat_member.status != "administrator":
        return
    try:
        await publish_verification_lobby(context, change.chat.id)
        invite = get_setting("verification_channel_invite")
        if not invite:
            created = await context.bot.create_chat_invite_link(
                chat_id=change.chat.id, name="The Bus Stop verification lobby")
            set_setting("verification_channel_invite", created.invite_link)
        await context.bot.send_message(
            ADMIN_ID,
            "VERIFICATION CHANNEL CONNECTED\n\nI published and pinned the onboarding post automatically. "
            "Use the dashboard's Verification channel invite button when you need to share access to the private lobby.")
    except TelegramError:
        log.exception("Could not configure verification channel %s", change.chat.id)
        await context.bot.send_message(
            ADMIN_ID,
            "I detected the verification channel, but could not publish/pin the onboarding post. "
            "Check that I have permission to post messages and pin messages there.")


async def refresh_lobby_on_startup(app):
    channel_id = get_setting("verification_channel_id")
    if not channel_id:
        return
    try:
        await publish_verification_lobby(app, int(channel_id))
    except TelegramError:
        log.exception("Could not refresh verification lobby post at startup")


async def handle_join_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    request = update.chat_join_request
    if request.chat.id != CHANNEL_ID:
        return
    uid = request.from_user.id
    decision = join_request_decision(get_status(uid))
    try:
        if decision == "approve":
            await context.bot.approve_chat_join_request(CHANNEL_ID, uid)
            log.info("Approved join request for authorized account %s", uid)
        else:
            await context.bot.decline_chat_join_request(CHANNEL_ID, uid)
            log.warning("Declined join request for unauthorized account %s", uid)
    except TelegramError:
        log.exception("Could not process join request for %s", uid)


def main():
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(callback_router, pattern=r"^(user|admin):"))
    app.add_handler(ChatJoinRequestHandler(handle_join_request))
    app.add_handler(ChatMemberHandler(handle_bot_membership, ChatMemberHandler.MY_CHAT_MEMBER))
    app.post_init = refresh_lobby_on_startup
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
