import asyncio
import calendar
import json
import logging
from html import escape
from html.parser import HTMLParser
import os
import re
import sqlite3
import httpx
from datetime import date, datetime, timedelta, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import Defaults
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import (
    Application, CallbackQueryHandler, ChatJoinRequestHandler, ChatMemberHandler,
    CommandHandler, ContextTypes, MessageHandler, filters,
)
from age_check import DEFAULT_COMMUNITY_TIMEZONE, community_today, parse_dob_and_age, session_dob_is_eligible
from admission import direct_membership_decision, join_request_decision

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
CHANNEL_ID = int(os.environ["CHANNEL_ID"])
COMMUNITY_TIMEZONE = os.environ.get("COMMUNITY_TIMEZONE", DEFAULT_COMMUNITY_TIMEZONE)
# Validate the configured IANA zone at startup instead of failing mid-application.
community_today(COMMUNITY_TIMEZONE)
DATABASE_URL = os.environ.get("DATABASE_URL")
DB_PATH = os.environ.get("DB_PATH", "verification.sqlite3")

def redact_log_text(message):
    for credential in (TOKEN, DATABASE_URL):
        if credential:
            message = message.replace(credential, "[redacted]")
    return re.sub(r"https?://api\.telegram\.org/(?:file/)?bot[^\s\"'<>]+",
                  "[redacted Telegram URL]", message, flags=re.IGNORECASE)


class SafeLogFilter(logging.Filter):
    def filter(self, record):
        # Never render exception chains: their URLs or payloads can contain secrets.
        message = record.getMessage()
        if record.exc_info and record.exc_info[0]:
            message += f" ({record.exc_info[0].__name__})"
        record.msg, record.args = redact_log_text(message), ()
        record.exc_info = record.exc_text = record.stack_info = None
        return True


logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)
log.addFilter(SafeLogFilter())
for transport_logger in ("httpx", "httpcore"):
    logging.getLogger(transport_logger).setLevel(logging.WARNING)
for handler in logging.getLogger().handlers:
    handler.addFilter(SafeLogFilter())

API_CLIENT = None
ACCOUNT_ACTION_LOCK = None
ACCOUNT_ACTION_LOCK_LOOP = None
MAX_DELETION_ATTEMPTS = 12
ADMIN_DASHBOARD_LOCK = None
ADMIN_DASHBOARD_LOCK_LOOP = None


def local_community_date():
    """Use the configured community calendar for age eligibility."""
    return community_today(COMMUNITY_TIMEZONE)


_SAFE_TELEGRAM_ERRORS = (
    "message to delete not found", "message to edit not found", "message not found",
    "message is not modified", "message can't be edited",
    "bot can't initiate conversation with a user", "bot was blocked by the user",
    "user is deactivated", "chat not found", "bot can't send messages to bots",
)


def telegram_result(data, status=None):
    """Surface stable Telegram categories without propagating response content."""
    if not isinstance(data, dict):
        raise TelegramError("Telegram API request failed: invalid response")
    if data.get("ok") is True and (status is None or 200 <= status < 300):
        return data.get("result")
    code = data.get("error_code", status)
    if code == 403 or status == 403:
        raise Forbidden("Forbidden: Telegram denied delivery")
    description = data.get("description")
    description = description.lower() if isinstance(description, str) else ""
    if code == 400 or status == 400:
        if "48 hours" in description or "48-hour" in description:
            raise BadRequest("Message can't be deleted after 48 hours")
        label = next((part for part in _SAFE_TELEGRAM_ERRORS if part in description), None)
        raise BadRequest(label or "Telegram rejected request")
    if code == 429 or status == 429:
        raise TelegramError("Telegram rate limit")
    if code == 401 or status == 401:
        raise TelegramError("Telegram rejected authentication")
    # A server/intermediary failure may occur after a POST was accepted.
    raise TelegramError("Telegram API request failed: unconfirmed response")


async def telegram_api(method, payload):
    """Call Bot API methods added after the pinned PTB model, including Rich Messages."""
    global API_CLIENT
    if API_CLIENT is None:
        API_CLIENT = httpx.AsyncClient(timeout=httpx.Timeout(20.0))
    try:
        response = await API_CLIENT.post(
            f"https://api.telegram.org/bot{TOKEN}/{method}", json=payload
        )
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise TelegramError(f"Telegram API request failed: {type(exc).__name__}") from None
    return telegram_result(data, getattr(response, "status_code", None))


def rich_reply_markup(markup):
    if markup is None:
        return None
    rows = []
    for row in markup.inline_keyboard:
        converted = []
        for button in row:
            item = {"text": button.text}
            if button.callback_data is not None:
                item["callback_data"] = button.callback_data
            elif button.url is not None:
                item["url"] = button.url
            converted.append(item)
        rows.append(converted)
    return {"inline_keyboard": rows}


