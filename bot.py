import asyncio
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
DATABASE_URL = os.environ.get("DATABASE_URL")
DB_PATH = os.environ.get("DB_PATH", "verification.sqlite3")

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)


class Database:
    """Small DB-API adapter: shared SQL with SQLite for tests and Postgres in production."""
    def __init__(self, connection, backend):
        self.connection = connection
        self.backend = backend

    def execute(self, sql, params=()):
        if self.backend == "postgres":
            sql = sql.replace("?", "%s")
        return self.connection.execute(sql, params)

    def commit(self):
        if self.backend == "sqlite":
            self.connection.commit()


if DATABASE_URL:
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)
    import psycopg
    from psycopg.rows import dict_row

    db = Database(
        psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=10, autocommit=True),
        "postgres",
    )
    BIGINT = "BIGINT"
    ID_PRIMARY_KEY = "BIGSERIAL PRIMARY KEY"
else:
    if os.environ.get("ALLOW_SQLITE", "").lower() != "true":
        raise RuntimeError(
            "DATABASE_URL is required. Add EthioDeploy's managed Postgres addon; "
            "SQLite is permitted only for local tests with ALLOW_SQLITE=true."
        )
    connection = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA secure_delete=ON")
    db = Database(connection, "sqlite")
    BIGINT = "INTEGER"
    ID_PRIMARY_KEY = "INTEGER PRIMARY KEY AUTOINCREMENT"