class MessageFormatter(HTMLParser):
    """Convert the bot's small HTML vocabulary to native Telegram text entities."""
    BLOCK = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "footer"}
    ENTITY = {"b": "bold", "strong": "bold", "i": "italic", "em": "italic", "code": "code", "u": "underline", "s": "strikethrough", "del": "strikethrough"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.entities = []
        self.stack = []

    def current_length(self):
        return sum(len(part.encode("utf-16-le")) // 2 for part in self.parts)

    def separator(self, count=1):
        current = "".join(self.parts)
        needed = max(0, count - (len(current) - len(current.rstrip("\n"))))
        if needed:
            self.parts.append("\n" * needed)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "br":
            self.separator(1)
            return
        if tag == "hr":
            self.separator(2)
            return
        if tag in self.BLOCK:
            self.separator(2 if tag in {"p", "h1", "h2", "h3", "h4", "h5", "h6"} else 1)
        if tag == "li":
            self.parts.append("• ")
        kind = "bold" if tag in {"h1", "h2", "h3", "h4", "h5", "h6"} else self.ENTITY.get(tag)
        if tag == "a" and attrs.get("href"):
            kind = "text_link"
        if kind:
            self.stack.append((tag, kind, self.current_length(), attrs.get("href")))

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            opened, kind, start, url = self.stack[index]
            if opened == tag:
                del self.stack[index]
                end = self.current_length()
                if end > start:
                    entity = {"type": kind, "offset": start, "length": end - start}
                    if url:
                        entity["url"] = url
                    self.entities.append(entity)
                break
        if tag in self.BLOCK:
            self.separator(2 if tag in {"p", "h1", "h2", "h3", "h4", "h5", "h6"} else 1)

    def handle_data(self, data):
        self.parts.append(data)

    def result(self):
        text = "".join(self.parts).strip()
        trim_start = len("".join(self.parts)) - len("".join(self.parts).lstrip())
        trim_end = len("".join(self.parts).rstrip())
        def units(value):
            return len(value.encode("utf-16-le")) // 2
        start_units = units("".join(self.parts)[:trim_start])
        end_units = units("".join(self.parts)[:trim_end])
        entities = []
        for item in self.entities:
            left, right = item["offset"], item["offset"] + item["length"]
            left, right = max(left, start_units), min(right, end_units)
            if right > left:
                entity = dict(item)
                entity["offset"], entity["length"] = left - start_units, right - left
                entities.append(entity)
        entities.sort(key=lambda item: (item["offset"], -item["length"]))
        return text, entities


def rich_content(html):
    """Return native Telegram text and entities from the existing HTML message templates."""
    parser = MessageFormatter()
    parser.feed(html.replace("\\r\\n", "\\n"))
    return parser.result()


async def send_ui_message(chat_id, html, reply_markup=None):
    text, entities = rich_content(html)
    payload = {"chat_id": chat_id, "text": text, "entities": entities, "link_preview_options": {"is_disabled": True}}
    markup = rich_reply_markup(reply_markup)
    if markup is not None:
        payload["reply_markup"] = markup
    result = await telegram_api("sendMessage", payload)
    if isinstance(result, dict) and result.get("message_id"):
        track_chat_message(chat_id, result["message_id"])
    return result


async def edit_ui_message(chat_id, message_id, html, reply_markup=None):
    text, entities = rich_content(html)
    payload = {"chat_id": chat_id, "message_id": message_id, "text": text, "entities": entities, "link_preview_options": {"is_disabled": True}}
    markup = rich_reply_markup(reply_markup)
    if markup is not None:
        payload["reply_markup"] = markup
    try:
        return await telegram_api("editMessageText", payload)
    except TelegramError as exc:
        # Telegram treats an identical edit as an error. For button-driven
        # navigation this is an expected idempotent no-op, not a failed action.
        if "message is not modified" in str(exc).lower():
            log.debug("Skipped unchanged Telegram message edit for chat %s message %s", chat_id, message_id)
            return None
        raise


async def edit_query(query, html, reply_markup=None):
    uid = query.from_user.id if getattr(query, "from_user", None) else None
    message = getattr(query, "message", None)
    if uid == ADMIN_ID and message:
        callback_data = getattr(query, "data", "") or ""
        # Application decisions originate from per-case review albums, not
        # from the singleton dashboard; those controls are intentionally separate.
        is_review_decision = callback_data.startswith(("admin:approve:", "admin:reject:"))
        if not is_review_decision:
            async with admin_dashboard_lock():
                current_id = get_setting(f"ui_message:{uid}:home")
                if current_id:
                    # A callback may finish after /start or another trigger has
                    # replaced its source message. Apply the result to the
                    # canonical dashboard, never to the retired message.
                    return await edit_ui_message(
                        message.chat.id, int(current_id), html, reply_markup
                    )
                await cleanup_legacy_admin_dashboards(message.chat.id)
                return await upsert_ui_message(
                    message.chat.id, uid, "home", html, reply_markup
                )
    return await edit_ui_message(
        query.message.chat.id, query.message.message_id, html, reply_markup
    )

async def send_review_album(chat_id, assets, caption, caption_entities, reply_markup):
    """Send both identity images as one album, normalizing mixed photo/document uploads."""
    global API_CLIENT
    kinds = {asset["kind"] for asset in assets}
    media = []
    files = {}
    mixed = len(kinds) > 1
    for index, asset in enumerate(assets):
        item = {"type": "document" if mixed else asset["kind"], "media": asset["file_id"]}
        if mixed and asset["kind"] == "photo":
            info = await telegram_api("getFile", {"file_id": asset["file_id"]})
            if API_CLIENT is None:
                API_CLIENT = httpx.AsyncClient(timeout=httpx.Timeout(20.0))
            try:
                download = await API_CLIENT.get(
                    f"https://api.telegram.org/file/bot{TOKEN}/{info['file_path']}"
                )
                download.raise_for_status()
            except httpx.HTTPError as exc:
                # HTTPX exceptions include request URLs; the URL contains the
                # bot token, so never propagate or log the original exception.
                raise TelegramError(
                    f"Telegram file download failed: {type(exc).__name__}"
                ) from None
            attach_name = f"review_image_{index}"
            item["media"] = f"attach://{attach_name}"
            files[attach_name] = ("identity.jpg", download.content, "image/jpeg")
        if index == 0:
            item["caption"] = caption
            item["caption_entities"] = caption_entities
        media.append(item)
    if files:
        if API_CLIENT is None:
            API_CLIENT = httpx.AsyncClient(timeout=httpx.Timeout(20.0))
        try:
            response = await API_CLIENT.post(
                f"https://api.telegram.org/bot{TOKEN}/sendMediaGroup",
                data={"chat_id": str(chat_id), "media": json.dumps(media)},
                files=files,
            )
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            # HTTPX exceptions may contain the token-bearing request URL.
            raise TelegramError(
                f"Telegram media-group upload failed: {type(exc).__name__}"
            ) from None
        messages = telegram_result(data, getattr(response, "status_code", None))
    else:
        messages = await telegram_api("sendMediaGroup", {"chat_id": chat_id, "media": media})
    if not messages or len(messages) != len(assets):
        raise TelegramError("Telegram returned an incomplete review album.")
    message_ids = [message["message_id"] for message in messages]
    for message_id in message_ids:
        track_chat_message(chat_id, message_id)
    try:
        await telegram_api("editMessageReplyMarkup", {
            "chat_id": chat_id, "message_id": messages[0]["message_id"],
            "reply_markup": rich_reply_markup(reply_markup),
        })
    except TelegramError:
        # Album delivery is already successful. Preserve the review record and
        # provide a separate control message rather than orphaning the images.
        log.exception("Could not attach controls to review album in chat %s", chat_id)
        try:
            fallback = await send_ui_message(
                chat_id,
                "<h3>APPLICATION REVIEW</h3><p>Decision controls for the identity submission immediately above.</p>",
                reply_markup,
            )
            message_ids.append(fallback["message_id"])
        except TelegramError:
            # The admin queue remains the recovery path; never discard the
            # successfully delivered album merely because its keyboard failed.
            log.exception("Could not send fallback review controls in chat %s", chat_id)
    return message_ids


def acquire_worker_lock():
    """Enforce one production polling process per bot token using a session advisory lock."""
    if db.backend != "postgres":
        return
    acquired = db.execute(
        "SELECT pg_try_advisory_lock(?) AS acquired", (731942680114,)
    ).fetchone()
    if not acquired or not acquired["acquired"]:
        raise RuntimeError(
            "Another production worker already owns this bot's PostgreSQL advisory lock."
        )


def release_worker_lock():
    if db.backend == "postgres":
        db.execute("SELECT pg_advisory_unlock(?)", (731942680114,))


async def close_api_client(app):
    global API_CLIENT
    release_worker_lock()
    if API_CLIENT is not None:
        await API_CLIENT.aclose()
        API_CLIENT = None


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

    def transaction(self):
        """Return a backend-native transaction context for multi-write invariants."""
        return self.connection.transaction() if self.backend == "postgres" else self.connection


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
    f"""CREATE TABLE IF NOT EXISTS review_evidence (
        user_id {BIGINT} PRIMARY KEY, dob TEXT NOT NULL, assets TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    f"""CREATE TABLE IF NOT EXISTS sessions (
        user_id {BIGINT} PRIMARY KEY, stage TEXT NOT NULL, payload TEXT NOT NULL DEFAULT '{{}}',
        updated_at TEXT NOT NULL
    )""",
    "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    f"""CREATE TABLE IF NOT EXISTS user_profiles (
        user_id {BIGINT} PRIMARY KEY, first_name TEXT NOT NULL DEFAULT '',
        last_name TEXT NOT NULL DEFAULT '', username TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL
    )""",
    f"""CREATE TABLE IF NOT EXISTS chat_messages (
        chat_id {BIGINT} NOT NULL, message_id {BIGINT} NOT NULL,
        created_at TEXT NOT NULL, PRIMARY KEY(chat_id,message_id)
    )""",
    f"""CREATE TABLE IF NOT EXISTS deletion_tasks (
        id {ID_PRIMARY_KEY}, chat_id {BIGINT} NOT NULL, message_id {BIGINT} NOT NULL,
        reason TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT,
        created_at TEXT NOT NULL, next_attempt_at TEXT NOT NULL DEFAULT '', UNIQUE(chat_id,message_id)
    )""",
    f"""CREATE TABLE IF NOT EXISTS invite_links (
        user_id {BIGINT} PRIMARY KEY, invite_link TEXT NOT NULL, expires_at TEXT NOT NULL,
        updated_at TEXT NOT NULL, delivery_status TEXT NOT NULL DEFAULT 'pending',
        notification_status TEXT NOT NULL DEFAULT 'pending'
    )""",
    f"""CREATE TABLE IF NOT EXISTS community_removal_tasks (
        user_id {BIGINT} PRIMARY KEY, attempts INTEGER NOT NULL DEFAULT 0,
        last_error TEXT, created_at TEXT NOT NULL, next_attempt_at TEXT NOT NULL DEFAULT '',
        action TEXT NOT NULL DEFAULT 'remove'
    )""",
    f"""CREATE TABLE IF NOT EXISTS audit_events (
        id {ID_PRIMARY_KEY}, actor_id {BIGINT} NOT NULL, target_id {BIGINT} NOT NULL,
        event TEXT NOT NULL, detail TEXT, created_at TEXT NOT NULL
    )""",
]
for statement in schema:
    db.execute(statement)
db.execute("CREATE INDEX IF NOT EXISTS idx_users_status_updated_at ON users(status,updated_at)")
db.commit()

# Upgrade databases created by earlier bot versions.
if db.backend == "postgres":
    db.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS review_message_ids TEXT")
    db.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS keep_review INTEGER NOT NULL DEFAULT 0")
    db.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'application'")
    db.execute("ALTER TABLE invite_links ADD COLUMN IF NOT EXISTS delivery_status TEXT NOT NULL DEFAULT 'pending'")
    db.execute("ALTER TABLE invite_links ADD COLUMN IF NOT EXISTS notification_status TEXT NOT NULL DEFAULT 'pending'")
    db.execute("ALTER TABLE deletion_tasks ADD COLUMN IF NOT EXISTS next_attempt_at TEXT NOT NULL DEFAULT ''")
    db.execute("ALTER TABLE community_removal_tasks ADD COLUMN IF NOT EXISTS action TEXT NOT NULL DEFAULT 'remove'")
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
    if "notification_status" not in invite_cols:
        db.execute("ALTER TABLE invite_links ADD COLUMN notification_status TEXT NOT NULL DEFAULT 'pending'")
    deletion_cols = {r["name"] for r in db.execute("PRAGMA table_info(deletion_tasks)")}
    if "next_attempt_at" not in deletion_cols:
        db.execute("ALTER TABLE deletion_tasks ADD COLUMN next_attempt_at TEXT NOT NULL DEFAULT ''")
    removal_cols = {r["name"] for r in db.execute("PRAGMA table_info(community_removal_tasks)")}
    if "action" not in removal_cols:
        db.execute("ALTER TABLE community_removal_tasks ADD COLUMN action TEXT NOT NULL DEFAULT 'remove'")

# Create indexes only after all legacy columns have been upgraded.
db.execute("CREATE INDEX IF NOT EXISTS idx_deletion_tasks_retry ON deletion_tasks(attempts,next_attempt_at,id)")
db.execute("CREATE INDEX IF NOT EXISTS idx_community_removal_retry ON community_removal_tasks(attempts,next_attempt_at)")

# DOB is deliberately never retained in the permanent user record.
db.execute("UPDATE users SET dob=NULL")
db.commit()


def now():
    return datetime.now(timezone.utc).isoformat()


def record_profile(user):
    """Remember only public Telegram identity fields needed for name-based selection."""
    if not user:
        return
    db.execute(
        """INSERT INTO user_profiles(user_id,first_name,last_name,username,updated_at)
           VALUES(?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET
           first_name=excluded.first_name,last_name=excluded.last_name,
           username=excluded.username,updated_at=excluded.updated_at""",
        (
            user.id,
            getattr(user, "first_name", "") or "",
            getattr(user, "last_name", "") or "",
            getattr(user, "username", "") or "",
            now(),
        ),
    )
    db.commit()


def has_interacted_with_bot(uid):
    """A persisted Telegram profile is created only from a real user update or member event."""
    return db.execute(
        "SELECT 1 FROM user_profiles WHERE user_id=?",
        (uid,),
    ).fetchone() is not None


def member_label(uid):
    row = db.execute("SELECT first_name,last_name,username FROM user_profiles WHERE user_id=?", (uid,)).fetchone()
    if not row:
        return "Unidentified account"
    name = " ".join(part for part in (row["first_name"], row["last_name"]) if part).strip()
    username = f"@{row['username']}" if row["username"] else ""
    label = escape(name or username or "Unnamed Telegram account")
    return label + (f" · {escape(username)}" if name and username else "")


def track_chat_message(chat_id, message_id):
    if not chat_id or not message_id:
        return
    db.execute("INSERT INTO chat_messages(chat_id,message_id,created_at) VALUES(?,?,?) ON CONFLICT(chat_id,message_id) DO NOTHING",
               (chat_id, message_id, now()))
    db.commit()


async def track_incoming_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message, user, chat = update.effective_message, update.effective_user, update.effective_chat
    if not message or not user or not chat or chat.type != "private":
        return
    record_profile(user)
    track_chat_message(chat.id, message.message_id)


async def reset_private_chat(context, uid, command_message_id=None, preserve_message_id=None):
    """Delete every known message in this private chat and invalidate old UI references."""
    known = {int(row["message_id"]) for row in db.execute(
        "SELECT message_id FROM chat_messages WHERE chat_id=?", (uid,)).fetchall()}
    settings = db.execute("SELECT key,value FROM settings WHERE key LIKE ?", (f"ui_message:{uid}:%",)).fetchall()
    for row in settings:
        try:
            known.add(int(row["value"]))
        except (TypeError, ValueError):
            pass
    _, payload = get_session(uid)
    try:
        prompt_id = int(payload.get("prompt_message_id", 0))
        if prompt_id:
            known.add(prompt_id)
    except (TypeError, ValueError):
        pass
    if command_message_id:
        known.add(int(command_message_id))
    review_ids_by_applicant = {}
    review_owner_by_message = {}
    if uid == ADMIN_ID:
        pending = db.execute(
            "SELECT user_id,review_message_ids FROM users WHERE review_message_ids IS NOT NULL AND review_message_ids<>'[]'"
        ).fetchall()
        for row in pending:
            try:
                review_ids = [int(mid) for mid in json.loads(row["review_message_ids"] or "[]")]
            except (TypeError, ValueError, json.JSONDecodeError):
                review_ids = []
            review_ids_by_applicant[row["user_id"]] = review_ids
            for message_id in review_ids:
                review_owner_by_message[message_id] = row["user_id"]
                known.add(message_id)

    failed_review_ids = {applicant: [] for applicant in review_ids_by_applicant}
    for message_id in sorted(known, reverse=True):
        if preserve_message_id is not None and int(message_id) == int(preserve_message_id):
            continue
        applicant = review_owner_by_message.get(message_id)
        reason = f"review:{applicant}" if applicant is not None else "start_chat_reset"
        if applicant is not None:
            # Upgrade an existing generic reset task so permanent review-media
            # failures remain attributable and can be manually acknowledged.
            db.execute(
                "UPDATE deletion_tasks SET reason=? WHERE chat_id=? AND message_id=?",
                (reason, uid, message_id),
            )
            db.commit()
        deleted = await delete_message_tracked(context, uid, message_id, reason)
        if applicant is not None and not deleted:
            failed_review_ids[applicant].append(message_id)

    if uid == ADMIN_ID:
        # Keep references for any review media whose deletion failed. The
        # durable review:<applicant> task then supports retries and manual
        # acknowledgement after Telegram's 48-hour deletion limit.
        for applicant, original_ids in review_ids_by_applicant.items():
            current = db.execute(
                "SELECT review_message_ids FROM users WHERE user_id=?",
                (applicant,),
            ).fetchone()
            if not current:
                continue
            try:
                current_ids = [int(mid) for mid in json.loads(current["review_message_ids"] or "[]")]
            except (TypeError, ValueError, json.JSONDecodeError):
                current_ids = []
            original = set(original_ids)
            failed = set(failed_review_ids[applicant])
            remaining = [mid for mid in current_ids if mid not in original or mid in failed]
            db.execute(
                "UPDATE users SET review_message_ids=? WHERE user_id=?",
                (json.dumps(remaining), applicant),
            )
    if preserve_message_id is not None and uid == ADMIN_ID:
        db.execute(
            "DELETE FROM settings WHERE key LIKE ? AND key<>?",
            (f"ui_message:{uid}:%", f"ui_message:{uid}:home"),
        )
    else:
        db.execute("DELETE FROM settings WHERE key LIKE ?", (f"ui_message:{uid}:%",))
    db.commit()


def get_user(uid):
    return db.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()


def get_status(uid):
    row = get_user(uid)
    return row["status"] if row else "new"


def ensure_user(uid):
    """Create a default applicant row without overwriting a concurrent decision."""
    db.execute(
        "INSERT INTO users(user_id,status,dob,updated_at,review_message_ids,keep_review,source) "
        "VALUES(?,'new',NULL,?,'[]',0,'application') ON CONFLICT(user_id) DO NOTHING",
        (uid, now()),
    )
    db.commit()


def set_user(uid, status, review_ids=None, source=None):
    """Unconditional administrative/import write; interactive decisions use transition_user."""
    previous = get_user(uid)
    # Review evidence is never retained after a decision; legacy keep_review is ignored.
    keep = 0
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


def set_review_evidence(uid, dob, assets):
    """Persist the minimum review payload needed to reconstruct a pending application."""
    normalized = []
    for asset in assets:
        if asset.get("kind") not in ("photo", "document") or not asset.get("file_id"):
            raise ValueError("Invalid review evidence asset")
        normalized.append({"kind": asset["kind"], "file_id": asset["file_id"]})
    if not dob or len(normalized) != 2:
        raise ValueError("A review record requires DOB and exactly two identity images")
    db.execute(
        """INSERT INTO review_evidence(user_id,dob,assets,created_at) VALUES(?,?,?,?)
           ON CONFLICT(user_id) DO UPDATE SET dob=excluded.dob,
           assets=excluded.assets,created_at=excluded.created_at""",
        (uid, dob, json.dumps(normalized), now()),
    )
    db.commit()


def get_review_evidence(uid):
    row = db.execute("SELECT dob,assets FROM review_evidence WHERE user_id=?", (uid,)).fetchone()
    if not row:
        return None
    try:
        assets = json.loads(row["assets"] or "[]")
    except (TypeError, json.JSONDecodeError):
        return None
    if len(assets) != 2 or any(
        asset.get("kind") not in ("photo", "document") or not asset.get("file_id")
        for asset in assets
    ):
        return None
    return {"dob": row["dob"], "assets": assets}


def clear_review_evidence(uid):
    db.execute("DELETE FROM review_evidence WHERE user_id=?", (uid,))
    db.commit()


def queue_terminal_evidence_cleanup(uid, *, clear_applicant_session=True):
    """Record every known review deletion and purge local evidence; caller owns the transaction."""
    row = db.execute("SELECT review_message_ids FROM users WHERE user_id=?", (uid,)).fetchone()
    try:
        parsed = json.loads(row["review_message_ids"] or "[]") if row else []
        message_ids = parsed if isinstance(parsed, list) else []
    except (TypeError, json.JSONDecodeError):
        message_ids = []
    stamp = now()
    for message_id in message_ids:
        if type(message_id) is not int or message_id <= 0:
            continue
        db.execute(
            "INSERT INTO deletion_tasks(chat_id,message_id,reason,created_at,next_attempt_at) "
            "VALUES(?,?,?,?,?) ON CONFLICT(chat_id,message_id) DO UPDATE SET reason=excluded.reason",
            (ADMIN_ID, message_id, f"review:{uid}", stamp, stamp),
        )
    db.execute("DELETE FROM review_evidence WHERE user_id=?", (uid,))
    if clear_applicant_session:
        db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))


def reconcile_terminal_review_evidence():
    """Recover cleanup missed by pre-outbox account decisions, without touching active cases."""
    rows = db.execute(
        "SELECT user_id FROM users WHERE status NOT IN ('pending','submitting') "
        "AND (review_message_ids NOT IN ('[]','') OR user_id IN (SELECT user_id FROM review_evidence)) "
        "UNION SELECT e.user_id FROM review_evidence e "
        "WHERE NOT EXISTS (SELECT 1 FROM users u WHERE u.user_id=e.user_id)"
    ).fetchall()
    for row in rows:
        uid = row["user_id"]
        with db.transaction():
            current = db.execute("SELECT status FROM users WHERE user_id=?", (uid,)).fetchone()
            if current and current["status"] in ("pending", "submitting"):
                continue
            # An expired or withdrawn applicant may already be drafting a new case.
            queue_terminal_evidence_cleanup(
                uid, clear_applicant_session=bool(current and current["status"] in
                    ("approved", "rejected", "banned", "revoked", "unbanning")),
            )


def transition_user(uid, expected_status, new_status, review_ids=None):
    """Compare-and-set a workflow state; stale or duplicate actions cannot win."""
    with db.transaction():
        if review_ids is None:
            cursor = db.execute(
                "UPDATE users SET status=?,dob=NULL,updated_at=? WHERE user_id=? AND status=?",
                (new_status, now(), uid, expected_status),
            )
        else:
            cursor = db.execute(
                "UPDATE users SET status=?,dob=NULL,review_message_ids=?,updated_at=? "
                "WHERE user_id=? AND status=?",
                (new_status, json.dumps(review_ids), now(), uid, expected_status),
            )
        if cursor.rowcount != 1:
            return False
        if (expected_status == "pending" and new_status in ("approved", "rejected", "expired", "new")
                or expected_status == "submitting" and new_status == "new"):
            queue_terminal_evidence_cleanup(uid)
    return True

def audit(actor_id, target_id, event, detail=None):
    db.execute("INSERT INTO audit_events(actor_id,target_id,event,detail,created_at) VALUES(?,?,?,?,?)",
               (actor_id, target_id, event, detail, now()))
    db.commit()


def reapplication_cleanup_pending(uid):
    """All revocation, invitation, and review-media cleanup must finish first."""
    pending = db.execute(
        "SELECT 1 FROM community_removal_tasks WHERE user_id=? UNION ALL "
        "SELECT 1 FROM invite_links WHERE user_id=? UNION ALL "
        "SELECT 1 FROM deletion_tasks WHERE reason=? LIMIT 1",
        (uid, uid, f"review:{uid}"),
    ).fetchone()
    if pending:
        return True
    user = get_user(uid)
    try:
        review_ids = json.loads(user["review_message_ids"] or "[]") if user else []
    except (TypeError, json.JSONDecodeError):
        review_ids = []
    return bool(review_ids)


async def notify_reapplication_ready(context, uid):
    """Serialize readiness checks and delivery against concurrent account actions."""
    async with account_action_lock():
        return await _notify_reapplication_ready_locked(context, uid)


async def _notify_reapplication_ready_locked(context, uid):
    """Notify a revoked user once, but only after every removal artifact is gone."""
    if get_status(uid) != "revoked" or reapplication_cleanup_pending(uid):
        return False
    notification_key = f"reapplication_ready_notified:{uid}"
    if get_setting(notification_key):
        return False
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("Reapply for verification", callback_data="user:start")
    ]])
    try:
        await send_ui_message(
            uid,
            "<h2>YOU CAN REAPPLY</h2>"
            "<p>Your previous access removal is complete. You may now submit a fresh verification application.</p>",
            reply_markup=markup,
        )
    except Exception as exc:
        # Notification delivery must never interrupt privacy cleanup or the
        # maintenance loop. Leave the durable marker unset so the next sweep retries.
        log.warning("Could not notify revoked user %s that reapplication is ready: %s", uid, type(exc).__name__)
        return False
    set_setting(notification_key, now())
    audit(ADMIN_ID, uid, "reapplication_ready_notified")
    return True


def enqueue_deletion(chat_id, message_id, reason):
    db.execute("""INSERT INTO deletion_tasks(chat_id,message_id,reason,created_at,next_attempt_at)
                  VALUES(?,?,?,?,?) ON CONFLICT(chat_id,message_id) DO NOTHING""",
               (chat_id, message_id, reason, now(), now()))
    db.commit()


async def delete_message_api_tracked(chat_id, message_id, reason):
    """Delete a known bot message through the raw API and reconcile local tracking."""
    try:
        await telegram_api("deleteMessage", {"chat_id": chat_id, "message_id": int(message_id)})
    except BadRequest as exc:
        lowered = str(exc).lower()
        if "message to delete not found" not in lowered and "message not found" not in lowered:
            with db.transaction():
                db.execute(
                    "INSERT INTO deletion_tasks(chat_id,message_id,reason,created_at,next_attempt_at) "
                    "VALUES(?,?,?,?,?) ON CONFLICT(chat_id,message_id) DO UPDATE SET "
                    "reason=excluded.reason,next_attempt_at=excluded.next_attempt_at",
                    (chat_id, message_id, reason, now(), now()),
                )
            raise
    except TelegramError:
        with db.transaction():
            db.execute(
                "INSERT INTO deletion_tasks(chat_id,message_id,reason,created_at,next_attempt_at) "
                "VALUES(?,?,?,?,?) ON CONFLICT(chat_id,message_id) DO UPDATE SET "
                "reason=excluded.reason,next_attempt_at=excluded.next_attempt_at",
                (chat_id, message_id, reason, now(), now()),
            )
        raise
    with db.transaction():
        db.execute("DELETE FROM deletion_tasks WHERE chat_id=? AND message_id=?", (chat_id, message_id))
        db.execute("DELETE FROM chat_messages WHERE chat_id=? AND message_id=?", (chat_id, message_id))
    return True


async def delete_message_tracked(context, chat_id, message_id, reason):
    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
        with db.transaction():
            db.execute("DELETE FROM deletion_tasks WHERE chat_id=? AND message_id=?", (chat_id, message_id))
            db.execute("DELETE FROM chat_messages WHERE chat_id=? AND message_id=?", (chat_id, message_id))
        return True
    except BadRequest as exc:
        lowered = str(exc).lower()
        if "message to delete not found" in lowered or "message not found" in lowered:
            # Telegram confirms the target is already absent. Reconcile local
            # tracking as success so recovery does not mistake a deleted review
            # album for a still-visible message.
            with db.transaction():
                db.execute("DELETE FROM deletion_tasks WHERE chat_id=? AND message_id=?", (chat_id, message_id))
                db.execute("DELETE FROM chat_messages WHERE chat_id=? AND message_id=?", (chat_id, message_id))
            return True
        if reason.startswith("review:"):
            with db.transaction():
                db.execute(
                    "UPDATE deletion_tasks SET reason=?,next_attempt_at=? WHERE chat_id=? AND message_id=?",
                    (reason, now(), chat_id, message_id),
                )
        enqueue_deletion(chat_id, message_id, reason)
        log.warning("Deletion queued for retry (%s/%s): %s", chat_id, message_id, exc)
        return False
    except TelegramError as exc:
        if reason.startswith("review:"):
            with db.transaction():
                db.execute(
                    "UPDATE deletion_tasks SET reason=?,next_attempt_at=? WHERE chat_id=? AND message_id=?",
                    (reason, now(), chat_id, message_id),
                )
        enqueue_deletion(chat_id, message_id, reason)
        log.warning("Deletion queued for retry (%s/%s): %s", chat_id, message_id, exc)
        return False


async def retry_community_removals(context, limit=50, only_user_id=None):
    """Retry durable direct removals, revocations, permanent bans, and unbans."""
    query = (
        "SELECT user_id FROM community_removal_tasks "
        "WHERE attempts < ? AND (next_attempt_at='' OR next_attempt_at<=?)"
    )
    params = [MAX_DELETION_ATTEMPTS, now()]
    if only_user_id is not None:
        query += " AND user_id=?"
        params.append(only_user_id)
    query += " ORDER BY created_at LIMIT ?"
    params.append(limit)
    rows = db.execute(query, tuple(params)).fetchall()
    for row in rows:
        uid = row["user_id"]
        async with account_action_lock():
            current = db.execute(
                "SELECT attempts,action,next_attempt_at FROM community_removal_tasks WHERE user_id=?", (uid,)
            ).fetchone()
            if not current:
                continue
            scheduled = current["next_attempt_at"]
            if scheduled and datetime.fromisoformat(scheduled) > datetime.now(timezone.utc):
                continue
            action = current["action"] or "remove"
            current_status = get_status(uid)
            expected = "banned" if action == "ban" else "revoked"
            if action == "unban":
                if current_status == "banned":
                    db.execute("DELETE FROM community_removal_tasks WHERE user_id=?", (uid,))
                    db.commit()
                    continue
            elif action == "direct_remove":
                # An approval that wins before the retry makes this task obsolete.
                if current_status == "approved":
                    db.execute("DELETE FROM community_removal_tasks WHERE user_id=?", (uid,))
                    db.commit()
                    continue
            elif current_status != expected:
                db.execute("DELETE FROM community_removal_tasks WHERE user_id=?", (uid,))
                db.commit()
                continue

            invite_revoked = True
            invite = db.execute("SELECT invite_link FROM invite_links WHERE user_id=?", (uid,)).fetchone()
            if invite:
                try:
                    await context.bot.revoke_chat_invite_link(CHANNEL_ID, invite["invite_link"])
                    db.execute("DELETE FROM invite_links WHERE user_id=?", (uid,))
                except TelegramError as exc:
                    invite_revoked = False
                    log.warning("Outstanding invite for %s account %s still needs revocation: %s", action, uid, type(exc).__name__)

            succeeded = False
            error = None
            try:
                if action == "unban":
                    # An unban retry must never call ban_chat_member.
                    await context.bot.unban_chat_member(CHANNEL_ID, uid, only_if_banned=True)
                else:
                    await context.bot.ban_chat_member(CHANNEL_ID, uid)
                    if action != "ban":
                        await context.bot.unban_chat_member(CHANNEL_ID, uid, only_if_banned=True)
                succeeded = True
            except TelegramError as exc:
                error = exc

            with db.transaction():
                if succeeded and invite_revoked and (
                    (action == "unban" and current_status in ("unbanning", "revoked"))
                    or (action == "direct_remove" and current_status == "unbanning")
                ):
                    db.execute(
                        "UPDATE users SET status='new',dob=NULL,review_message_ids='[]',keep_review=0,updated_at=?,source='unbanned' WHERE user_id=? AND status IN ('unbanning','revoked')",
                        (now(), uid),
                    )
                    db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
                    queue_user_status_notice(uid, "reinstated")
                if succeeded and invite_revoked:
                    db.execute("DELETE FROM community_removal_tasks WHERE user_id=?", (uid,))
            if succeeded and invite_revoked:
                if action == "direct_remove":
                    audit(ADMIN_ID, uid, "unauthorized_direct_join_removed")
            else:
                attempts = current["attempts"] + 1
                delay = min(3600, 60 * (2 ** min(attempts - 1, 6)))
                retry_at = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
                reason = type(error).__name__ if error else "InviteRevocationPending"
                db.execute(
                    "UPDATE community_removal_tasks SET attempts=?,last_error=?,next_attempt_at=? WHERE user_id=?",
                    (attempts, reason, retry_at, uid),
                )
                log.error("%s cleanup for %s remains queued; retry %s/%s scheduled.", action, uid, attempts, MAX_DELETION_ATTEMPTS)
                if action in ("direct_remove", "remove", "ban") and attempts in (1, MAX_DELETION_ATTEMPTS):
                    try:
                        label = "permanent ban" if action == "ban" else "community removal"
                        await send_ui_message(
                            ADMIN_ID,
                            "<h2>COMMUNITY ACCESS ENFORCEMENT NEEDS ATTENTION</h2>"
                            f"<p>Account <code>{uid}</code> could not complete its {label} automatically.</p>"
                            f"<p>Retry {attempts} of {MAX_DELETION_ATTEMPTS}. Check the member list and bot permissions.</p>"
                            f"<footer>Action: {escape(action)} · {escape(reason)}</footer>",
                        )
                    except TelegramError:
                        log.exception("Could not alert administrator about failed %s for %s", action, uid)
            db.commit()
            if succeeded and invite_revoked and action in ("unban", "direct_remove") and get_status(uid) == "new":
                await deliver_user_status_notice(uid, "reinstated")

    # Sweep eligible revoked users as well as the task just retried. This also
    # catches successful cleanup after a restart and retries failed notifications.
    ready_query = "SELECT u.user_id FROM users u WHERE u.status='revoked'"
    ready_params = ()
    if only_user_id is not None:
        ready_query += " AND u.user_id=?"
        ready_params = (only_user_id,)
    ready_users = db.execute(ready_query, ready_params).fetchall()
    for ready in ready_users:
        await notify_reapplication_ready(context, ready["user_id"])

def complete_deletion_task(row):
    """Atomically reconcile the outbox, chat index, and review references."""
    with db.transaction():
        db.execute("DELETE FROM deletion_tasks WHERE id=?", (row["id"],))
        db.execute(
            "DELETE FROM chat_messages WHERE chat_id=? AND message_id=?",
            (row["chat_id"], row["message_id"]),
        )
        if row["reason"].startswith("review:"):
            try:
                applicant = int(row["reason"].split(":", 1)[1])
                user_row = get_user(applicant)
                if user_row:
                    refs = json.loads(user_row["review_message_ids"] or "[]")
                    refs = [mid for mid in refs if int(mid) != int(row["message_id"])]
                    db.execute(
                        "UPDATE users SET review_message_ids=? WHERE user_id=?",
                        (json.dumps(refs), applicant),
                    )
            except (ValueError, TypeError, json.JSONDecodeError):
                log.exception("Could not reconcile deleted review message %s", row["message_id"])


async def retry_deletions(context, limit=100):
    rows = db.execute(
        "SELECT id,chat_id,message_id,reason,attempts FROM deletion_tasks "
        "WHERE attempts < ? AND (next_attempt_at='' OR next_attempt_at<=?) "
        "ORDER BY id LIMIT ?",
        (MAX_DELETION_ATTEMPTS, now(), limit),
    ).fetchall()
    for row in rows:
        try:
            await context.bot.delete_message(chat_id=row["chat_id"], message_id=row["message_id"])
        except BadRequest as exc:
            lowered = str(exc).lower()
            if "message to delete not found" in lowered or "message not found" in lowered:
                complete_deletion_task(row)
                continue
            with db.transaction():
                record_deletion_failure(row, exc)
            if row["reason"] == "applicant_identity_upload" and (
                "48 hours" in lowered or "48-hour" in lowered
            ):
                try:
                    await send_ui_message(
                        row["chat_id"],
                        "<h2>PRIVACY ACTION REQUIRED</h2>"
                        "<p>Telegram no longer allows the bot to delete one of your older ID or selfie messages. "
                        "Please delete that upload manually from this private chat.</p>"
                        "<p>Your verification status is unchanged.</p>",
                    )
                except TelegramError:
                    log.exception("Could not notify applicant %s about an old identity upload", row["chat_id"])
        except TelegramError as exc:
            lowered = str(exc).lower()
            with db.transaction():
                record_deletion_failure(row, exc)
            if row["reason"] == "applicant_identity_upload" and (
                "48 hours" in lowered or "48-hour" in lowered
            ):
                try:
                    await send_ui_message(
                        row["chat_id"],
                        "<h2>PRIVACY ACTION REQUIRED</h2>"
                        "<p>Telegram no longer allows the bot to delete one of your older ID or selfie messages. "
                        "Please delete that upload manually from this private chat.</p>"
                        "<p>Your verification status is unchanged.</p>",
                    )
                except TelegramError:
                    log.exception("Could not notify applicant %s about an old identity upload", row["chat_id"])
        else:
            complete_deletion_task(row)


def record_deletion_failure(row, error):
    error_text = str(error)[:500]
    lowered = error_text.lower()
    attempts = row["attempts"] + 1
    # Telegram explicitly refuses private-chat deletion after 48 hours. Retrying
    # that task cannot succeed; surface it for administrator action immediately.
    if "48 hours" in lowered or "48-hour" in lowered:
        attempts = MAX_DELETION_ATTEMPTS
    delay_seconds = min(3600, 60 * (2 ** min(attempts - 1, 6)))
    retry_at = (datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)).isoformat()
    db.execute(
        "UPDATE deletion_tasks SET attempts=?,last_error=?,next_attempt_at=? WHERE id=?",
        (attempts, error_text, retry_at, row["id"]),
    )
    if attempts >= MAX_DELETION_ATTEMPTS:
        log.error("Deletion task %s exhausted automatic retries; administrator action is required.",
                  row["id"])


def expire_sessions(hours=24):
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    cur = db.execute("DELETE FROM sessions WHERE updated_at < ?", (cutoff,))
    db.execute("DELETE FROM invite_links WHERE expires_at < ?", (now(),))
    db.execute("DELETE FROM audit_events WHERE created_at < ?", ((datetime.now(timezone.utc) - timedelta(days=365)).isoformat(),))
    db.commit()
    if db.backend == "sqlite":
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return cur.rowcount


def admin_dashboard_lock():
    """Return the dashboard serialization lock for the current event loop."""
    global ADMIN_DASHBOARD_LOCK, ADMIN_DASHBOARD_LOCK_LOOP
    loop = asyncio.get_running_loop()
    if ADMIN_DASHBOARD_LOCK is None or ADMIN_DASHBOARD_LOCK_LOOP is not loop:
        ADMIN_DASHBOARD_LOCK = asyncio.Lock()
        ADMIN_DASHBOARD_LOCK_LOOP = loop
    return ADMIN_DASHBOARD_LOCK


SUBMISSION_LOCKS = {}
SUBMISSION_LOCKS_LOOP = None


def submission_lock(uid):
    """Return a per-applicant submission lock for the active event loop."""
    global SUBMISSION_LOCKS, SUBMISSION_LOCKS_LOOP
    loop = asyncio.get_running_loop()
    if SUBMISSION_LOCKS_LOOP is not loop:
        SUBMISSION_LOCKS = {}
        SUBMISSION_LOCKS_LOOP = loop
    if uid not in SUBMISSION_LOCKS:
        SUBMISSION_LOCKS[uid] = asyncio.Lock()
    return SUBMISSION_LOCKS[uid]


def is_admin(uid):
    return uid == ADMIN_ID


def get_setting(key):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def set_setting(key, value):
    db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, str(value)))
    db.commit()

async def disable_message_keyboard(chat_id, message_id):
    """Remove inline controls before a dashboard is retired or replaced."""
    try:
        await telegram_api("editMessageReplyMarkup", {
            "chat_id": chat_id, "message_id": int(message_id),
            "reply_markup": {"inline_keyboard": []},
        })
        return True
    except TelegramError as exc:
        lowered = str(exc).lower()
        if ("message is not modified" in lowered
                or "message to edit not found" in lowered
                or "message not found" in lowered
                or "message can't be edited" in lowered):
            return False
        raise


async def upsert_ui_message(chat_id, uid, purpose, html, reply_markup=None):
    """Maintain one editable top-level UI message per user and purpose."""
    key = f"ui_message:{uid}:{purpose}"
    existing = get_setting(key)
    if existing:
        try:
            await edit_ui_message(chat_id, int(existing), html, reply_markup)
            db.execute(
                "DELETE FROM deletion_tasks WHERE chat_id=? AND message_id=?",
                (chat_id, int(existing)),
            )
            db.commit()
            return int(existing)
        except TelegramError as exc:
            if "message is not modified" in str(exc).lower():
                db.execute(
                    "DELETE FROM deletion_tasks WHERE chat_id=? AND message_id=?",
                    (chat_id, int(existing)),
                )
                db.commit()
                return int(existing)
            log.info("Retiring stale UI message %s for %s", existing, key)
            # A replacement dashboard must never coexist with an old live keyboard.
            # Disable its buttons first; if that cannot be confirmed, fail closed.
            try:
                await disable_message_keyboard(chat_id, int(existing))
            except TelegramError:
                enqueue_deletion(chat_id, int(existing), f"ui:{uid}:{purpose}")
                raise TelegramError(
                    "The previous dashboard could not be safely disabled; refusing to create a duplicate."
                ) from None
            try:
                await delete_message_api_tracked(chat_id, int(existing), f"ui:{uid}:{purpose}")
            except TelegramError as exc:
                if "48 hours" in str(exc).lower() or "48-hour" in str(exc).lower():
                    # Telegram's deletion window has elapsed. Reuse the known
                    # bot-owned message as the replacement instead of creating
                    # a second visible interface.
                    await edit_ui_message(chat_id, int(existing), html, reply_markup)
                    with db.transaction():
                        db.execute(
                            "DELETE FROM deletion_tasks WHERE chat_id=? AND message_id=?",
                            (chat_id, int(existing)),
                        )
                    return int(existing)
                # Do not create a replacement while the previous interface is
                # still visible. Its keyboard is disabled and deletion is queued.
                raise TelegramError(
                    "The previous interface could not be removed; refusing to create a duplicate."
                ) from None
    sent = await send_ui_message(chat_id, html, reply_markup)
    set_setting(key, sent["message_id"])
    return sent["message_id"]

async def replace_user_dashboard(chat_id, uid, html, reply_markup=None):
    """Replace the applicant dashboard for a status notification, not ordinary navigation."""
    key = f"ui_message:{uid}:home"
    existing = get_setting(key)
    if existing:
        message_id = int(existing)
        try:
            await disable_message_keyboard(chat_id, message_id)
        except TelegramError:
            # Preserve Telegram's original error so the delivery layer can
            # distinguish permanent rejections (403/blocked chat) from transient
            # failures. Replacing it with a generic message makes permanent
            # failures retry forever.
            raise
        try:
            await delete_message_api_tracked(chat_id, message_id, f"ui:{uid}:home")
        except TelegramError as exc:
            lowered = str(exc).lower()
            if "48 hours" in lowered or "48-hour" in lowered:
                # Telegram's 48-hour limit makes deletion impossible. Reuse the
                # old message rather than leave two dashboards in the chat.
                await edit_ui_message(chat_id, message_id, html, reply_markup)
                with db.transaction():
                    db.execute("DELETE FROM deletion_tasks WHERE chat_id=? AND message_id=?", (chat_id, message_id))
                return message_id
            # Preserve the original Telegram rejection for classification by
            # deliver_user_status_notice; do not turn a permanent 403 into a
            # retryable generic failure.
            raise
        db.execute("DELETE FROM settings WHERE key=?", (key,))
        db.commit()
    try:
        sent = await send_ui_message(chat_id, html, reply_markup)
    except TelegramError as exc:
        if "Telegram API request failed:" in str(exc):
            # Telegram may have accepted sendMessage before the network timed out.
            # Do not auto-send a second copy; /start can reconstruct the dashboard.
            raise TelegramError("STATUS_NOTICE_DELIVERY_AMBIGUOUS") from None
        raise
    set_setting(key, sent["message_id"])
    return sent["message_id"]


def is_permanent_status_notice_delivery_error(exc):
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


def queue_user_status_notice(uid, status):
    """Queue within the caller's status-transition transaction; never commit here."""
    db.execute(
        "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO NOTHING",
        (f"user_status_notice:{uid}:{status}", "pending"),
    )


async def deliver_user_status_notice(uid, status):
    """Use the canonical applicant dashboard as the ban/reinstatement notification."""
    notice_key = f"user_status_notice:{uid}:{status}"
    if status == "banned" and get_status(uid) != "banned":
        db.execute("DELETE FROM settings WHERE key=?", (notice_key,))
        db.commit()
        return False
    if status == "reinstated" and get_status(uid) != "new":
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

    if get_setting(notice_key) in ("sent", "sending"):
        return False
    set_setting(notice_key, "sending")
    try:
        await replace_user_dashboard(uid, uid, html, markup)
    except Exception as exc:
        # Telegram's explicit API rejection is retryable. A network timeout while
        # sendMessage is in flight is ambiguous, so keep 'sending' and avoid a
        # duplicate notification that Telegram may already have delivered.
        if "STATUS_NOTICE_DELIVERY_AMBIGUOUS" in str(exc):
            # Telegram may have accepted the message; retrying could duplicate it.
            pass
        elif is_permanent_status_notice_delivery_error(exc):
            # A 403 / nonexistent private chat cannot be fixed by a timer. Keep
            # a terminal state until the user opens the bot; /start then renders
            # the current account state directly in the canonical dashboard.
            set_setting(notice_key, "undeliverable")
        else:
            set_setting(notice_key, "pending")
        log.warning("Could not deliver %s notice to user %s: %s", status, uid, type(exc).__name__)
        return False
    set_setting(notice_key, "sent")
    return True


async def retry_pending_user_status_notices():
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
        async with account_action_lock():
            await deliver_user_status_notice(uid, parts[2])



async def cleanup_legacy_admin_dashboards(chat_id):
    """Remove pre-singleton admin keyboards once, preserving pending review controls."""
    marker = "admin_dashboard_cleanup_v1"
    if get_setting(marker):
        return

    current_id = get_setting(f"ui_message:{ADMIN_ID}:home")
    protected_ids = set()
    pending = db.execute(
        "SELECT review_message_ids FROM users WHERE review_message_ids IS NOT NULL AND review_message_ids<>'[]'"
    ).fetchall()
    for row in pending:
        try:
            protected_ids.update(int(mid) for mid in json.loads(row["review_message_ids"] or "[]"))
        except (TypeError, ValueError, json.JSONDecodeError):
            continue

    messages = db.execute(
        "SELECT message_id FROM chat_messages WHERE chat_id=? ORDER BY message_id",
        (chat_id,),
    ).fetchall()
    for row in messages:
        message_id = int(row["message_id"])
        if str(message_id) == str(current_id) or message_id in protected_ids:
            continue
        queued = db.execute(
            "SELECT reason FROM deletion_tasks WHERE chat_id=? AND message_id=?",
            (chat_id, message_id),
        ).fetchone()
        if queued and queued["reason"] == "legacy_admin_dashboard":
            try:
                await delete_message_api_tracked(chat_id, message_id, "legacy_admin_dashboard")
            except TelegramError:
                raise TelegramError(
                    "A legacy admin interface is still awaiting deletion; refusing to create a duplicate dashboard."
                ) from None
            continue
        try:
            # Telegram returns "message is not modified" for messages without
            # a keyboard. Such messages are ordinary chat content, not dashboards.
            keyboard_removed = await disable_message_keyboard(chat_id, message_id)
            if not keyboard_removed:
                continue
        except TelegramError as exc:
            lowered = str(exc).lower()
            if any(phrase in lowered for phrase in (
                "message is not modified", "message to edit not found",
                "message not found", "message can't be edited",
            )):
                continue
            # We cannot know whether this message had a keyboard: chat_messages
            # also contains incoming admin messages and ordinary notifications.
            # Never queue an unclassified message for deletion on an inspection error.
            # Fail closed and retry the inspection on the next dashboard trigger.
            raise TelegramError(
                "Could not safely inspect a possible legacy admin interface; refusing to create another dashboard."
            ) from None
        try:
            await delete_message_api_tracked(chat_id, message_id, "legacy_admin_dashboard")
        except TelegramError as exc:
            if "48 hours" in str(exc).lower() or "48-hour" in str(exc).lower():
                # Telegram will not delete old messages. The keyboard is already
                # disabled, so replace the stale dashboard text with a neutral
                # notice and continue; it is no longer an active interface.
                await edit_ui_message(
                    chat_id,
                    message_id,
                    "<h3>PREVIOUS DASHBOARD REPLACED</h3><p>Use /start to open the current dashboard.</p>",
                )
                with db.transaction():
                    db.execute(
                        "DELETE FROM deletion_tasks WHERE chat_id=? AND message_id=?",
                        (chat_id, message_id),
                    )
                continue
            raise TelegramError(
                "A legacy admin interface could not be removed; refusing to create a duplicate dashboard."
            ) from None

    set_setting(marker, now())


async def upsert_admin_dashboard(chat_id, html, reply_markup=None):
    """Serialize all admin dashboard creation through one canonical message slot."""
    async with admin_dashboard_lock():
        await cleanup_legacy_admin_dashboards(chat_id)
        return await upsert_ui_message(chat_id, ADMIN_ID, "home", html, reply_markup)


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
    if status in ("banned", "unbanning"):
        return InlineKeyboardMarkup([])
    buttons = []
    if status in ("new", "expired") or (status == "revoked" and not reapplication_cleanup_pending(uid)):
        buttons.append([InlineKeyboardButton(
            "Reapply for verification" if status == "revoked" else ("Continue verification" if stage else "Start verification"),
            callback_data="user:start" if status == "revoked" else ("user:resume" if stage else "user:start"))])
    buttons.append([InlineKeyboardButton("Application status", callback_data="user:status")])
    if status == "pending":
        buttons.append([InlineKeyboardButton("Withdraw request", callback_data="user:delete")])
    return InlineKeyboardMarkup(buttons)


def admin_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Review queue", callback_data="admin:pending:0"),
         InlineKeyboardButton("Member status", callback_data="admin:status")],
        [InlineKeyboardButton("Approved accounts", callback_data="admin:approved:0"),
         InlineKeyboardButton("Revoke access", callback_data="admin:revoke")],
        [InlineKeyboardButton("Ban member", callback_data="admin:ban"),
         InlineKeyboardButton("Unban member", callback_data="admin:unban")],
        [InlineKeyboardButton("Activity log", callback_data="admin:audit"),
         InlineKeyboardButton("Statistics", callback_data="admin:stats")],
        [InlineKeyboardButton("Retry privacy cleanup", callback_data="admin:cleanup")],
    ])


def cancel_button():
    return InlineKeyboardMarkup([[InlineKeyboardButton("Cancel", callback_data="user:cancel")]])


def dob_year_markup(page=2):
    current_year = local_community_date().year
    page = max(0, min(int(page), 12))
    newest = current_year - page * 10
    years = [newest - offset for offset in range(10) if newest - offset >= current_year - 120]
    rows = [
        [InlineKeyboardButton(str(year), callback_data=f"user:dobyear:{year}:{page}")
         for year in years[index:index + 5]]
        for index in range(0, len(years), 5)
    ]
    navigation = []
    if page > 0:
        navigation.append(InlineKeyboardButton("Newer", callback_data=f"user:dobyears:{page - 1}"))
    if newest - 10 >= current_year - 120:
        navigation.append(InlineKeyboardButton("Older", callback_data=f"user:dobyears:{page + 1}"))
    if navigation:
        rows.append(navigation)
    rows.append([InlineKeyboardButton("Cancel", callback_data="user:cancel")])
    return InlineKeyboardMarkup(rows)


def dob_month_markup(year, page=2):
    names = list(calendar.month_name)[1:]
    rows = [
        [InlineKeyboardButton(names[index], callback_data=f"user:dobmonth:{index + 1}")
         for index in range(start, min(start + 3, 12))]
        for start in range(0, 12, 3)
    ]
    rows.append([InlineKeyboardButton("Back", callback_data=f"user:dobyears:{page}"),
                 InlineKeyboardButton("Cancel", callback_data="user:cancel")])
    return InlineKeyboardMarkup(rows)