schema = [
    f"""CREATE TABLE IF NOT EXISTS users (
        user_id {BIGINT} PRIMARY KEY, status TEXT NOT NULL DEFAULT 'new',
        dob TEXT, updated_at TEXT NOT NULL, review_message_ids TEXT,
        keep_review INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL DEFAULT 'application'
    )""",
    f"""CREATE TABLE IF NOT EXISTS sessions (
        user_id {BIGINT} PRIMARY KEY, stage TEXT NOT NULL, payload TEXT NOT NULL DEFAULT '{{}}',
        updated_at TEXT NOT NULL
    )""",
    "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    f"""CREATE TABLE IF NOT EXISTS deletion_tasks (
        id {ID_PRIMARY_KEY}, chat_id {BIGINT} NOT NULL, message_id {BIGINT} NOT NULL,
        reason TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT,
        created_at TEXT NOT NULL, UNIQUE(chat_id,message_id)
    )""",
    f"""CREATE TABLE IF NOT EXISTS invite_links (
        user_id {BIGINT} PRIMARY KEY, invite_link TEXT NOT NULL, expires_at TEXT NOT NULL,
        updated_at TEXT NOT NULL, delivery_status TEXT NOT NULL DEFAULT 'pending'
    )""",
    f"""CREATE TABLE IF NOT EXISTS audit_events (
        id {ID_PRIMARY_KEY}, actor_id {BIGINT} NOT NULL, target_id {BIGINT} NOT NULL,
        event TEXT NOT NULL, detail TEXT, created_at TEXT NOT NULL
    )""",
]
for statement in schema:
    db.execute(statement)
db.commit()

# Upgrade databases created by earlier bot versions.
if db.backend == "postgres":
    db.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS review_message_ids TEXT")
    db.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS keep_review INTEGER NOT NULL DEFAULT 0")
    db.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'application'")
    db.execute("ALTER TABLE invite_links ADD COLUMN IF NOT EXISTS delivery_status TEXT NOT NULL DEFAULT 'pending'")
else:
    cols = {r["name"] for r in db.execute("PRAGMA table_info(users)")}
    for name, declaration in (
        ("review_message_ids", "TEXT"),
        ("keep_review", "INTEGER NOT NULL DEFAULT 0"),
        ("source", "TEXT NOT NULL DEFAULT 'application'"),
    ):
        if name not in cols:
            db.execute(f"ALTER TABLE users ADD COLUMN {name} {declaration}")
    invite_cols = {r["name"] for r in db.execute("PRAGMA table_info(invite_links)")}
    if "delivery_status" not in invite_cols:
        db.execute("ALTER TABLE invite_links ADD COLUMN delivery_status TEXT NOT NULL DEFAULT 'pending'")

# DOB is deliberately never retained in the permanent user record.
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


def audit(actor_id, target_id, event, detail=None):
    db.execute("INSERT INTO audit_events(actor_id,target_id,event,detail,created_at) VALUES(?,?,?,?,?)",
               (actor_id, target_id, event, detail, now()))
    db.commit()


def enqueue_deletion(chat_id, message_id, reason):
    db.execute("""INSERT INTO deletion_tasks(chat_id,message_id,reason,created_at)
                  VALUES(?,?,?,?) ON CONFLICT(chat_id,message_id) DO NOTHING""", (chat_id, message_id, reason, now()))
    db.commit()


async def delete_message_tracked(context, chat_id, message_id, reason):
    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
        db.execute("DELETE FROM deletion_tasks WHERE chat_id=? AND message_id=?", (chat_id, message_id))
        db.commit()
        return True
    except TelegramError as exc:
        enqueue_deletion(chat_id, message_id, reason)
        log.warning("Deletion queued for retry (%s/%s): %s", chat_id, message_id, exc)
        return False


async def retry_deletions(context, limit=100):
    rows = db.execute("SELECT id,chat_id,message_id,reason FROM deletion_tasks ORDER BY id LIMIT ?", (limit,)).fetchall()
    for row in rows:
        try:
            await context.bot.delete_message(chat_id=row["chat_id"], message_id=row["message_id"])
            db.execute("DELETE FROM deletion_tasks WHERE id=?", (row["id"],))
            if row["reason"].startswith("review:"):
                try:
                    applicant = int(row["reason"].split(":", 1)[1])
                    user_row = get_user(applicant)
                    if user_row:
                        refs = json.loads(user_row["review_message_ids"] or "[]")
                        refs = [mid for mid in refs if mid != row["message_id"]]
                        db.execute("UPDATE users SET review_message_ids=? WHERE user_id=?", (json.dumps(refs), applicant))
                except (ValueError, TypeError, json.JSONDecodeError):
                    log.exception("Could not reconcile deleted review message %s", row["message_id"])
        except BadRequest as exc:
            if "message to delete not found" in str(exc).lower() or "message not found" in str(exc).lower():
                db.execute("DELETE FROM deletion_tasks WHERE id=?", (row["id"],))
            else:
                db.execute("UPDATE deletion_tasks SET attempts=attempts+1,last_error=? WHERE id=?", (str(exc)[:500], row["id"]))
        except TelegramError as exc:
            db.execute("UPDATE deletion_tasks SET attempts=attempts+1,last_error=? WHERE id=?", (str(exc)[:500], row["id"]))
    db.commit()


def expire_sessions(hours=24):
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    cur = db.execute("DELETE FROM sessions WHERE updated_at < ?", (cutoff,))
    db.execute("DELETE FROM invite_links WHERE expires_at < ?", (now(),))
    db.execute("DELETE FROM audit_events WHERE created_at < ?", ((datetime.now(timezone.utc) - timedelta(days=365)).isoformat(),))
    db.commit()
    if db.backend == "sqlite":
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return cur.rowcount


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
    if status in ("new", "expired"):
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
        [InlineKeyboardButton("Retry document cleanup", callback_data="admin:cleanup"),
         InlineKeyboardButton("Recent activity", callback_data="admin:audit")],
    ])


def cancel_button():
    return InlineKeyboardMarkup([[InlineKeyboardButton("Cancel", callback_data="user:cancel")]])


def consent_text():
    return (
        "AGE VERIFICATION · 18+\n\n"
        "To request access, you must be at least 18.\n\n"
        "You will submit your date of birth, a photo of the FRONT of your driver's license, "
        "and a selfie showing your face.\n\n"
        "Your materials go directly to the administrator for manual review. "
        "The bot does not authenticate documents or perform liveness checks. "
        "Telegram bot chats are not end-to-end encrypted. "
        "The administrator may view or save submitted materials.\n\n"
        "Continue only if you consent."
    )


def consent_markup():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("I agree — continue", callback_data="user:consent")],
        [InlineKeyboardButton("Cancel", callback_data="user:cancel")],
    ])


def admin_back():
    return InlineKeyboardMarkup([[InlineKeyboardButton("Back to dashboard", callback_data="admin:home")]])


async def send_home(message, uid, edit=False):
    if is_admin(uid):
        text = "THE BUS STOP\nADMIN DASHBOARD\n\nChoose an option."
    else:
        text = (
            "🚏 THE BUS STOP\n\n"
            "Welcome to The Bus Stop.\n"
            "Access is restricted to adults aged 18 and over.\n\n"
            "BEFORE YOU BEGIN, HAVE READY:\n"
            "• Your date of birth\n"
            "• The front of your driver's license\n"
            "• A selfie\n\n"
            "Complete the process privately through this bot. "
            "Do not post identification or personal information in the channel."
        )
    if edit:
        await message.edit_message_text(text, reply_markup=main_menu(uid))
    else:
        await message.reply_text(text, reply_markup=main_menu(uid))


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
        invite = db.execute("SELECT delivery_status FROM invite_links WHERE user_id=?", (uid,)).fetchone()
        delivery = invite["delivery_status"] if invite else "pending"
        message = (
            "Your application is approved and your invitation was sent."
            if delivery == "sent" else
            "Your account is approved. The administrator will share your invitation."
            if delivery == "manual" else
            "Your account is approved, but invitation delivery is not confirmed. The administrator has been notified."
        )
        await update.message.reply_text(message, reply_markup=main_menu(uid))
    elif status in ("rejected", "revoked", "expired"):
        message = {"rejected": "Your application was not approved.", "revoked": "Your access authorization has been revoked.", "expired": "Your previous application expired. You can submit a new one."}[status]
        await update.message.reply_text(message, reply_markup=main_menu(uid))
    else:
        if context.args and context.args[0] == "verify":
            clear_session(uid)
            save_session(uid, "consent")
            await update.message.reply_text(consent_text(), reply_markup=consent_markup())
        else:
            await send_home(update.effective_message, uid)


async def delete_review_messages(context, uid):
    row = get_user(uid)
    if not row:
        return []
    try:
        ids = json.loads(row["review_message_ids"] or "[]")
    except (TypeError, json.JSONDecodeError):
        ids = []
    failed = []
    for mid in ids:
        if not await delete_message_tracked(context, ADMIN_ID, mid, f"review:{uid}"):
            failed.append(mid)
    db.execute("UPDATE users SET review_message_ids=?,updated_at=? WHERE user_id=?",
               (json.dumps(failed), now(), uid))
    db.commit()
    return failed


async def make_request_link(context, expires_hours=24):
    args = {"chat_id": CHANNEL_ID, "creates_join_request": True}
    if expires_hours:
        args["expire_date"] = datetime.now(timezone.utc) + timedelta(hours=expires_hours)
    return await context.bot.create_chat_invite_link(**args)


async def invitation_for(context, uid):
    row = db.execute("SELECT invite_link,expires_at,delivery_status FROM invite_links WHERE user_id=?", (uid,)).fetchone()
    if row:
        try:
            if datetime.fromisoformat(row["expires_at"]) > datetime.now(timezone.utc):
                return row["invite_link"]
        except ValueError:
            pass
    link = await make_request_link(context)
    expiry = datetime.now(timezone.utc) + timedelta(hours=24)
    db.execute("""INSERT INTO invite_links(user_id,invite_link,expires_at,updated_at,delivery_status)
        VALUES(?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET invite_link=excluded.invite_link,
        expires_at=excluded.expires_at,updated_at=excluded.updated_at,delivery_status='pending'""",
        (uid, link.invite_link, expiry.isoformat(), now(), "pending"))
    db.commit()
    return link.invite_link


async def send_invitation(context, uid):
    if get_status(uid) != "approved":
        raise ValueError("Only approved accounts can receive invitations.")
    try:
        link = await invitation_for(context, uid)
    except TelegramError as exc:
        log.exception("Could not create invitation for approved account %s", uid)
        try:
            await context.bot.send_message(ADMIN_ID,
                f"ALERT · Account {uid} is approved, but invite creation failed. Use Resend invite after fixing channel permissions.")
        except TelegramError:
            log.exception("Could not alert administrator about invite creation failure")
        audit(ADMIN_ID, uid, "invitation_creation_failed", str(exc)[:500])
        return "creation_failed"
    try:
        await context.bot.send_message(uid,
            "VERIFICATION APPROVED\n\nRequest entry to The Bus Stop using this private invitation within 24 hours:\n"
            + link + "\n\nAdmission is checked against your Telegram account.")
        db.execute("UPDATE invite_links SET delivery_status='sent',updated_at=? WHERE user_id=?", (now(), uid))
        db.commit()
        audit(ADMIN_ID, uid, "invitation_sent")
        return "sent"
    except TelegramError as exc:
        log.exception("Could not deliver invitation to applicant %s", uid)
        try:
            await context.bot.send_message(ADMIN_ID,
                f"Invitation delivery to {uid} failed. Relay this controlled join-request link manually:\n{link}")
        except TelegramError:
            log.exception("Could not deliver invitation fallback to administrator")
        db.execute("UPDATE invite_links SET delivery_status='failed',updated_at=? WHERE user_id=?", (now(), uid))
        db.commit()
        audit(ADMIN_ID, uid, "invitation_delivery_failed", str(exc)[:500])
        return "delivery_failed"


async def begin_verification(q, uid):
    if get_status(uid) in ("pending", "approved", "rejected", "revoked"):
        await q.edit_message_text("This account already has a recorded decision.", reply_markup=main_menu(uid))
        return
    clear_session(uid)
    save_session(uid, "consent")
    await q.edit_message_text(consent_text(), reply_markup=consent_markup())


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
        remaining = json.loads(get_user(applicant)["review_message_ids"] or "[]")
        set_user(applicant, status, remaining)
        audit(uid, applicant, status)
        if status == "approved":
            delivery = await send_invitation(context, applicant)
            message = f"Applicant {applicant}: APPROVED. Invitation {delivery}."
        else:
            try:
                await context.bot.send_message(applicant, "Your verification was not approved. Contact the administrator if you believe this is an error.")
            except TelegramError as exc:
                log.warning("Could not notify rejected applicant %s: %s", applicant, exc)
            message = f"Applicant {applicant}: REJECTED."
        await context.bot.send_message(ADMIN_ID, message, reply_markup=admin_back())
    elif action in ("allow", "revoke"):
        save_session(uid, "admin_" + action)
        await q.edit_message_text(
            ("Enter the numeric Telegram user ID to authorize as a trusted exception." if action == "allow"
             else "Enter the numeric Telegram user ID whose access should be revoked."),
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Cancel", callback_data="admin:home")]]))
    elif action == "approved":
        rows = db.execute("SELECT user_id,source FROM users WHERE status='approved' ORDER BY updated_at DESC LIMIT 30").fetchall()
        buttons = [[InlineKeyboardButton(f"Resend invite · {r['user_id']}", callback_data=f"admin:resend:{r['user_id']}")] for r in rows]
        buttons.append([InlineKeyboardButton("Dashboard", callback_data="admin:home")])
        body = "\n".join(f"• {r['user_id']} · {r['source']}" for r in rows) or "No approved accounts."
        await q.edit_message_text("APPROVED ACCOUNTS\n\n" + body, reply_markup=InlineKeyboardMarkup(buttons))
    elif action == "resend":
        target = int(parts[2])
        if get_status(target) != "approved":
            await q.edit_message_text("That account is not currently approved.", reply_markup=admin_back())
            return
        result = await send_invitation(context, target)
        await q.edit_message_text(f"Invitation delivery to {target}: {result.upper()}.", reply_markup=admin_back())
    elif action == "cleanup":
        await retry_deletions(context)
        remaining = db.execute("SELECT COUNT(*) n FROM deletion_tasks").fetchone()["n"]
        await q.edit_message_text(f"Cleanup retry finished. Outstanding deletion tasks: {remaining}.", reply_markup=admin_back())
    elif action == "audit":
        rows = db.execute("SELECT target_id,event,created_at FROM audit_events ORDER BY id DESC LIMIT 25").fetchall()
        body = "\n".join(f"{r['created_at'][:16]} · {r['event']} · {r['target_id']}" for r in rows) or "No recorded activity."
        await q.edit_message_text("RECENT ADMINISTRATIVE ACTIVITY\n\n" + body, reply_markup=admin_back())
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
                "AGE VERIFICATION · 18+\n\nYou will submit your date of birth, the front of your driver's license, "
                "and a selfie. Your materials go directly to the administrator for manual review. "
                "Telegram bot chats are not end-to-end encrypted. Continue only if you consent.",
                reply_markup=consent_markup())
        elif stage == "dob":
            await q.edit_message_text("STEP 1 OF 3 · DATE OF BIRTH\n\nEnter your date of birth as YYYY-MM-DD.", reply_markup=cancel_button())
        elif stage == "license":
            await q.edit_message_text("STEP 2 OF 3 · DRIVER'S LICENSE\n\nSend a clear photo of the FRONT of your driver's license.", reply_markup=cancel_button())
        elif stage == "selfie":
            await q.edit_message_text("STEP 3 OF 3 · SELFIE\n\nSend a clear, recent selfie with your face fully visible.", reply_markup=cancel_button())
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
            "approved": "Your application is approved. Check the invitation message or contact the administrator if it did not arrive.",
            "rejected": "Your application was not approved.",
            "revoked": "Your access authorization has been revoked.",
            "expired": "Your previous application expired. You can submit a new one.",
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
            remaining = json.loads(get_user(uid)["review_message_ids"] or "[]")
            set_user(uid, "new", remaining)
        await q.edit_message_text(
            "Your application state was cleared. Failed Telegram deletions are queued for automatic retry. "
            "Telegram copies, screenshots, downloads, or administrator-saved copies may remain outside the bot's control.",
            reply_markup=main_menu(uid))


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        await update.message.reply_text("Continue verification in a private chat with the bot.")
        return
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
                audit(uid, target, "trusted_authorized")
                link = await invitation_for(context, target)
                db.execute("UPDATE invite_links SET delivery_status='manual',updated_at=? WHERE user_id=?", (now(), target))
                db.commit()
                await update.message.reply_text(
                    f"Account {target} is authorized as a trusted exception. They do not need to start or message the bot. "
                    f"Send them this controlled join-request link yourself (valid 24 hours):\n{link}",
                    reply_markup=admin_menu())
            else:
                await delete_review_messages(context, target)
                invite = db.execute("SELECT invite_link FROM invite_links WHERE user_id=?", (target,)).fetchone()
                if invite:
                    try:
                        await context.bot.revoke_chat_invite_link(CHANNEL_ID, invite["invite_link"])
                    except TelegramError:
                        log.exception("Could not revoke outstanding invite for %s", target)
                set_user(target, "revoked", [], source="revoked")
                db.execute("DELETE FROM invite_links WHERE user_id=?", (target,))
                db.commit()
                audit(uid, target, "access_revoked")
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
        await delete_message_tracked(context, uid, update.message.message_id, "applicant_dob_invalid")
        await update.effective_chat.send_message("Enter a valid date in YYYY-MM-DD format.", reply_markup=cancel_button())
        return
    await delete_message_tracked(context, uid, update.message.message_id, "applicant_dob")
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


async def process_upload(update: Update, context: ContextTypes.DEFAULT_TYPE, file_ref):
    uid = update.effective_user.id
    if is_admin(uid):
        return
    if update.effective_chat.type != "private":
        await update.message.reply_text("Continue verification in a private chat with the bot.")
        return
    await delete_message_tracked(context, uid, update.message.message_id, "applicant_identity_upload")
    stage, payload = get_session(uid)
    if stage not in ("license", "selfie"):
        await update.message.reply_text("Use the buttons below to begin verification.", reply_markup=main_menu(uid))
        return
    if stage == "license":
        payload["license_file"] = file_ref
        save_session(uid, "selfie", payload)
        await update.effective_chat.send_message(
            "STEP 3 OF 3 · SELFIE\n\nSend a clear, recent selfie with your face fully visible. "
            "You may send it as a photo or as an image file to preserve original quality.",
            reply_markup=cancel_button())
        return
    license_file = payload.get("license_file")
    if not license_file and payload.get("license_file_id"):
        license_file = {"kind": "photo", "file_id": payload["license_file_id"]}
    dob = payload.get("dob")
    if not license_file or not dob:
        clear_session(uid)
        await update.effective_chat.send_message("Your submission session is incomplete. Start again from the menu.", reply_markup=main_menu(uid))
        return
    user = update.effective_user
    username = "@" + user.username if user.username else "(no username)"
    review_ids = []
    try:
        m = await context.bot.send_message(
            ADMIN_ID, "NEW 18+ VERIFICATION\n\n"
            f"Name: {user.full_name}\nUsername: {username}\nTelegram ID: {uid}\n"
            f"Date of birth entered: {dob}\n\n"
            "Compare the DOB with the license and selfie. Manual review only; authenticity is not verified.")
        review_ids.append(m.message_id)
        for label, asset in (("LICENSE FRONT", license_file), ("SELFIE", file_ref)):
            if asset["kind"] == "document":
                m = await context.bot.send_document(ADMIN_ID, asset["file_id"], caption=f"{label} · Applicant {uid}")
            else:
                m = await context.bot.send_photo(ADMIN_ID, asset["file_id"], caption=f"{label} · Applicant {uid}")
            review_ids.append(m.message_id)
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("Approve", callback_data=f"admin:approve:{uid}"),
             InlineKeyboardButton("Reject", callback_data=f"admin:reject:{uid}")],
        ])
        try:
            await context.bot.edit_message_caption(chat_id=ADMIN_ID, message_id=review_ids[-1],
                caption=f"SELFIE · Applicant {uid}", reply_markup=keyboard)
        except TelegramError:
            log.exception("Could not attach decision buttons to applicant %s selfie", uid)
            m = await context.bot.send_message(ADMIN_ID, f"Decision controls for applicant {uid}:",
                reply_markup=keyboard)
            review_ids.append(m.message_id)
        set_user(uid, "pending", review_ids)
        clear_session(uid)
        audit(uid, uid, "application_submitted")
        await update.effective_chat.send_message(
            "APPLICATION SUBMITTED\n\nYour materials were sent privately for manual review. "
            "You will receive a message when a decision is made.", reply_markup=main_menu(uid))
    except TelegramError:
        log.exception("Could not submit review for applicant %s", uid)
        for mid in review_ids:
            await delete_message_tracked(context, ADMIN_ID, mid, f"failed_submission:{uid}")
        await update.effective_chat.send_message(
            "Submission could not be delivered. Your application was not marked pending. Please retry later.",
            reply_markup=main_menu(uid))


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await process_upload(update, context, {"kind": "photo", "file_id": update.message.photo[-1].file_id})


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    doc = update.message.document
    if update.effective_chat.type != "private":
        await update.message.reply_text("Continue verification in a private chat with the bot.")
        return
    if doc.mime_type not in {"image/jpeg", "image/png", "image/webp"} or (doc.file_size and doc.file_size > 10 * 1024 * 1024):
        await delete_message_tracked(context, update.effective_user.id, update.message.message_id, "rejected_identity_document")
        await update.message.reply_text("Send a JPEG, PNG, or WEBP image no larger than 10 MB.", reply_markup=cancel_button())
        return
    await process_upload(update, context, {"kind": "document", "file_id": doc.file_id})


async def publish_verification_lobby(context, channel_id):
    """Create or refresh the single-purpose, button-led verification entry post."""
    set_setting("verification_channel_id", channel_id)
    me = await context.bot.get_me()
    body = (
        "🚏 THE BUS STOP\n\n"
        "PRIVATE COMMUNITY · 18+\n\n"
        "Welcome to The Bus Stop.\n"
        "Access is restricted to adults aged 18 and over.\n\n"
        "BEFORE YOU BEGIN, HAVE READY:\n"
        "• Your date of birth\n"
        "• The front of your driver's license\n"
        "• A selfie\n\n"
        "Complete the process privately through our verification bot.\n\n"
        "Do not post identification or personal information in this channel."
    )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton(
            "START VERIFICATION",
            url=f"https://t.me/{me.username}?start=verify",
        )
    ]])
    post_id = get_setting("verification_post_id")
    if post_id:
        try:
            try:
                await context.bot.edit_message_text(
                    chat_id=channel_id, message_id=int(post_id), text=body,
                    reply_markup=keyboard, disable_web_page_preview=True)
            except BadRequest as exc:
                if "message is not modified" not in str(exc).lower():
                    raise
            await context.bot.pin_chat_message(
                chat_id=channel_id, message_id=int(post_id), disable_notification=True)
            return
        except TelegramError:
            log.info("Stored verification post unavailable; publishing a replacement.")
    message = await context.bot.send_message(
        channel_id, body, reply_markup=keyboard, disable_web_page_preview=True)
    set_setting("verification_post_id", message.message_id)
    await context.bot.pin_chat_message(
        chat_id=channel_id, message_id=message.message_id, disable_notification=True)


async def handle_bot_membership(update: Update, context: ContextTypes.DEFAULT_TYPE):
    change = update.my_chat_member
    if not change or change.chat.type != "channel":
        return
    if change.chat.id == CHANNEL_ID or change.from_user.id != ADMIN_ID:
        return
    if change.new_chat_member.status != "administrator":
        return
    existing_channel = get_setting("verification_channel_id")
    if existing_channel and int(existing_channel) != change.chat.id:
        await context.bot.send_message(
            ADMIN_ID,
            f"VERIFICATION CHANNEL NOT CHANGED\\n\\nI am already connected to channel {existing_channel}. "
            "I did not publish anything in the newly added channel. Remove me from it or change the configured channel deliberately.",
        )
        return
    try:
        await publish_verification_lobby(context, change.chat.id)
        await context.bot.send_message(
            ADMIN_ID,
            "VERIFICATION CHANNEL CONNECTED\n\nI published and pinned the onboarding post automatically. "
            "Share the private verification-channel invitation yourself with intended applicants.")
    except TelegramError:
        log.exception("Could not configure verification channel %s", change.chat.id)
        await context.bot.send_message(
            ADMIN_ID,
            "I detected the verification channel, but could not publish/pin the onboarding post. "
            "Check that I have permission to post messages and pin messages there.")


async def refresh_lobby_on_startup(app):
    expired = expire_sessions(24)
    pending_expired = await expire_pending_applications(app)
    if expired or pending_expired:
        log.info("Expired %s abandoned sessions and %s stale applications.", expired, pending_expired)
    await retry_deletions(app)
    app.create_task(maintenance_loop(app))
    channel_id = get_setting("verification_channel_id")
    if not channel_id:
        return
    try:
        await publish_verification_lobby(app, int(channel_id))
    except TelegramError:
        log.exception("Could not refresh verification lobby post at startup")


async def expire_pending_applications(context, days=30):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    rows = db.execute("SELECT user_id FROM users WHERE status='pending' AND updated_at < ?", (cutoff,)).fetchall()
    for row in rows:
        uid = row["user_id"]
        await delete_review_messages(context, uid)
        remaining = json.loads(get_user(uid)["review_message_ids"] or "[]")
        set_user(uid, "expired", remaining)
        audit(ADMIN_ID, uid, "application_expired")
    return len(rows)


async def maintenance_loop(app):
    while True:
        await asyncio.sleep(900)
        try:
            expired = expire_sessions(24)
            pending_expired = await expire_pending_applications(app)
            await retry_deletions(app)
            if pending_expired:
                log.info("Expired %s stale pending applications.", pending_expired)
            if expired:
                log.info("Expired %s abandoned verification sessions.", expired)
        except Exception:
            log.exception("Scheduled privacy maintenance failed")
            try:
                await app.bot.send_message(ADMIN_ID, "ALERT · Scheduled privacy cleanup failed. Check service logs.")
            except TelegramError:
                pass


async def handle_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    error = context.error
    log.error("Unhandled bot exception: %s", type(error).__name__, exc_info=(type(error), error, error.__traceback__))
    try:
        await context.bot.send_message(ADMIN_ID,
            f"BOT ERROR · {type(error).__name__}. Check service logs for details.")
    except TelegramError:
        log.exception("Could not deliver error alert to administrator")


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
    app.add_handler(MessageHandler(filters.Document.IMAGE, handle_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_error_handler(handle_error)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