def dob_day_markup(year, month, page=2):
    days = calendar.monthrange(year, month)[1]
    rows = [
        [InlineKeyboardButton(str(day), callback_data=f"user:dobday:{day}")
         for day in range(start, min(start + 7, days + 1))]
        for start in range(1, days + 1, 7)
    ]
    rows.append([InlineKeyboardButton("Back", callback_data="user:dobbackmonth"),
                 InlineKeyboardButton("Cancel", callback_data="user:cancel")])
    return InlineKeyboardMarkup(rows)


def dob_year_text():
    return "<h2>01 / 03</h2><h3>DATE OF BIRTH</h3><p>Select your birth year.</p>"


def dob_month_text(year):
    return f"<h2>01 / 03</h2><h3>DATE OF BIRTH</h3><p>Select your birth month · <b>{year}</b></p>"


def dob_day_text(year, month):
    return (f"<h2>01 / 03</h2><h3>DATE OF BIRTH</h3>"
            f"<p>Select your birth day · <b>{calendar.month_name[month]} {year}</b></p>")


async def edit_prompt(context, uid, payload, text, reply_markup=None):
    """Keep applicant progress in one editable bot message; recreate it if Telegram removed it."""
    message_id = payload.get("prompt_message_id")
    if message_id:
        try:
            await edit_ui_message(uid, message_id, text, reply_markup)
            return message_id
        except TelegramError as exc:
            if "message is not modified" in str(exc).lower():
                return message_id
            log.info("Applicant prompt %s could not be edited; sending a replacement.", message_id)
            await delete_message_tracked(context, uid, int(message_id), "replaced_applicant_prompt")
    message = await send_ui_message(uid, text, reply_markup)
    payload["prompt_message_id"] = message["message_id"]
    return message["message_id"]


def consent_text():
    return (
        "<h2>THE BUS STOP</h2>"
        "<p><b>PRIVATE COMMUNITY · 21+</b></p>"
        "<p>Access is limited to adults aged 21 or over.</p>"
        "<hr/>"
        "<h3>Before you begin</h3>"
        "<ul><li>Your date of birth</li>"
        "<li>The front of your driver's license</li>"
        "<li>A selfie showing your face</li></ul>"
        "<p>Your materials go directly to the administrator for manual review.</p>"
        "<p>Unfinished and pending applications expire after 24 hours. After a decision or withdrawal, "
        "the bot removes stored application evidence and requests deletion of the Telegram messages.</p>"
        "<p>Telegram limits bot-side deletion to 48 hours. Delete older uploads from this chat yourself. "
        "Removal cannot erase screenshots, saved copies, or provider backups.</p>"
        "<p>Use Withdraw request while pending. For other removal requests, contact the community administrator privately "
        "through the same contact that gave you this bot link. Do not send your ID again.</p>"
        "<footer>Continue only if you agree to submit these materials.</footer>"
    )


def consent_markup():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Continue", callback_data="user:consent")],
        [InlineKeyboardButton("Cancel", callback_data="user:cancel")],
    ])


def admin_back():
    return InlineKeyboardMarkup([[InlineKeyboardButton("Back", callback_data="admin:home")]])


async def send_home(message, uid, edit=False):
    if is_admin(uid):
        counts = {r["status"]: r["n"] for r in db.execute(
            "SELECT status,COUNT(*) n FROM users GROUP BY status").fetchall()}
        text = (
            "<h2>THE BUS STOP</h2><p><b>CONTROL</b> · ACCESS MANAGEMENT</p>"
            "<hr/>"
            f"<p><b>{counts.get('pending', 0)}</b> awaiting review</p>"
            f"<p><b>{counts.get('approved', 0)}</b> approved accounts</p>"
            "<footer>Select a workspace action.</footer>"
        )
    else:
        status = get_status(uid)
        stage, _ = get_session(uid)
        if status == "expired":
            text = (
                "<h2>APPLICATION EXPIRED</h2>"
                "<p>Your previous application expired before submission.</p>"
                "<p>You can start a new verification application.</p>"
            )
        elif stage:
            text = (
                "<h2>VERIFICATION IN PROGRESS</h2>"
                "<p>Your application has not been submitted yet.</p>"
                "<p>Continue where you left off.</p>"
            )
        else:
            text = (
                "<h2>VERIFICATION NOT STARTED</h2>"
                "<p>You have not submitted a verification application.</p>"
                "<p>Start verification when you are ready.</p>"
            )
    if edit:
        target = message.message if hasattr(message, "message") else message
        if is_admin(uid) and hasattr(message, "from_user"):
            await edit_query(message, text, main_menu(uid))
        else:
            await edit_ui_message(target.chat.id, target.message_id, text, main_menu(uid))
            set_setting(f"ui_message:{uid}:home", target.message_id)
    elif is_admin(uid):
        await upsert_admin_dashboard(message.chat.id, text, main_menu(uid))
    else:
        await upsert_ui_message(message.chat.id, uid, "home", text, main_menu(uid))


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        await send_ui_message(update.effective_chat.id, "<h3>OPEN THE BOT PRIVATELY</h3><p>This verification flow only works in a private chat.</p>")
        return
    uid = update.effective_user.id
    record_profile(update.effective_user)
    if is_admin(uid):
        # Serialize refresh against every other dashboard trigger. Disable and
        # delete the previous dashboard before its replacement can be created.
        async with admin_dashboard_lock():
            dashboard_id = get_setting(f"ui_message:{uid}:home")
            preserve_dashboard_id = (
                int(dashboard_id) if isinstance(dashboard_id, (str, int)) and str(dashboard_id).isdigit()
                else None
            )
            if preserve_dashboard_id is not None:
                await disable_message_keyboard(update.effective_chat.id, preserve_dashboard_id)
            await reset_private_chat(
                context, uid, update.effective_message.message_id,
                preserve_message_id=preserve_dashboard_id,
            )
        clear_session(uid)
        await send_home(update.effective_message, uid)
        return
    async with account_action_lock():
        await reset_private_chat(context, uid, update.effective_message.message_id)
        status = get_status(uid)
        if status == "pending":
            await upsert_ui_message(update.effective_chat.id, uid, "home",
                "<h2>REQUEST RECEIVED</h2><p>Your submission is being reviewed by the administrator.</p>",
                reply_markup=main_menu(uid))
        elif status == "submitting":
            await upsert_ui_message(update.effective_chat.id, uid, "home",
                "<h2>SUBMISSION PROCESSING</h2><p>Your materials are being delivered for review.</p>",
                reply_markup=main_menu(uid))
        elif status == "approved":
            invite = db.execute(
                "SELECT invite_link,expires_at,delivery_status FROM invite_links WHERE user_id=?",
                (uid,),
            ).fetchone()
            delivery = invite["delivery_status"] if invite else "pending"
            if invite and delivery == "sent" and datetime.fromisoformat(invite["expires_at"]) > datetime.now(timezone.utc):
                message = (
                    "<h2>VERIFICATION APPROVED</h2>"
                    "<p>Your verification has been approved.</p>"
                    "<p>You are authorized to request access to the channel using the private invitation below.</p>"
                    "<footer>This private invitation expires in 24 hours.</footer>"
                )
                markup = InlineKeyboardMarkup([[
                    InlineKeyboardButton("REQUEST CHANNEL ACCESS", url=invite["invite_link"])
                ]])
            elif delivery == "manual":
                message = "<h2>VERIFICATION APPROVED</h2><p>Your verification is approved. Contact the administrator for your private channel invitation.</p>"
                markup = None
            else:
                message = "<h2>VERIFICATION APPROVED</h2><p>Your verification is approved, but the private invitation is not currently available. Contact the administrator.</p>"
                markup = None
            await upsert_ui_message(update.effective_chat.id, uid, "home", message, reply_markup=markup)
        elif status == "revoked":
            if reapplication_cleanup_pending(uid):
                message = "<h2>ACCESS REVOKED</h2><p>We will message you when removal and privacy cleanup are complete and you can submit a fresh verification application.</p>"
            else:
                message = "<h2>ACCESS REVOKED</h2><p>Removal and privacy cleanup are complete. You may submit a fresh verification application using the button below.</p>"
            await upsert_ui_message(update.effective_chat.id, uid, "home", message, reply_markup=main_menu(uid))
        elif status in ("rejected", "banned", "unbanning"):
            message = {
                "rejected": "<h2>APPLICATION NOT APPROVED</h2><p>You may contact the administrator if you believe this is an error.</p>",
                "banned": "<h2>ACCOUNT BANNED</h2><p>Your account is permanently blocked. You cannot submit a verification application or request access.</p>",
                "unbanning": "<h2>UNBAN PROCESSING</h2><p>Your Telegram ban is being removed. Verification remains unavailable until the process finishes.</p>",
                "expired": "<h2>APPLICATION EXPIRED</h2><p>You can submit a new application.</p>"
            }[status]
            await upsert_ui_message(update.effective_chat.id, uid, "home", message, reply_markup=main_menu(uid))
        else:
            if context.args and context.args[0] == "verify":
                _, old_payload = get_session(uid)
                old_prompt = old_payload.get("prompt_message_id")
                clear_session(uid)
                if old_prompt:
                    try:
                        await edit_ui_message(uid, int(old_prompt), consent_text(), consent_markup())
                        prompt_id = int(old_prompt)
                    except TelegramError:
                        await delete_message_tracked(context, uid, int(old_prompt), "replaced_applicant_prompt")
                        prompt = await send_ui_message(uid, consent_text(), consent_markup())
                        prompt_id = prompt["message_id"]
                else:
                    prompt_id = await upsert_ui_message(uid, uid, "home", consent_text(), consent_markup())
                save_session(uid, "consent", {"prompt_message_id": prompt_id})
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
    # Remove only the IDs this cleanup actually owned. A new submission may
    # have appended different review IDs while Telegram deletion was in flight.
    current = get_user(uid)
    if current:
        try:
            current_ids = json.loads(current["review_message_ids"] or "[]")
        except (TypeError, json.JSONDecodeError):
            current_ids = []
        remaining = [mid for mid in current_ids if mid not in ids]
        remaining.extend(mid for mid in failed if mid not in remaining)
        db.execute(
            "UPDATE users SET review_message_ids=?,updated_at=? WHERE user_id=?",
            (json.dumps(remaining), now(), uid),
        )
        db.commit()
    return failed


def claim_expiration_and_queue_cleanup(uid):
    """Atomically claim expiry and persist all review deletions before any API call."""
    return transition_user(uid, "pending", "expired")


async def restore_review_evidence(context, uid):
    """Rebuild a pending applicant's review album under the account-action lock."""
    async with account_action_lock():
        row = get_user(uid)
        if not row or row["status"] != "pending":
            return False
        try:
            existing_ids = json.loads(row["review_message_ids"] or "[]")
        except (TypeError, json.JSONDecodeError):
            existing_ids = []
        if existing_ids:
            tracked = {
                int(item["message_id"]) for item in db.execute(
                    "SELECT message_id FROM chat_messages WHERE chat_id=?", (ADMIN_ID,)
                ).fetchall()
            }
            if all(int(mid) in tracked for mid in existing_ids):
                return True
        evidence = get_review_evidence(uid)
        if not evidence:
            return False
        user = db.execute("SELECT first_name,last_name,username FROM user_profiles WHERE user_id=?", (uid,)).fetchone()
        name = " ".join(part for part in (user["first_name"], user["last_name"]) if part) if user else "Unknown applicant"
        username = "@" + user["username"] if user and user["username"] else "(no username)"
        review_html = (
            "<b>NEW APPLICATION · RESTORED</b>\n"
            + "CASE ID · <code>" + str(uid) + "</code>\n"
            + escape(name) + "\n"
            + escape(username) + "\n"
            + "DOB · <code>" + escape(evidence["dob"]) + "</code>\n"
            + "<i>Manual review only · authenticity and liveness are not verified.</i>"
        )
        caption, caption_entities = rich_content(review_html)
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("Approve", callback_data=f"admin:approve:{uid}"),
             InlineKeyboardButton("Reject", callback_data=f"admin:reject:{uid}")],
        ])
        message_ids = await send_review_album(
            ADMIN_ID, evidence["assets"], caption, caption_entities, keyboard
        )
        # The lock serializes restoration against approval, rejection, and revocation.
        # Recheck anyway: never leave a newly-sent album attached to a decided case.
        current = get_user(uid)
        if not current or current["status"] != "pending":
            for message_id in message_ids:
                await delete_message_tracked(context, ADMIN_ID, message_id, f"review:{uid}")
            return False
        cursor = db.execute(
            "UPDATE users SET review_message_ids=?,updated_at=? WHERE user_id=? AND status='pending'",
            (json.dumps(message_ids), now(), uid),
        )
        db.commit()
        if cursor.rowcount != 1:
            for message_id in message_ids:
                await delete_message_tracked(context, ADMIN_ID, message_id, f"late_restore:{uid}")
            return False
        return True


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


def account_action_lock():
    """Return the process-wide serialization lock for admission and revocation."""
    global ACCOUNT_ACTION_LOCK, ACCOUNT_ACTION_LOCK_LOOP
    loop = asyncio.get_running_loop()
    if ACCOUNT_ACTION_LOCK is None or ACCOUNT_ACTION_LOCK_LOOP is not loop:
        ACCOUNT_ACTION_LOCK = asyncio.Lock()
        ACCOUNT_ACTION_LOCK_LOOP = loop
    return ACCOUNT_ACTION_LOCK


async def send_approval_notification(uid, force=False):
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
    if get_status(uid) != "approved":
        return "not_approved"
    try:
        expires_at = datetime.fromisoformat(row["expires_at"])
    except (TypeError, ValueError):
        return "invalid_invitation"
    if expires_at <= datetime.now(timezone.utc):
        return "expired_invitation"

    db.execute(
        "UPDATE invite_links SET notification_status='sending',updated_at=? WHERE user_id=?",
        (now(), uid),
    )
    db.commit()

    home_key = f"ui_message:{uid}:home"
    previous_message_id = get_setting(home_key)
    if previous_message_id:
        try:
            previous_id = int(previous_message_id)
        except (TypeError, ValueError):
            log.warning("Invalid prior applicant home-message reference for %s", uid)
            previous_id = None
        if previous_id is not None:
            try:
                await disable_message_keyboard(uid, previous_id)
            except TelegramError as exc:
                db.execute(
                    "UPDATE deletion_tasks SET reason='approved_status_replaced',next_attempt_at=? "
                    "WHERE chat_id=? AND message_id=?",
                    (now(), uid, previous_id),
                )
                db.commit()
                enqueue_deletion(uid, previous_id, "approved_status_replaced")
                db.execute(
                    "UPDATE invite_links SET notification_status='failed',updated_at=? WHERE user_id=?",
                    (now(), uid),
                )
                db.commit()
                audit(ADMIN_ID, uid, "approval_notification_failed", "previous_message_keyboard_cleanup_failed")
                log.warning("Could not disable previous status message for applicant %s: %s", uid, type(exc).__name__)
                return "failed"
            try:
                await delete_message_api_tracked(uid, previous_id, "approved_status_replaced")
            except TelegramError as exc:
                db.execute(
                    "UPDATE invite_links SET notification_status='failed',updated_at=? WHERE user_id=?",
                    (now(), uid),
                )
                db.commit()
                audit(ADMIN_ID, uid, "approval_notification_failed", "previous_message_deletion_failed")
                log.warning("Could not remove previous status message for applicant %s: %s", uid, type(exc).__name__)
                return "failed"
        db.execute("DELETE FROM settings WHERE key=?", (home_key,))
        db.commit()

    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("REQUEST CHANNEL ACCESS", url=row["invite_link"])
    ]])
    try:
        message = await send_ui_message(
            uid,
            "<h2>VERIFICATION APPROVED</h2>"
            "<p>Your verification has been approved.</p>"
            "<p>You are now authorized to request access to the channel. "
            "Use the private invitation below to submit your access request.</p>"
            "<footer>This private invitation expires in 24 hours.</footer>",
            reply_markup=markup,
        )
        set_setting(home_key, message["message_id"])
    except TelegramError as exc:
        db.execute(
            "UPDATE invite_links SET notification_status='failed',updated_at=? WHERE user_id=?",
            (now(), uid),
        )
        db.commit()
        audit(ADMIN_ID, uid, "approval_notification_failed", type(exc).__name__)
        log.warning("Approval notification failed for applicant %s (%s)", uid, type(exc).__name__)
        return "failed"
    db.execute(
        "UPDATE invite_links SET notification_status='sent',updated_at=? WHERE user_id=?",
        (now(), uid),
    )
    db.commit()
    audit(ADMIN_ID, uid, "approval_notification_sent")
    return "sent"

async def send_invitation(context, uid, force=False):
    # One polling process per token is required; this lock serializes invitation
    # creation/delivery with revocation and join-request admission.
    async with account_action_lock():
        return await _send_invitation_locked(context, uid, force=force)


async def _send_invitation_locked(context, uid, force=False):
    if get_status(uid) != "approved":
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
        link = await invitation_for(context, uid)
    except TelegramError as exc:
        log.exception("Could not create invitation for approved account %s", uid)
        try:
            await send_ui_message(ADMIN_ID,
                f"<h3>INVITATION CREATION FAILED</h3><p>{member_label(uid)}</p><footer>Fix community invite permissions, then use Resend invitation.</footer>")
        except TelegramError:
            log.exception("Could not alert administrator about invite creation failure")
        audit(ADMIN_ID, uid, "invitation_creation_failed", str(exc)[:500])
        return "creation_failed"
    # Invitation creation is an external side effect. Re-check authorization
    # after it completes so a concurrent revocation cannot result in delivery
    # of a still-active join-request link.
    if get_status(uid) != "approved":
        invite = db.execute(
            "SELECT invite_link FROM invite_links WHERE user_id=?", (uid,)
        ).fetchone()
        if invite and invite["invite_link"] == link:
            try:
                await context.bot.revoke_chat_invite_link(CHANNEL_ID, link)
            except TelegramError:
                log.exception("Could not revoke invitation created during concurrent revocation for %s", uid)
            else:
                db.execute("DELETE FROM invite_links WHERE user_id=?", (uid,))
                db.commit()
        return "revoked"
    db.execute(
        "UPDATE invite_links SET delivery_status='sending',updated_at=? WHERE user_id=?",
        (now(), uid),
    )
    db.commit()
    notification = await send_approval_notification(uid, force=force)
    if notification == "sent":
        db.execute(
            "UPDATE invite_links SET delivery_status='sent',updated_at=? WHERE user_id=?",
            (now(), uid),
        )
        db.commit()
        audit(ADMIN_ID, uid, "invitation_published", "approval_dm_with_access_request_button")
        return "sent"

    db.execute(
        "UPDATE invite_links SET delivery_status='failed',updated_at=? WHERE user_id=?",
        (now(), uid),
    )
    db.commit()
    try:
        await send_ui_message(
            ADMIN_ID,
            f"<h3>INVITATION DELIVERY FAILED</h3><p>{member_label(uid)}</p>"
            f"<p><a href=\"{escape(link, quote=True)}\">Open invitation link</a></p>"
            "<footer>The private invitation expires in 24 hours. Use Resend invitation after resolving delivery.</footer>",
        )
    except TelegramError:
        log.exception("Could not deliver invitation fallback to administrator")
    audit(ADMIN_ID, uid, "invitation_delivery_failed", notification)
    return f"notification_{notification}"


async def begin_verification(q, uid):
    # Reapplication, revocation, invitation delivery, and removal retries share
    # one lock. Keep the cleanup check, compare-and-set, and session creation in
    # the same critical section so a removal cannot slip between them.
    outcome = "started"
    async with account_action_lock():
        status = get_status(uid)
        if status == "revoked":
            if reapplication_cleanup_pending(uid):
                outcome = "cleanup_pending"
            else:
                # Atomically release the revoked state and discard any session
                # left by older bot versions. A reapplication is always fresh,
                # including for accounts revoked before this cleanup existed.
                with db.transaction():
                    cursor = db.execute(
                        "UPDATE users SET status='new',dob=NULL,updated_at=? "
                        "WHERE user_id=? AND status='revoked'",
                        (now(), uid),
                    )
                    if cursor.rowcount == 1:
                        db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
                if cursor.rowcount != 1:
                    outcome = "status_changed"
                else:
                    audit(uid, uid, "revocation_reapplication_started")
                    status = "new"

        if outcome == "started":
            if status in ("pending", "submitting", "approved", "rejected", "banned", "unbanning"):
                outcome = "decision_recorded"
            else:
                stage, payload = get_session(uid)
                if status == "new" and stage:
                    # Telegram can redeliver callbacks and users can tap twice.
                    # Preserve the existing flow rather than replacing its state.
                    outcome = "already_started"
                else:
                    clear_session(uid)
                    save_session(uid, "consent", {"prompt_message_id": q.message.message_id})

    if outcome == "cleanup_pending":
        await edit_query(q, "<h2>REAPPLICATION NOT READY</h2><p>Your previous access removal or invitation cleanup is still pending. Try again after cleanup completes. If this continues, contact the administrator.</p>", reply_markup=main_menu(uid))
        return
    if outcome == "status_changed":
        await edit_query(q, "<h2>ACCOUNT STATUS CHANGED</h2><p>Refresh the bot and try again.</p>", reply_markup=main_menu(uid))
        return
    if outcome == "decision_recorded":
        await edit_query(q, "<h2>DECISION ALREADY RECORDED</h2><p>This account cannot start another application.</p>", reply_markup=main_menu(uid))
        return
    if outcome == "already_started":
        await edit_query(q, "<h2>VERIFICATION ALREADY STARTED</h2><p>Continue using the existing verification prompt. Your progress has been preserved.</p>", reply_markup=main_menu(uid))
        return
    await edit_query(q, consent_text(), consent_markup())


async def show_pending(q, page=0):
    rows = db.execute(
        "SELECT user_id,updated_at FROM users WHERE status='pending' ORDER BY updated_at LIMIT 8 OFFSET ?",
        (page * 8,)).fetchall()
    buttons = []
    for row in rows:
        buttons.append([InlineKeyboardButton(
            member_label(row["user_id"]), callback_data=f"admin:applicant:{row['user_id']}")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("Previous", callback_data=f"admin:pending:{page-1}"))
    if len(rows) == 8:
        nav.append(InlineKeyboardButton("Next", callback_data=f"admin:pending:{page+1}"))
    if nav:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton("Back", callback_data="admin:home")])
    body = ("<ul>" + "".join(
        f"<li>{member_label(r['user_id'])} · {r['updated_at'][:16]}</li>" for r in rows
    ) + "</ul>") if rows else "<p>No applications are waiting.</p>"
    await edit_query(q, "<h2>REVIEW QUEUE</h2><p>Awaiting administrator decision</p><hr/>" + body,
                     reply_markup=InlineKeyboardMarkup(buttons))


async def show_member_selector(q, context, action, page=0):
    """List identities known to the bot; IDs remain internal callback/database keys."""
    page = max(0, min(int(page), 10000))
    legacy = db.execute(
        """SELECT u.user_id FROM users u LEFT JOIN user_profiles p ON p.user_id=u.user_id
           WHERE p.user_id IS NULL ORDER BY u.updated_at DESC LIMIT 40"""
    ).fetchall()
    for item in legacy:
        try:
            member = await context.bot.get_chat_member(CHANNEL_ID, item["user_id"])
            record_profile(member.user)
        except (TelegramError, AttributeError):
            continue
    status_filter = (
        "AND u.status='banned'" if action == "unban"
        else "AND COALESCE(u.status,'new')<>'banned'" if action == "ban"
        else ""
    )
    rows = db.execute(
        f"""SELECT p.user_id,p.first_name,p.last_name,p.username,
                   COALESCE(u.status,'new') AS status
            FROM user_profiles p LEFT JOIN users u ON u.user_id=p.user_id
            WHERE p.user_id<>? {status_filter}
            ORDER BY lower(trim(p.first_name || ' ' || p.last_name)),lower(p.username),p.user_id
            LIMIT 8 OFFSET ?""", (ADMIN_ID, page * 8),
    ).fetchall()
    buttons = []
    for index, row in enumerate(rows):
        status = (row["status"] or "new").replace("_", " ").title()
        name = " ".join(part for part in (row["first_name"], row["last_name"]) if part).strip()
        username = f"@{row['username']}" if row["username"] else ""
        label = name or "Unnamed account"
        if action == "unban" and row["status"] != "banned":
            continue
        if row["user_id"] == ADMIN_ID:
            continue
        disambiguator = username or f"Profile {chr(65 + index)}"
        max_name = max(12, 58 - len(status) - len(disambiguator) - 6)
        visible_name = label if len(label) <= max_name else label[:max_name - 1] + "…"
        buttons.append([InlineKeyboardButton(
            f"{visible_name} · {disambiguator} · {status}"[:64],
            callback_data=f"admin:select:{action}:{row['user_id']}:{page}",
        )])
    nav = []
    if page:
        nav.append(InlineKeyboardButton("Previous", callback_data=f"admin:members:{action}:{page-1}"))
    if len(rows) == 8:
        nav.append(InlineKeyboardButton("Next", callback_data=f"admin:members:{action}:{page+1}"))
    if nav:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton("Dashboard", callback_data="admin:home")])
    heading = {
        "allow":"AUTHORIZE ACCOUNT", "revoke":"REVOKE ACCESS", "ban":"BAN MEMBER",
        "unban":"UNBAN MEMBER", "status":"MEMBER STATUS",
    }.get(action, "SELECT MEMBER")
    body = ("<p>Select a person by name.</p>" if rows else
            "<p>No banned members to unban.</p>" if action == "unban" else
            "<p>No eligible people to ban.</p>" if action == "ban" else
            "<p>No eligible people are available yet. A person must first start a private chat with the bot, apply, or submit a join request.</p>")
    await edit_query(q, f"<h2>{heading}</h2>{body}", reply_markup=InlineKeyboardMarkup(buttons))


async def select_member(q, context, action, target, page=0):
    if target <= 0 or target == ADMIN_ID:
        await edit_query(q, "<h2>INVALID TARGET</h2><p>This account cannot be selected.</p>", reply_markup=admin_menu())
        return
    status = get_status(target)
    label = member_label(target)
    if action == "ban" and not has_interacted_with_bot(target):
        await edit_query(q, "<h2>ACCOUNT NOT KNOWN</h2><p>A person must first interact with the bot or submit a community join request before they can be banned.</p>",
                         reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Back to people", callback_data=f"admin:members:ban:{page}")],
                                                             [InlineKeyboardButton("Dashboard", callback_data="admin:home")]]))
        return
    if action == "unban" and status != "banned":
        await edit_query(q, "<h2>NO LONGER BANNED</h2><p>This account is not in the banned list.</p>",
                         reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Back", callback_data="admin:unban")],
                                                             [InlineKeyboardButton("Dashboard", callback_data="admin:home")]]))
        return
    if action == "status":
        controls = []
        if status != "banned":
            controls.extend([
                [InlineKeyboardButton("Revoke access", callback_data=f"admin:select:revoke:{target}:{page}")],
                [InlineKeyboardButton("Ban member", callback_data=f"admin:select:ban:{target}:{page}")],
            ])
        else:
            controls.append([InlineKeyboardButton("Unban member", callback_data=f"admin:select:unban:{target}:{page}")])
        controls.extend([
            [InlineKeyboardButton("Back to people", callback_data=f"admin:members:status:{page}")],
            [InlineKeyboardButton("Dashboard", callback_data="admin:home")],
        ])
        await edit_query(q, f"<h2>MEMBER STATUS</h2><p><b>{label}</b></p><p>Current status: <b>{escape(status.upper())}</b></p>",
                         reply_markup=InlineKeyboardMarkup(controls))
    elif action == "allow":
        await edit_query(q, "<h2>USE APPLICATION REVIEW</h2><p>Authorize people by approving a submitted application in the review queue.</p>",
                         reply_markup=admin_menu())
    elif action == "unban":
        changed = await unban_account(context, target, actor_id=q.from_user.id)
        if changed is True:
            message = "Telegram ban removed. The person can start verification again as a new applicant."
        elif changed == "queued" and get_status(target) == "new":
            message = "Telegram ban removed. Verification is available; cleanup of the old invitation remains queued."
        elif changed == "queued":
            message = "Unban is queued for retry. Verification remains unavailable until Telegram confirms the unban."
        else:
            message = "This account is not currently banned."
        await edit_query(q, f"<h2>UNBAN RESULT</h2><p><b>{label}</b></p><p>{message}</p>", reply_markup=admin_menu())
    elif action in ("revoke", "ban"):
        is_ban = action == "ban"
        stage = "admin_ban_confirm" if is_ban else "admin_revoke_confirm"
        confirm = "ban_confirm" if is_ban else "revoke_confirm"
        cancel = "ban_cancel" if is_ban else "revoke_cancel"
        save_session(q.from_user.id, stage, {"target_id": target, "target_name": label, "target_status": status, "return_page": page})
        verb = "PERMANENT BAN" if is_ban else "ACCESS REVOCATION"
        consequence = ("This permanently blocks the account until explicitly unbanned."
                       if is_ban else "This revokes authorization, invalidates its invitation where possible, and attempts community removal.")
        await edit_query(q, f"<h2>CONFIRM {verb}</h2><p>Selected person: <b>{label}</b></p>"
                            f"<p>Current status: <b>{escape(status.upper())}</b></p><footer>{consequence}</footer>",
                         reply_markup=InlineKeyboardMarkup([
                             [InlineKeyboardButton("Confirm", callback_data=f"admin:{confirm}:{target}")],
                             [InlineKeyboardButton("Cancel", callback_data=f"admin:{cancel}")],
                         ]))
    else:
        await edit_query(q, "<h2>SELECTION UNAVAILABLE</h2>", reply_markup=admin_menu())


async def admin_callback(q, context, action, parts):
    uid = q.from_user.id
    if not is_admin(uid):
        await q.answer("Not authorized.", show_alert=True)
        return
    # Review-album decision buttons are separate case controls. Every other
    # admin callback must originate from the one currently registered dashboard.
    current_id = get_setting(f"ui_message:{uid}:home")
    message = getattr(q, "message", None)
    message_id = getattr(message, "message_id", None) if message else None
    registered_id = (
        str(current_id) if isinstance(current_id, (str, int)) and str(current_id).isdigit()
        else None
    )
    tracked_message = False
    if message_id:
        tracked_message = bool(db.execute(
            "SELECT 1 FROM chat_messages WHERE chat_id=? AND message_id=?",
            (uid, int(message_id)),
        ).fetchone())

    if message and action in ("approve", "reject"):
        # Approve/reject controls are valid only on the Telegram messages
        # recorded for that applicant's review album, never on an old dashboard.
        try:
            applicant_id = int(parts[2])
            applicant = get_user(applicant_id)
            review_ids = json.loads(applicant["review_message_ids"] or "[]") if applicant else []
            valid_review_message = int(message_id) in {int(mid) for mid in review_ids}
            valid_current_dashboard = bool(registered_id and str(message_id) == registered_id)
        except (IndexError, TypeError, ValueError, json.JSONDecodeError):
            valid_review_message = False
            valid_current_dashboard = False
        if not (valid_review_message or valid_current_dashboard):
            await q.answer("This review control is no longer active.", show_alert=True)
            if tracked_message and message_id:
                try:
                    await disable_message_keyboard(uid, message_id)
                except TelegramError:
                    enqueue_deletion(uid, message_id, "stale_admin_review_control")
                    return
                await delete_message_tracked(context, uid, message_id, "stale_admin_review_control")
            return

    elif message and (
        (registered_id and str(message_id) != registered_id)
        or (not registered_id and tracked_message)
    ):
        await q.answer("This dashboard is no longer active. Open the current dashboard with /start.", show_alert=True)
        if tracked_message and message_id:
            try:
                await disable_message_keyboard(uid, message_id)
            except TelegramError:
                enqueue_deletion(uid, message_id, "stale_admin_dashboard")
                return
            await delete_message_tracked(context, uid, message_id, "stale_admin_dashboard")
        return
    await q.answer()
    if action == "home":
        clear_session(uid)
        await send_home(q, uid, edit=True)
    elif action == "pending":
        await show_pending(q, int(parts[2]))
    elif action in ("revoke", "ban", "unban", "status"):
        await show_member_selector(q, context, action, 0)
    elif action == "allow":
        await edit_query(q, "<h2>USE APPLICATION REVIEW</h2><p>Approve a submitted application from the review queue.</p>", reply_markup=admin_menu())
    elif action == "members":
        await show_member_selector(q, context, parts[2], int(parts[3]))
    elif action == "select":
        await select_member(q, context, parts[2], int(parts[3]), int(parts[4]))
    elif action == "applicant":
        applicant = int(parts[2])
        row = get_user(applicant)
        if not row or row["status"] != "pending":
            await edit_query(q, "<h2>APPLICATION UPDATED</h2><p>This application is no longer pending.</p>", reply_markup=admin_back())
            return
        restored = await restore_review_evidence(context, applicant)
        if not restored:
            await edit_query(q, "<h2>REVIEW EVIDENCE UNAVAILABLE</h2><p>This pending application has no recoverable image archive. Do not approve or reject it without reviewing the original evidence.</p>", reply_markup=admin_back())
            return
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("Approve", callback_data=f"admin:approve:{applicant}"),
             InlineKeyboardButton("Reject", callback_data=f"admin:reject:{applicant}")],
            [InlineKeyboardButton("Back to pending", callback_data="admin:pending:0")],
        ])
        await edit_query(q, 
            f"<h2>APPLICATION</h2><p><b>{member_label(applicant)}</b></p>"
            f"<p>Pending · {row['updated_at'][:16]}</p><hr/>"
            "<p>The date of birth and images were delivered to this private admin chat.</p>"
            "<footer>Use the decision controls attached to the submission.</footer>",
            reply_markup=keyboard)
    elif action in ("approve", "reject"):
        applicant = int(parts[2])
        status = "approved" if action == "approve" else "rejected"
        # Serialize the pending->decision transition with review restoration.
        # A restored album cannot be sent after the decision has been claimed.
        async with account_action_lock():
            row = get_user(applicant)
            claimed = bool(row and transition_user(applicant, "pending", status))
        if not claimed:
            await edit_query(q, "<h2>DECISION ALREADY RECORDED</h2><p>No further action is available.</p>", reply_markup=admin_back())
            return
        # Claim the decision before external side effects; duplicate taps cannot
        # overwrite the decision or trigger a second invitation.
        await delete_review_messages(context, applicant)
        audit(uid, applicant, status)
        if status == "approved":
            delivery = await send_invitation(context, applicant)
            message = f"<p><b>{member_label(applicant)}</b> · APPROVED</p><footer>Invitation delivery: {escape(delivery)}.</footer>"
        else:
            try:
                await send_ui_message(applicant, "<h2>APPLICATION NOT APPROVED</h2><p>Contact the administrator if you believe this is an error.</p>")
            except TelegramError as exc:
                log.warning("Could not notify rejected applicant %s: %s", applicant, exc)
            message = f"{member_label(applicant)}: REJECTED."
        # Decision controls may originate from a review album, not the dashboard.
        # Reuse the canonical dashboard slot instead of sending another interface.
        await upsert_admin_dashboard(ADMIN_ID, message, admin_menu())
    elif action == "unban_target":
        try:
            target = int(parts[2])
        except (IndexError, TypeError, ValueError):
            target = 0
        if target <= 0 or target == ADMIN_ID:
            await edit_query(q, "<h2>INVALID TARGET</h2><p>This account cannot be moderated from this control.</p>", reply_markup=admin_menu())
            return
        changed = await unban_account(context, target, actor_id=uid)
        message = ("Telegram ban removed; account remains unauthorized." if changed is True else
                   "Unban/cleanup is queued for retry; account remains unauthorized and no ban retry can reverse the action." if changed == "queued" else
                   "Account is not currently banned.")
        await edit_query(q, f"<h2>UNBAN RESULT</h2><p><b>{member_label(target)}</b></p><p>{escape(message)}</p>", reply_markup=admin_menu())
    elif action in ("revoke_target", "ban_target"):
        try:
            target = int(parts[2])
        except (IndexError, TypeError, ValueError):
            target = 0
        if target <= 0 or target == ADMIN_ID:
            await edit_query(q, "<h2>INVALID TARGET</h2><p>This account cannot be moderated from this control.</p>", reply_markup=admin_menu())
            return
        is_ban = action == "ban_target"
        if is_ban and not has_interacted_with_bot(target):
            await edit_query(q, "<h2>ACCOUNT NOT KNOWN</h2><p>This person has never interacted with the bot. No ban was applied.</p>", reply_markup=admin_menu())
            return
        stage = "admin_ban_confirm" if is_ban else "admin_revoke_confirm"
        confirm = "ban_confirm" if is_ban else "revoke_confirm"
        cancel = "ban_cancel" if is_ban else "revoke_cancel"
        save_session(uid, stage, {"target_id": target, "target_name": member_label(target), "target_status": get_status(target)})
        status = get_status(target)
        verb = "PERMANENT BAN" if is_ban else "ACCESS REVOCATION"
        await edit_query(q, f"<h2>CONFIRM {verb}</h2><p>Selected person: <b>{member_label(target)}</b></p><p>Current status: <b>{escape(status.upper())}</b></p><footer>Confirm only if this is the intended Telegram account.</footer>",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Confirm", callback_data=f"admin:{confirm}:{target}")],
                                               [InlineKeyboardButton("Cancel", callback_data=f"admin:{cancel}")]]))
    elif action == "revoke_confirm":
        stage, payload = get_session(uid)
        try:
            target = int(parts[2])
            pending_target = int(payload.get("target_id", 0))
        except (IndexError, TypeError, ValueError):
            target = pending_target = 0
        if (stage != "admin_revoke_confirm" or target <= 0 or target != pending_target
                or get_status(target) != payload.get("target_status")):
            clear_session(uid)
            await edit_query(q, "<h2>CONFIRMATION EXPIRED</h2><p>No access was changed. Start the revoke action again if needed.</p>", reply_markup=admin_menu())
            return
        clear_session(uid)
        result = await revoke_account(context, target, actor_id=uid)
        if result.get("status") == "banned":
            await edit_query(q, "<h2>ACCOUNT IS BANNED</h2><p>Unban it first. This confirmation did not change access.</p>", reply_markup=admin_menu())
            return
        details = []
        details.append("The account was removed from the community." if result["removed"]
                       else "Removal could not be confirmed; future join requests will be declined.")
        if not result["invite_revoked"]:
            details.append("The outstanding invitation could not be revoked; its join requests will still be declined.")
        await edit_query(q,
            f"<h2>ACCESS REVOKED</h2><p><b>{member_label(target)}</b>.</p><footer>{escape(' '.join(details))}</footer>",
            reply_markup=admin_menu())
    elif action == "revoke_cancel":
        stage, _ = get_session(uid)
        if stage == "admin_revoke_confirm":
            clear_session(uid)
        await edit_query(q, "<h2>REVOCATION CANCELLED</h2><p>No access was changed.</p>", reply_markup=admin_menu())
    elif action == "ban_confirm":
        stage, payload = get_session(uid)
        try:
            target = int(parts[2])
            pending_target = int(payload.get("target_id", 0))
        except (IndexError, TypeError, ValueError):
            target = pending_target = 0
        if (stage != "admin_ban_confirm" or target <= 0 or target != pending_target
                or target == ADMIN_ID or get_status(target) != payload.get("target_status")):
            clear_session(uid)
            await edit_query(q, "<h2>INVALID BAN TARGET</h2><p>The confirmation is invalid or the account status changed. No ban was applied.</p>", reply_markup=admin_menu())
            return
        if not has_interacted_with_bot(target):
            clear_session(uid)
            await edit_query(q, "<h2>ACCOUNT NOT KNOWN</h2><p>This person has never interacted with the bot. No ban was applied.</p>", reply_markup=admin_menu())
            return
        clear_session(uid)
        result = await ban_account(context, target, actor_id=uid)
        message = "Permanent ban applied." if result["banned"] else "Ban is queued for retry; the account remains unauthorized."
        await edit_query(q, f"<h2>BAN RESULT</h2><p><b>{member_label(target)}</b></p><p>{escape(message)}</p>", reply_markup=admin_menu())
    elif action == "ban_cancel":
        stage, _ = get_session(uid)
        if stage == "admin_ban_confirm":
            clear_session(uid)
        await edit_query(q, "<h2>BAN CANCELLED</h2><p>No account was banned.</p>", reply_markup=admin_menu())
    elif action == "approved":
        page = max(0, min(int(parts[2]) if len(parts) > 2 else 0, 10000))
        page_size = 30
        total = db.execute("SELECT COUNT(*) n FROM users WHERE status='approved'").fetchone()["n"]
        rows = db.execute(
            "SELECT user_id,source FROM users WHERE status='approved' "
            "ORDER BY updated_at DESC,user_id DESC LIMIT ? OFFSET ?",
            (page_size, page * page_size),
        ).fetchall()
        buttons = [[InlineKeyboardButton(f"Resend · {member_label(r['user_id'])}"[:60], callback_data=f"admin:resend:{r['user_id']}")] for r in rows]
        navigation = []
        if page > 0:
            navigation.append(InlineKeyboardButton("Previous", callback_data=f"admin:approved:{page-1}"))
        if (page + 1) * page_size < total:
            navigation.append(InlineKeyboardButton("Next", callback_data=f"admin:approved:{page+1}"))
        if navigation:
            buttons.append(navigation)
        buttons.append([InlineKeyboardButton("Dashboard", callback_data="admin:home")])
        start = page * page_size + 1 if rows else 0
        end = page * page_size + len(rows)
        body = ("<ul>" + "".join(
            f"<li>{member_label(r['user_id'])} · {escape(r['source'])}</li>" for r in rows
        ) + "</ul>") if rows else "<p>No approved accounts on this page.</p>"
        await edit_query(
            q,
            f"<h2>APPROVED ACCOUNTS</h2><p>Showing {start}–{end} of {total}. Select an account to resend its invitation.</p><hr/>" + body,
            reply_markup=InlineKeyboardMarkup(buttons),
        )
    elif action == "resend":
        target = int(parts[2])
        if get_status(target) != "approved":
            await edit_query(q, "<h2>ACCOUNT NOT APPROVED</h2><p>No active authorization was found.</p>", reply_markup=admin_back())
            return
        result = await send_invitation(context, target, force=True)
        invite_row = db.execute(
            "SELECT delivery_status,notification_status FROM invite_links WHERE user_id=?",
            (target,),
        ).fetchone()
        invite_state = invite_row["delivery_status"] if invite_row else "missing"
        notify_state = invite_row["notification_status"] if invite_row else "missing"
        await edit_query(q,
            f"<h2>INVITATION STATUS</h2><p><b>{member_label(target)}</b></p>"
            f"<p>Invitation: <b>{escape(invite_state.upper())}</b></p>"
            f"<p>Notification: <b>{escape(notify_state.upper())}</b></p>"
            f"<footer>Action result: {escape(result.upper())}</footer>",
            reply_markup=admin_back())
    elif action == "cleanup_ack":
        task_id = int(parts[2])
        task = db.execute(
            "SELECT id,message_id,reason,attempts FROM deletion_tasks WHERE id=?", (task_id,)
        ).fetchone()
        if (not task or not task["reason"].startswith("review:")
                or task["attempts"] < MAX_DELETION_ATTEMPTS):
            await edit_query(q, "<h2>CLEANUP ITEM UNAVAILABLE</h2><p>No matching review deletion is awaiting acknowledgement.</p>", reply_markup=admin_menu())
            return
        applicant = int(task["reason"].split(":", 1)[1])
        with db.transaction():
            user_row = get_user(applicant)
            if user_row:
                try:
                    refs = json.loads(user_row["review_message_ids"] or "[]")
                except (TypeError, json.JSONDecodeError):
                    refs = []
                refs = [mid for mid in refs if int(mid) != int(task["message_id"])]
                db.execute(
                    "UPDATE users SET review_message_ids=?,updated_at=? WHERE user_id=?",
                    (json.dumps(refs), now(), applicant),
                )
            db.execute("DELETE FROM deletion_tasks WHERE id=?", (task_id,))
        audit(ADMIN_ID, applicant, "review_deletion_manually_acknowledged", str(task["message_id"]))
        await edit_query(q, "<h2>DELETION ACKNOWLEDGED</h2><p>The review message was marked handled. Only use this after manually deleting it from the administrator chat.</p>", reply_markup=admin_menu())
    elif action == "cleanup":
        # Retry transient failures without resetting permanent 48-hour failures.
        permanent_failure_predicate = (
            "POSITION('48 hours' IN LOWER(COALESCE(last_error,'')))=0 "
            "AND POSITION('48-hour' IN LOWER(COALESCE(last_error,'')))=0"
            if db.backend == "postgres" else
            "instr(lower(COALESCE(last_error,'')),'48 hours')=0 "
            "AND instr(lower(COALESCE(last_error,'')),'48-hour')=0"
        )
        db.execute(
            "UPDATE deletion_tasks SET attempts=0,next_attempt_at=? WHERE " + permanent_failure_predicate,
            (now(),),
        )
        db.execute(
            "UPDATE community_removal_tasks SET attempts=0,next_attempt_at=?",
            (now(),),
        )
        db.commit()
        await retry_deletions(context)
        await retry_community_removals(context)
        remaining = db.execute("SELECT COUNT(*) n FROM deletion_tasks").fetchone()["n"]
        removals = db.execute("SELECT COUNT(*) n FROM community_removal_tasks").fetchone()["n"]
        exhausted = db.execute(
            "SELECT id,message_id,reason FROM deletion_tasks WHERE attempts>=? "
            "AND substr(reason,1,7)='review:' ORDER BY id LIMIT 8",
            (MAX_DELETION_ATTEMPTS,),
        ).fetchall()
        ack_buttons = [[InlineKeyboardButton(
            f"Confirm manually deleted · {row['message_id']}"[:60],
            callback_data=f"admin:cleanup_ack:{row['id']}",
        )] for row in exhausted]
        ack_markup = InlineKeyboardMarkup(ack_buttons + [[InlineKeyboardButton("Dashboard", callback_data="admin:home")]])
        notice = (
            "<p>Some review messages cannot be deleted by the bot. Delete each listed message manually in this private chat, then confirm it below.</p>"
            if exhausted else ""
        )
        await edit_query(q, f"<h2>PRIVACY CLEANUP</h2><p>Outstanding message deletions: <b>{remaining}</b></p><p>Outstanding community removals: <b>{removals}</b></p>{notice}", reply_markup=ack_markup if exhausted else admin_back())
    elif action == "audit":
        page = max(0, min(int(parts[2]) if len(parts) > 2 else 0, 10000))
        rows = db.execute(
            "SELECT target_id,event,created_at FROM audit_events ORDER BY id DESC LIMIT 8 OFFSET ?",
            (page * 8,),
        ).fetchall()
        labels = {
            "application_submitted": "Application submitted",
            "application_withdrawn": "Application withdrawn",
            "submission_withdrawn": "Submission withdrawn",
            "approved": "Application approved",
            "rejected": "Application rejected",
            "access_revoked": "Access revoked",
            "member_banned": "Member banned",
            "member_unbanned": "Member unbanned",
            "trusted_authorized": "Legacy authorization",
            "invitation_published": "Invitation issued",
            "invitation_delivery_failed": "Invitation delivery failed",
            "application_expired": "Application expired",
        }
        body = "".join(
            f"<p><b>{escape(labels.get(r['event'], r['event'].replace('_', ' ').title()))}</b>"
            f" · {member_label(r['target_id'])}"
            f" <i>— {escape(r['created_at'][:16].replace('T', ' '))} UTC</i></p>"
            for r in rows
        ) if rows else "<p>No activity recorded on this page.</p>"
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton("Newer", callback_data=f"admin:audit:{page-1}"))
        if len(rows) == 8:
            nav.append(InlineKeyboardButton("Older", callback_data=f"admin:audit:{page+1}"))
        buttons = [nav] if nav else []
        buttons.append([InlineKeyboardButton("Dashboard", callback_data="admin:home")])
        await edit_query(q, f"<h2>RECENT ACTIVITY</h2><p>Page {page + 1} · newest first</p>{body}",
                         reply_markup=InlineKeyboardMarkup(buttons))
    elif action == "stats":
        rows = db.execute("SELECT status,COUNT(*) n FROM users GROUP BY status").fetchall()
        body = ("<ul>" + "".join(
            f"<li><b>{escape(r['status'].title())}</b> · {r['n']}</li>" for r in rows
        ) + "</ul>") if rows else "<p>No records.</p>"
        await edit_query(q, "<h2>VERIFICATION OVERVIEW</h2><hr/>" + body, reply_markup=admin_back())
    else:
        await edit_query(q, "<h2>BUTTON UNAVAILABLE</h2><p>Return to the dashboard and try again.</p>",
                         reply_markup=admin_back())


async def withdraw_application(context, uid):
    """Withdraw only if the current workflow state still belongs to the applicant."""
    review_ids = []
    withdrawn_status = None
    async with account_action_lock():
        row = get_user(uid)
        if row and row["status"] in ("approved", "rejected", "revoked", "banned"):
            return "locked"
        if row and row["status"] == "pending":
            try:
                review_ids = json.loads(row["review_message_ids"] or "[]")
            except (TypeError, json.JSONDecodeError):
                review_ids = []
            if not transition_user(uid, "pending", "new", review_ids):
                return "locked"
            withdrawn_status = "pending"
        elif row and row["status"] == "submitting":
            if not transition_user(uid, "submitting", "new"):
                return "locked"
            withdrawn_status = "submitting"
        clear_review_evidence(uid)
        clear_session(uid)
    # The status claim is serialized with review restoration. Telegram deletes
    # happen after releasing the lock; restoration now sees a non-pending state.
    if withdrawn_status == "pending":
        await delete_review_messages(context, uid)
        audit(uid, uid, "application_withdrawn")
    elif withdrawn_status == "submitting":
        audit(uid, uid, "submission_withdrawn")
    return "withdrawn"


async def dispatch_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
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
    if get_status(uid) in ("banned", "unbanning"):
        clear_session(uid)
        message = "This account is permanently blocked from verification and admission." if get_status(uid) == "banned" else "The Telegram unban is still processing. Try again shortly."
        await edit_query(q, "<h2>VERIFICATION UNAVAILABLE</h2><p>" + message + "</p>", reply_markup=main_menu(uid))
        return
    if action == "start":
        await begin_verification(q, uid)
    elif action == "resume":
        if get_status(uid) not in ("new", "expired"):
            await edit_query(q, "<h2>REQUEST ALREADY RECORDED</h2><p>This account cannot resume a new application.</p>", reply_markup=main_menu(uid))
            return
        stage, _ = get_session(uid)
        if stage == "consent":
            await edit_query(q, consent_text(), reply_markup=consent_markup())
        elif stage in ("dob", "dob_year"):
            save_session(uid, "dob_year", {"prompt_message_id": q.message.message_id, "year_page": 2})
            await edit_query(q, dob_year_text(), reply_markup=dob_year_markup(2))
        elif stage == "dob_month":
            stage, payload = get_session(uid)
            year = int(payload["dob_year"])
            page = int(payload.get("year_page", 2))
            await edit_query(q, dob_month_text(year), reply_markup=dob_month_markup(year, page))
        elif stage == "dob_day":
            stage, payload = get_session(uid)
            year, month = int(payload["dob_year"]), int(payload["dob_month"])
            page = int(payload.get("year_page", 2))
            await edit_query(q, dob_day_text(year, month), reply_markup=dob_day_markup(year, month, page))
        elif stage == "license":
            await edit_query(q, "<h2>02 / 03</h2><h3>IDENTIFICATION</h3><p>Tap the attachment icon (📎), select Gallery or Photos, and upload a clear photo of the front of your ID.</p>", reply_markup=cancel_button())
        elif stage == "selfie":
            await edit_query(q, "<h2>03 / 03</h2><h3>FACE PHOTO</h3><p>Tap the attachment icon (📎), select Gallery or Photos, and upload a clear selfie showing your face.</p>", reply_markup=cancel_button())
        else:
            await edit_query(q, "<h2>NO ACTIVE SESSION</h2><p>Start a new verification from the main screen.</p>", reply_markup=main_menu(uid))
    elif action == "consent":
        stage, payload = get_session(uid)
        if stage != "consent":
            await edit_query(q, "<h2>SESSION EXPIRED</h2><p>Start again from the main screen.</p>", reply_markup=main_menu(uid))
            return
        payload["prompt_message_id"] = q.message.message_id
        payload["year_page"] = 2
        save_session(uid, "dob_year", payload)
        await edit_query(q, dob_year_text(), reply_markup=dob_year_markup(2))
    elif action == "dobyears":
        page = int(parts[2])
        stage, payload = get_session(uid)
        if page < 0 or page > 12:
            await edit_query(q, "<h2>INVALID SELECTION</h2><p>Choose a year from the calendar.</p>", reply_markup=dob_year_markup())
            return
        if stage not in ("dob_year", "dob", "dob_month", "dob_day"):
            await edit_query(q, "<h2>SESSION EXPIRED</h2><p>Start again from the main screen.</p>", reply_markup=main_menu(uid))
            return
        payload["year_page"] = page
        save_session(uid, "dob_year", payload)
        await edit_query(q, dob_year_text(), reply_markup=dob_year_markup(page))
    elif action == "dobyear":
        year, page = int(parts[2]), int(parts[3])
        stage, payload = get_session(uid)
        current_year = local_community_date().year
        if stage not in ("dob_year", "dob", "dob_month", "dob_day") or year < current_year - 120 or year > current_year:
            await edit_query(q, "<h2>INVALID SELECTION</h2><p>Choose a birth year from the calendar.</p>", reply_markup=main_menu(uid))
            return
        payload["dob_year"] = year
        payload["year_page"] = page
        payload.pop("dob_month", None)
        save_session(uid, "dob_month", payload)
        await edit_query(q, dob_month_text(year), reply_markup=dob_month_markup(year, page))
    elif action == "dobmonth":
        stage, payload = get_session(uid)
        if stage != "dob_month":
            await edit_query(q, "<h2>SESSION EXPIRED</h2><p>Choose your birth year again.</p>", reply_markup=dob_year_markup())
            return
        month = int(parts[2])
        if month < 1 or month > 12:
            await edit_query(q, "<h2>INVALID SELECTION</h2><p>Choose a valid month.</p>", reply_markup=main_menu(uid))
            return
        payload["dob_month"] = month
        save_session(uid, "dob_day", payload)
        await edit_query(q, dob_day_text(int(payload["dob_year"]), month),
                         reply_markup=dob_day_markup(int(payload["dob_year"]), month, int(payload.get("year_page", 2))))
    elif action == "dobbackmonth":
        stage, payload = get_session(uid)
        if stage not in ("dob_day", "dob_month"):
            await edit_query(q, dob_year_text(), reply_markup=dob_year_markup())
            return
        year, page = int(payload["dob_year"]), int(payload.get("year_page", 2))
        save_session(uid, "dob_month", payload)
        await edit_query(q, dob_month_text(year), reply_markup=dob_month_markup(year, page))
    elif action == "dobday":
        stage, payload = get_session(uid)
        if stage != "dob_day":
            await edit_query(q, "<h2>SESSION EXPIRED</h2><p>Choose your birth year again.</p>", reply_markup=dob_year_markup())
            return
        year, month, day = int(payload["dob_year"]), int(payload["dob_month"]), int(parts[2])
        try:
            dob = date(year, month, day)
            dob_text = dob.strftime("%m/%d/%Y")
            _, age = parse_dob_and_age(dob_text, local_community_date())
        except (ValueError, TypeError):
            await edit_query(q, "<h2>INVALID DATE</h2><p>Choose a valid date.</p>", reply_markup=dob_day_markup(year, month))
            return
        if age < 21:
            # A mistaken calendar selection must not permanently reject an account.
            # The submitted ID is still manually checked before approval.
            clear_session(uid)
            await edit_query(
                q,
                "<h2>DATE NOT ELIGIBLE</h2><p>The selected date is under 21. If you selected the wrong date, start again and correct it.</p>",
                reply_markup=main_menu(uid),
            )
            return
        payload["dob"] = dob_text
        await edit_query(q,
            "<h2>02 / 03</h2><h3>IDENTIFICATION</h3><p>"
            "Tap the attachment icon (📎), select Gallery or Photos, and upload a clear photo of the front of your ID. "
            "The date of birth and ID photo must be readable.</p>",
            reply_markup=cancel_button())
        save_session(uid, "license", payload)
    elif action == "cancel":
        async with submission_lock(uid):
            status = get_status(uid)
            stage, _ = get_session(uid)
            if status not in ("new", "expired"):
                await edit_query(
                    q,
                    "<h2>REQUEST ALREADY RECORDED</h2><p>This application has already entered processing or received a decision. Use Application status for its current state.</p>",
                    reply_markup=main_menu(uid),
                )
            elif not stage:
                await edit_query(
                    q,
                    "<h2>NO ACTIVE VERIFICATION</h2><p>There is no application in progress to cancel.</p>",
                    reply_markup=main_menu(uid),
                )
            else:
                clear_session(uid)
                await edit_query(
                    q,
                    "<h2>VERIFICATION CANCELLED</h2><p>No application was submitted.</p>",
                    reply_markup=main_menu(uid),
                )
    elif action == "status":
        status = get_status(uid)
        messages = {
            "new": "<i>No application has been submitted.</i>",
            "pending": "<h3>IN REVIEW</h3><p>Your request is awaiting an administrator decision.</p>",
            "submitting": "<h3>SUBMISSION PROCESSING</h3><p>Your materials are being delivered for review.</p>",
            "approved": "<h3>APPROVED</h3><p>Use the REQUEST CHANNEL ACCESS button in your approval message to request channel access.</p>",
            "rejected": "<h3>NOT APPROVED</h3><p>Contact the administrator if you believe this is an error.</p>",
            "revoked": "<h2>ACCESS REVOKED</h2><p>You may reapply after removal cleanup completes.</p>",
            "expired": "<h3>EXPIRED</h3><p>You can submit a new request.</p>",
        }
        await edit_query(q, "<h2>REQUEST STATUS</h2><hr/>" + messages.get(status, "Status unavailable."), reply_markup=main_menu(uid))
    elif action == "delete":
        result = await withdraw_application(context, uid)
        if result == "locked":
            await edit_query(q,
                "<h2>RECORD RETAINED</h2><p>This application has already received a decision. Contact the administrator if you need a correction.</p>",
                reply_markup=main_menu(uid))
            return
        await edit_query(q,
            "<h2>REQUEST WITHDRAWN</h2><p>Your pending application has been withdrawn. Its review images were deleted or queued for automatic deletion.</p>",
            reply_markup=main_menu(uid))
    else:
        await edit_query(q, "<h2>BUTTON UNAVAILABLE</h2><p>Return to the dashboard and try again.</p>",
                         reply_markup=main_menu(uid))


async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Dispatch every inline-button action and give the user a visible failure state."""
    query = update.callback_query
    try:
        await dispatch_callback(update, context)
    except Exception as exc:
        log.exception("Button action failed (%s)", (query.data or "unknown")[:80])
        try:
            uid = query.from_user.id
            failure_text = "<h2>ACTION NOT COMPLETED</h2><p>The action failed. Return to the main screen and try again.</p>"
            if is_admin(uid):
                # Recover through the canonical slot; never reactivate an old
                # dashboard or create a second button-bearing error message.
                await upsert_admin_dashboard(uid, failure_text, admin_menu())
            elif query.message:
                await edit_query(query, failure_text, reply_markup=main_menu(uid))
            else:
                await send_ui_message(uid, failure_text, reply_markup=main_menu(uid))
        except Exception:
            log.exception("Could not display button-action failure to user %s", query.from_user.id)
        try:
            await send_ui_message(ADMIN_ID,
                f"<h3>BUTTON ACTION FAILED</h3><p><code>{escape((query.data or 'unknown')[:80])}</code></p>"
                f"<footer>{escape(type(exc).__name__)}"
                + (": " + escape(str(exc).replace(TOKEN, "[redacted]")[:240])
                   if isinstance(exc, TelegramError) else "") + "</footer>")
        except Exception:
            log.exception("Could not alert administrator about button failure")


async def revoke_account(context, target_id, actor_id=ADMIN_ID):
    """Serialize revocation with join-request admission and invitation delivery."""
    if actor_id != ADMIN_ID:
        raise PermissionError("Only the configured administrator may revoke access.")
    async with account_action_lock():
        result = await _revoke_account_locked(context, target_id, actor_id)
    # Notify outside the account lock; the notification helper acquires it
    # independently to serialize delivery with reapplication and retry sweeps.
    if result.get("removed") and result.get("invite_revoked"):
        await notify_reapplication_ready(context, target_id)
    return result


async def _revoke_account_locked(context, target_id, actor_id):
    """Atomically revoke authorization and persist community removal before API calls."""
    if target_id <= 0 or target_id == ADMIN_ID:
        raise ValueError("Invalid revocation target.")
    if get_status(target_id) == "banned":
        return {"status": "banned", "removed": False, "invite_revoked": True}
    with db.transaction():
        db.execute(
            "INSERT INTO users(user_id,status,dob,updated_at,review_message_ids,keep_review,source) "
            "VALUES(?,'revoked',NULL,?,'[]',0,'revoked') "
            "ON CONFLICT(user_id) DO UPDATE SET status='revoked',dob=NULL,updated_at=excluded.updated_at,source='revoked'",
            (target_id, now()),
        )
        # Revocation invalidates the applicant's in-progress verification data.
        # Reapplication also clears legacy sessions atomically at its state change.
        db.execute("DELETE FROM sessions WHERE user_id=?", (target_id,))
        db.execute("DELETE FROM review_evidence WHERE user_id=?", (target_id,))
        # A later revocation after a successful reapplication must generate a
        # fresh readiness notification rather than inheriting the old marker.
        db.execute("DELETE FROM settings WHERE key=?", (f"reapplication_ready_notified:{target_id}",))
        db.execute(
            "INSERT INTO community_removal_tasks(user_id,attempts,created_at,next_attempt_at,action) "
            "VALUES(?,0,?,?,'remove') ON CONFLICT(user_id) DO UPDATE SET attempts=0,last_error=NULL,next_attempt_at=excluded.next_attempt_at,action='remove'",
            (target_id, now(), now()),
        )

    # Join requests now fail closed; removal is durable even if this worker stops.
    await delete_review_messages(context, target_id)

    invite = db.execute(
        "SELECT invite_link FROM invite_links WHERE user_id=?", (target_id,)
    ).fetchone()
    invite_revoked = invite is None
    if invite:
        try:
            await context.bot.revoke_chat_invite_link(CHANNEL_ID, invite["invite_link"])
        except TelegramError:
            log.exception("Could not revoke outstanding invite for %s", target_id)
            invite_revoked = False
        else:
            db.execute("DELETE FROM invite_links WHERE user_id=?", (target_id,))
            db.commit()
            invite_revoked = True

    removed = False
    try:
        await context.bot.ban_chat_member(CHANNEL_ID, target_id)
        await context.bot.unban_chat_member(CHANNEL_ID, target_id, only_if_banned=True)
        if invite_revoked:
            db.execute("DELETE FROM community_removal_tasks WHERE user_id=?", (target_id,))
        else:
            retry_at = (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat()
            db.execute(
                "UPDATE community_removal_tasks SET attempts=1,last_error='InviteRevocationPending',next_attempt_at=? WHERE user_id=?",
                (retry_at, target_id),
            )
        db.commit()
        removed = True
    except TelegramError as exc:
        log.exception("Could not remove revoked user %s; durable retry remains queued", target_id)
        task = db.execute(
            "SELECT attempts FROM community_removal_tasks WHERE user_id=?", (target_id,)
        ).fetchone()
        if task:
            attempts = task["attempts"] + 1
            delay = min(3600, 60 * (2 ** min(attempts - 1, 6)))
            retry_at = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
            db.execute(
                "UPDATE community_removal_tasks SET attempts=?,last_error=?,next_attempt_at=? WHERE user_id=?",
                (attempts, type(exc).__name__, retry_at, target_id),
            )
            db.commit()

    audit(
        actor_id,
        target_id,
        "access_revoked",
        f"removed={removed};invite_revoked={invite_revoked}",
    )
    return {
        "status": "revoked",
        "removed": removed,
        "invite_revoked": invite_revoked,
    }


async def ban_account(context, target_id, actor_id=ADMIN_ID):
    """Persist a terminal ban before Telegram side effects; retry failures durably."""
    if actor_id != ADMIN_ID:
        raise PermissionError("Only the configured administrator may ban members.")
    if target_id <= 0 or target_id == ADMIN_ID:
        raise ValueError("Invalid ban target.")
    async with account_action_lock():
        if not has_interacted_with_bot(target_id):
            raise ValueError("Cannot ban an account that has never interacted with the bot.")
        previous_status = get_status(target_id)
        with db.transaction():
            if previous_status != "banned":
                db.execute("DELETE FROM settings WHERE key=?", (f"user_status_notice:{target_id}:banned",))
            db.execute("DELETE FROM settings WHERE key=?", (f"user_status_notice:{target_id}:reinstated",))
            queue_user_status_notice(target_id, "banned")
            db.execute(
                "INSERT INTO users(user_id,status,dob,updated_at,review_message_ids,keep_review,source) "
                "VALUES(?,'banned',NULL,?,'[]',0,'admin_ban') "
                "ON CONFLICT(user_id) DO UPDATE SET status='banned',dob=NULL,updated_at=excluded.updated_at,source='admin_ban'",
                (target_id, now()),
            )
            db.execute(
                "INSERT INTO community_removal_tasks(user_id,attempts,created_at,next_attempt_at,action) "
                "VALUES(?,0,?,?,'ban') ON CONFLICT(user_id) DO UPDATE SET attempts=0,last_error=NULL,next_attempt_at=excluded.next_attempt_at,action='ban'",
                (target_id, now(), now()),
            )
            queue_terminal_evidence_cleanup(target_id)
        await delete_review_messages(context, target_id)
        invite = db.execute("SELECT invite_link FROM invite_links WHERE user_id=?", (target_id,)).fetchone()
        invite_revoked = invite is None
        if invite:
            try:
                await context.bot.revoke_chat_invite_link(CHANNEL_ID, invite["invite_link"])
                db.execute("DELETE FROM invite_links WHERE user_id=?", (target_id,))
                db.commit()
                invite_revoked = True
            except TelegramError as exc:
                log.warning("Could not revoke invitation for banned account %s: %s", target_id, type(exc).__name__)
        banned = False
        try:
            await context.bot.ban_chat_member(CHANNEL_ID, target_id)
            banned = True
            if invite_revoked:
                db.execute("DELETE FROM community_removal_tasks WHERE user_id=?", (target_id,))
            db.commit()
        except TelegramError as exc:
            task = db.execute("SELECT attempts FROM community_removal_tasks WHERE user_id=?", (target_id,)).fetchone()
            if task:
                attempts = task["attempts"] + 1
                retry_at = (datetime.now(timezone.utc) + timedelta(seconds=min(3600, 60 * (2 ** min(attempts - 1, 6))))).isoformat()
                db.execute(
                    "UPDATE community_removal_tasks SET attempts=?,last_error=?,next_attempt_at=? WHERE user_id=?",
                    (attempts, type(exc).__name__, retry_at, target_id),
                )
                db.commit()
        audit(actor_id, target_id, 'member_banned', f'banned={banned};invite_revoked={invite_revoked}')
        # The account-level ban is authoritative even if Telegram removal is queued.
        # Notify users who have never submitted an application as well.
        await deliver_user_status_notice(target_id, "banned")
        return {"banned": banned, "invite_revoked": invite_revoked}


async def unban_account(context, target_id, actor_id=ADMIN_ID):
    """Persist a non-admissible unbanning state and durable unban task before side effects."""
    if actor_id != ADMIN_ID:
        raise PermissionError("Only the configured administrator may unban members.")
    if target_id <= 0 or target_id == ADMIN_ID:
        raise ValueError("Invalid unban target.")
    async with account_action_lock():
        if get_status(target_id) != "banned":
            return False
        # Keep admission closed until Telegram completes the unban.
        with db.transaction():
            db.execute("DELETE FROM settings WHERE key=?", (f"user_status_notice:{target_id}:reinstated",))
            db.execute("DELETE FROM settings WHERE key=?", (f"user_status_notice:{target_id}:banned",))
            db.execute(
                "UPDATE users SET status='unbanning',dob=NULL,updated_at=?,source='unbanning' WHERE user_id=? AND status='banned'",
                (now(), target_id),
            )
            db.execute("DELETE FROM sessions WHERE user_id=?", (target_id,))
            db.execute("DELETE FROM review_evidence WHERE user_id=?", (target_id,))
            db.execute(
                "INSERT INTO community_removal_tasks(user_id,attempts,last_error,created_at,next_attempt_at,action) "
                "VALUES(?,0,NULL,?,?,'unban') ON CONFLICT(user_id) DO UPDATE SET "
                "attempts=0,last_error=NULL,created_at=excluded.created_at,next_attempt_at=excluded.next_attempt_at,action='unban'",
                (target_id, now(), now()),
            )
        try:
            await context.bot.unban_chat_member(CHANNEL_ID, target_id, only_if_banned=True)
            invite = db.execute("SELECT invite_link FROM invite_links WHERE user_id=?", (target_id,)).fetchone()
            invite_revoked = True
            if invite:
                try:
                    await context.bot.revoke_chat_invite_link(CHANNEL_ID, invite["invite_link"])
                    db.execute("DELETE FROM invite_links WHERE user_id=?", (target_id,))
                except TelegramError:
                    invite_revoked = False
                    log.warning("Unbanned account %s still has an invitation awaiting revocation", target_id)
            with db.transaction():
                if invite_revoked:
                    db.execute(
                        "UPDATE users SET status='new',dob=NULL,review_message_ids='[]',keep_review=0,updated_at=?,source='unbanned' WHERE user_id=? AND status='unbanning'",
                        (now(), target_id),
                    )
                if invite_revoked:
                    queue_user_status_notice(target_id, "reinstated")
                    db.execute("DELETE FROM community_removal_tasks WHERE user_id=?", (target_id,))
                else:
                    db.execute(
                        "UPDATE community_removal_tasks SET attempts=1,last_error='InviteRevocationPending',next_attempt_at=? WHERE user_id=?",
                        ((datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat(), target_id),
                    )
        except TelegramError as exc:
            task = db.execute("SELECT attempts FROM community_removal_tasks WHERE user_id=?", (target_id,)).fetchone()
            attempts = (task["attempts"] if task else 0) + 1
            retry_at = (datetime.now(timezone.utc) + timedelta(seconds=min(3600, 60 * (2 ** min(attempts - 1, 6))))).isoformat()
            db.execute(
                "UPDATE community_removal_tasks SET attempts=?,last_error=?,next_attempt_at=?,action='unban' WHERE user_id=?",
                (attempts, type(exc).__name__, retry_at, target_id),
            )
            db.commit()
            log.warning("Unban for account %s remains queued for retry: %s", target_id, type(exc).__name__)
        ready = get_status(target_id) == "new" and not db.execute(
            "SELECT 1 FROM community_removal_tasks WHERE user_id=?", (target_id,)
        ).fetchone()
        if ready:
            await deliver_user_status_notice(target_id, "reinstated")
        audit(actor_id, target_id, "member_unbanned", "account reset to new after Telegram unban; invitation cleanup retries if needed")
        return "queued" if db.execute("SELECT 1 FROM community_removal_tasks WHERE user_id=?", (target_id,)).fetchone() else True


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat or update.effective_chat.type != "private":
        return
    if not update.effective_user or not getattr(update, "effective_message", None):
        return
    uid = update.effective_user.id
    record_profile(update.effective_user)
    if is_admin(uid):
        # Administrator actions are button-driven; typed identifiers are never accepted.
        clear_session(uid)
        await upsert_admin_dashboard(
            update.effective_chat.id,
            "<p>Use the dashboard buttons to select a person by name.</p>",
            admin_menu(),
        )
        return
    stage, payload = get_session(uid)
    if stage == "dob":
        payload["year_page"] = 2
        save_session(uid, "dob_year", payload)
        await edit_prompt(context, uid, payload, dob_year_text(), dob_year_markup(2))
        return
    await send_ui_message(update.effective_chat.id, "<p>Use the buttons below to continue.</p>", reply_markup=main_menu(uid))

async def process_upload(update: Update, context: ContextTypes.DEFAULT_TYPE, file_ref):
    # Channel/group posts are not applicant messages. Ignore them before
    # dereferencing effective_user or attempting to reply into a channel.
    if not update.effective_chat or update.effective_chat.type != "private":
        return
    if not update.effective_user:
        return
    uid = update.effective_user.id
    if is_admin(uid):
        return

    enqueue_deletion(uid, update.message.message_id, "applicant_identity_upload")
    await delete_message_tracked(context, uid, update.message.message_id, "applicant_identity_upload")

    async with submission_lock(uid):
        status = get_status(uid)
        stage, payload = get_session(uid)
        if status not in ("new", "expired"):
            await send_ui_message(
                uid,
                "<h2>REQUEST ALREADY RECORDED</h2><p>Your account already has an application or decision on file.</p>",
                reply_markup=main_menu(uid),
            )
            return
        if stage not in ("license", "selfie"):
            await send_ui_message(
                uid,
                "<p>Use the buttons below to begin verification.</p>",
                reply_markup=main_menu(uid),
            )
            return
        if not session_dob_is_eligible(payload.get("dob"), local_community_date()):
            clear_session(uid)
            await send_ui_message(
                uid,
                "<h2>VERIFICATION UPDATE</h2><p>Age requirements have changed. Restart verification and select your date of birth again.</p>",
                reply_markup=main_menu(uid),
            )
            return

        if stage == "license":
            payload["license_file"] = file_ref
            # Persist the new stage before updating Telegram so a transient edit
            # failure cannot leave the applicant's saved state one step behind.
            save_session(uid, "selfie", payload)
            await edit_prompt(
                context,
                uid,
                payload,
                "<h2>03 / 03</h2><h3>FACE PHOTO</h3><p>"
                "Tap the attachment icon (📎), select Gallery or Photos, and upload a clear selfie showing your face. "
                "</p><footer>Send as a photo or image file to preserve original quality.</footer>",
                cancel_button(),
            )
            return

        license_file = payload.get("license_file")
        if not license_file and payload.get("license_file_id"):
            license_file = {"kind": "photo", "file_id": payload["license_file_id"]}
        dob = payload.get("dob")
        if not license_file or not dob:
            clear_session(uid)
            await send_ui_message(
                uid,
                "<h2>SESSION INCOMPLETE</h2><p>Start again from the main screen.</p>",
                reply_markup=main_menu(uid),
            )
            return

        # Ensure first-time applicants have a row before the compare-and-set.
        ensure_user(uid)

        # Reserve and complete this applicant's submission under a per-user lock.
        # Recovery and cancellation use the same lock, so they cannot mistake a
        # live Telegram upload for a crashed worker or cancel half a submission.
        reserved = transition_user(uid, "new", "submitting")
        if not reserved:
            reserved = transition_user(uid, "expired", "submitting")
        if not reserved:
            await send_ui_message(
                uid,
                "<h2>REQUEST ALREADY RECORDED</h2><p>Your submission is already being processed.</p>",
                reply_markup=main_menu(uid),
            )
            return

        user = update.effective_user
        username = "@" + user.username if user.username else "(no username)"
        review_ids = []
        submission_committed = False
        try:
            record_profile(user)
            review_html = (
                "<b>NEW APPLICATION</b>\n"
                + "CASE ID · <code>" + str(uid) + "</code>\n"
                + escape(user.full_name) + "\n"
                + escape(username) + "\n"
                + "DOB · <code>" + escape(dob) + "</code>\n"
                + "<i>Manual review only · authenticity and liveness are not verified.</i>"
            )
            caption, caption_entities = rich_content(review_html)
            keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton("Approve", callback_data=f"admin:approve:{uid}"),
                 InlineKeyboardButton("Reject", callback_data=f"admin:reject:{uid}")],
            ])
            set_review_evidence(uid, dob, (license_file, file_ref))
            review_ids.extend(await send_review_album(
                ADMIN_ID, (license_file, file_ref), caption, caption_entities, keyboard
            ))
            # Persist Telegram IDs while still submitting so crash recovery can
            # enqueue deletion of a completed album before resetting the state.
            db.execute(
                "UPDATE users SET review_message_ids=?,updated_at=? WHERE user_id=? AND status='submitting'",
                (json.dumps(review_ids), now(), uid),
            )
            db.commit()
            if not transition_user(uid, "submitting", "pending", review_ids):
                # A concurrent withdrawal or state change won. Remove the review
                # material rather than resurrecting the application.
                for mid in review_ids:
                    await delete_message_tracked(context, ADMIN_ID, mid, f"review:{uid}")
                clear_review_evidence(uid)
                clear_session(uid)
                return
            submission_committed = True
            clear_session(uid)
            try:
                audit(uid, uid, "application_submitted")
            except Exception:
                # The pending state and review evidence are already committed.
                log.exception("Application %s is pending but its audit event failed", uid)
        except Exception:
            # Once pending is committed, never roll back or delete its review
            # album because a later notification/audit operation failed.
            if submission_committed or get_status(uid) in ("pending", "approved", "rejected", "revoked", "banned", "unbanning"):
                try:
                    clear_session(uid)
                except Exception:
                    log.exception("Could not clear residual session after committed submission for %s", uid)
                log.exception("Application %s was already committed; post-submit processing failed", uid)
                return
            log.exception("Could not submit review for applicant %s", uid)
            for mid in review_ids:
                await delete_message_tracked(context, ADMIN_ID, mid, f"failed_submission:{uid}")
            transition_user(uid, "submitting", "new")
            clear_review_evidence(uid)
            clear_session(uid)
            try:
                await send_ui_message(
                    uid,
                    "<h2>SUBMISSION NOT SENT</h2><p>Your application was not recorded. Please try again later.</p>",
                    reply_markup=main_menu(uid),
                )
            except Exception:
                log.exception("Could not notify applicant %s that submission failed", uid)
            return

    # Applicant confirmation is deliberately outside the submission critical
    # section. Failure to edit the old prompt must not roll back a pending case.
    try:
        await edit_prompt(
            context,
            uid,
            payload,
            "<h2>REQUEST RECEIVED</h2>"
            "<p>Your materials are with the administrator for review.</p>"
            "<footer>You will receive a message when a decision is made.</footer>",
            main_menu(uid),
        )
    except Exception:
        log.exception("Application %s is pending but its confirmation prompt could not be updated", uid)
        try:
            await upsert_ui_message(
                uid,
                uid,
                "home",
                "<h2>REQUEST RECEIVED</h2><p>Your materials are with the administrator for review.</p>",
                main_menu(uid),
            )
        except Exception:
            log.exception("Could not send fallback submission confirmation to applicant %s", uid)


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await process_upload(update, context, {"kind": "photo", "file_id": update.message.photo[-1].file_id})


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    doc = update.message.document
    if update.effective_chat.type != "private":
        await send_ui_message(update.effective_chat.id, "<h3>PRIVATE CHAT REQUIRED</h3><p>Continue verification in a private chat with this bot.</p>")
        return
    if doc.mime_type not in {"image/jpeg", "image/png", "image/webp"} or (doc.file_size and doc.file_size > 10 * 1024 * 1024):
        uid = update.effective_user.id
        await delete_message_tracked(context, uid, update.message.message_id, "rejected_identity_document")
        stage, payload = get_session(uid)
        await edit_prompt(
            context, uid, payload,
            "<h3>FILE NOT ACCEPTED</h3><p>Send a JPEG, PNG, or WEBP image up to 10 MB.</p>",
            cancel_button() if stage in ("license", "selfie") else main_menu(uid))
        if stage:
            save_session(uid, stage, payload)
        return
    await process_upload(update, context, {"kind": "document", "file_id": doc.file_id})


async def startup_maintenance(app):
    # Hide the command menu; the platform's built-in Start action still bootstraps private chats.
    try:
        await telegram_api("setMyCommands", {"commands": []})
    except TelegramError:
        log.exception("Could not clear the bot command menu")
    db.execute("DELETE FROM settings WHERE key IN ('verification_channel_id','verification_post_id')")
    db.commit()
    expired = expire_sessions(24)
    pending_expired = await expire_pending_applications(app)
    if expired or pending_expired:
        log.info("Expired %s abandoned sessions and %s stale applications.", expired, pending_expired)
    async with account_action_lock():
        reconcile_terminal_review_evidence()
    await retry_deletions(app)
    await retry_community_removals(app)
    await retry_pending_user_status_notices()
    app.create_task(maintenance_loop(app))


async def expire_pending_applications(context, days=1):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    rows = db.execute("SELECT user_id FROM users WHERE status='pending' AND updated_at < ?", (cutoff,)).fetchall()
    stale_submissions = db.execute(
        "SELECT user_id FROM users WHERE status='submitting' AND updated_at < ?",
        ((datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat(),),
    ).fetchall()
    for stale in stale_submissions:
        uid = stale["user_id"]
        async with submission_lock(uid):
            recovered = False
            recovered_album_ids = False
            recovered_evidence = False
            # Reconcile any album whose Telegram send completed before a worker crash.
            with db.transaction():
                row = db.execute(
                    "SELECT review_message_ids FROM users WHERE user_id=? AND status='submitting'",
                    (uid,),
                ).fetchone()
                if not row:
                    continue
                try:
                    ids = json.loads(row["review_message_ids"] or "[]")
                except (TypeError, json.JSONDecodeError):
                    ids = []
                evidence = db.execute(
                    "SELECT 1 FROM review_evidence WHERE user_id=?", (uid,)
                ).fetchone()
                if ids:
                    # The album IDs were committed before the worker crashed. Keep
                    # the delivered review album and evidence; deleting either here
                    # would silently discard a successfully submitted application.
                    changed = db.execute(
                        "UPDATE users SET status='pending',updated_at=? "
                        "WHERE user_id=? AND status='submitting'",
                        (now(), uid),
                    ).rowcount
                    if changed == 1:
                        db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
                        recovered = True
                        recovered_album_ids = True
                        recovered_evidence = bool(evidence)
                        recovery_event = "submission_recovered_for_admin_review"
                elif evidence:
                    # The Telegram send may have completed just before the worker
                    # died, but its message IDs were not committed. Preserve the
                    # evidence and move the case to pending so an admin can restore
                    # the review album instead of silently losing the application.
                    changed = db.execute(
                        "UPDATE users SET status='pending',review_message_ids='[]',updated_at=? "
                        "WHERE user_id=? AND status='submitting'",
                        (now(), uid),
                    ).rowcount
                    if changed == 1:
                        db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
                        recovered = True
                        recovery_event = "submission_recovered_for_admin_review"
                else:
                    changed = db.execute(
                        "UPDATE users SET status='new',dob=NULL,review_message_ids='[]',updated_at=? "
                        "WHERE user_id=? AND status='submitting'",
                        (now(), uid),
                    ).rowcount
                    if changed == 1:
                        db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
                        recovered = True
                        recovery_event = "submission_reservation_expired"
        if recovered:
            audit(ADMIN_ID, uid, recovery_event)
            if recovery_event == "submission_recovered_for_admin_review":
                try:
                    if recovered_album_ids and recovered_evidence:
                        detail = (
                            "The original review album and its stored evidence were preserved. "
                            "Continue reviewing that existing album; do not restore a duplicate."
                        )
                    elif recovered_album_ids:
                        detail = (
                            "The original review album was preserved, but its database evidence record "
                            "is missing. Inspect the existing Telegram album; do not restore a duplicate."
                        )
                    else:
                        detail = (
                            "The evidence was preserved, but no album IDs were saved. Restore the case "
                            "from Review Queue, then check this chat for an earlier album with the same "
                            "Case ID and manually delete any duplicate."
                        )
                    await send_ui_message(
                        ADMIN_ID,
                        "<h2>SUBMISSION RECOVERED FOR REVIEW</h2>"
                        f"<p>Case <code>{uid}</code> has been restored to the review queue.</p>"
                        f"<p>{detail}</p>",
                    )
                except TelegramError:
                    log.exception("Could not alert administrator about recovered submission %s", uid)
    expired_count = 0
    for row in rows:
        uid = row["user_id"]
        # The state claim and durable deletion outbox are one transaction.
        # A crash after commit cannot strand review evidence without a retry task.
        if not claim_expiration_and_queue_cleanup(uid):
            continue
        audit(ADMIN_ID, uid, "application_expired")
        expired_count += 1
    return expired_count


async def maintenance_loop(app):
    while True:
        await asyncio.sleep(900)
        try:
            expired = expire_sessions(24)
            pending_expired = await expire_pending_applications(app)
            await retry_deletions(app)
            await retry_community_removals(app)
            await retry_pending_user_status_notices()
            if pending_expired:
                log.info("Expired %s stale pending applications.", pending_expired)
            if expired:
                log.info("Expired %s abandoned verification sessions.", expired)
        except Exception:
            log.exception("Scheduled privacy maintenance failed")
            try:
                await send_ui_message(ADMIN_ID, "<h3>PRIVACY CLEANUP FAILED</h3><p>Check service logs.</p>")
            except TelegramError:
                pass


async def handle_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    error = context.error
    log.error("Unhandled bot exception: %s", type(error).__name__, exc_info=(type(error), error, error.__traceback__))
    try:
        await send_ui_message(ADMIN_ID,
            f"<h3>BOT ERROR</h3><p><code>{type(error).__name__}</code></p><footer>Check service logs for details.</footer>")
    except TelegramError:
        log.exception("Could not deliver error alert to administrator")


async def handle_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Remove users added directly to the private community without approval."""
    change = update.chat_member
    if not change or change.chat.id != CHANNEL_ID:
        return
    member = change.new_chat_member
    user = member.user
    if user.is_bot or user.id == ADMIN_ID:
        return
    is_present = member.status in ("member", "administrator", "creator") or (
        member.status == "restricted" and getattr(member, "is_member", False)
    )
    if not is_present:
        return
    record_profile(user)
    async with account_action_lock():
        status = get_status(user.id)
        if direct_membership_decision(status) == "keep":
            return
        # Persist the removal before calling Telegram. A transient API failure
        # must survive worker restarts and be retried by maintenance.
        action = "ban" if status == "banned" else "remove" if status == "revoked" else "direct_remove"
        if status == "unbanning":
            # The person is already in the channel despite an unban in progress.
            # Remove them while leaving the account unbanned and eligible to restart.
            db.execute(
                "INSERT INTO community_removal_tasks(user_id,attempts,created_at,next_attempt_at,action) "
                "VALUES(?,0,?,?,'direct_remove') ON CONFLICT(user_id) DO UPDATE SET "
                "attempts=0,last_error=NULL,next_attempt_at=excluded.next_attempt_at,action='direct_remove'",
                (user.id, now(), now()),
            )
        else:
            db.execute(
                "INSERT INTO community_removal_tasks(user_id,attempts,created_at,next_attempt_at,action) "
                "VALUES(?,0,?,? ,?) ON CONFLICT(user_id) DO NOTHING",
                (user.id, now(), now(), action),
            )
        db.commit()
    await retry_community_removals(context, limit=1, only_user_id=user.id)


async def handle_join_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    request = update.chat_join_request
    if request.chat.id != CHANNEL_ID:
        return
    record_profile(request.from_user)
    uid = request.from_user.id
    async with account_action_lock():
        # Read authorization while holding the same lock used by revocation.
        # A request cannot pass an approved-state check concurrently with revoke.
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
    acquire_worker_lock()
    app = Application.builder().token(TOKEN).defaults(
        Defaults(parse_mode=ParseMode.HTML)
    ).build()
    private_chat = filters.ChatType.PRIVATE
    app.add_handler(MessageHandler(private_chat & filters.ALL, track_incoming_message), group=-1)
    app.add_handler(CommandHandler("start", start, filters=private_chat))
    app.add_handler(CallbackQueryHandler(callback_router, pattern=r"^(user|admin):"))
    app.add_handler(ChatJoinRequestHandler(handle_join_request))
    app.add_handler(ChatMemberHandler(handle_chat_member, ChatMemberHandler.CHAT_MEMBER))
    app.post_init = startup_maintenance
    app.post_shutdown = close_api_client
    # Explicitly scope every applicant message handler to private chats.
    app.add_handler(MessageHandler(private_chat & filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(private_chat & filters.Document.IMAGE, handle_document))
    app.add_handler(MessageHandler(private_chat & filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_error_handler(handle_error)
    # This bot only needs private messages, callbacks, and join requests.
    # Excluding channel_post/edited_channel_post prevents ordinary channel
    # publishing from entering the applicant workflow at all.
    app.run_polling(allowed_updates=["message", "callback_query", "chat_join_request", "chat_member"])


if __name__ == "__main__":
    main()
