import asyncio
import calendar
import json
import logging
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from functools import partial
from html import escape

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatJoinRequestHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    Defaults,
    MessageHandler,
    filters,
)

import administration
import applicant
import evidence
import invitations
import maintenance
import moderation
import notifications
import recovery
import uploads
from admission import direct_membership_decision
from config import ADMIN_ID, CHANNEL_ID, TOKEN, local_community_date
from database import DATABASE_URL, db
from database import DB_PATH as DB_PATH
from database import Database as Database
from formatting import rich_content, rich_reply_markup

# Fail before processing any updates if key material is missing.
vault = evidence.Vault.configured()

# Bind handlers once to this worker, including when launched as python bot.py.
runtime = sys.modules[__name__]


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
                data={"chat_id": str(chat_id), "media": json.dumps(media), "protect_content": "true"},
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
        messages = await telegram_api("sendMediaGroup", {"chat_id": chat_id, "media": media, "protect_content": True})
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
    row = current_application(uid)
    return row["status"] if row else "new"


def current_application(uid):
    row = get_user(uid)
    if row and row["status"] == "pending":
        saved = db.execute("SELECT created_at FROM review_evidence WHERE user_id=?", (uid,)).fetchone()
        if evidence.expired(row["updated_at"]) or (saved and evidence.expired(saved["created_at"])):
            if claim_expiration_and_queue_cleanup(uid):
                audit(ADMIN_ID, uid, "application_expired")
            return get_user(uid)
    return row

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
    case = os.urandom(10).hex()
    db.execute(
        """INSERT INTO review_evidence(user_id,dob,assets,created_at) VALUES(?,?,?,?)
           ON CONFLICT(user_id) DO UPDATE SET dob=excluded.dob,
           assets=excluded.assets,created_at=excluded.created_at""",
        (uid, vault.seal(f"dob:{uid}", dob),
         vault.seal(f"assets:{uid}", json.dumps(dict(case=case, files=normalized))), now()),
    )
    db.commit()
    return case


def read_case(uid):
    return evidence.review(db, vault, uid)


def get_review_evidence(uid):
    case = read_case(uid)
    return {"dob": case["dob"], "assets": case["assets"]} if case else None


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


is_permanent_status_notice_delivery_error = partial(notifications.is_permanent_status_notice_delivery_error, runtime)


queue_user_status_notice = partial(notifications.queue_user_status_notice, runtime)


deliver_user_status_notice = partial(notifications.deliver_user_status_notice, runtime)


retry_pending_user_status_notices = partial(notifications.retry_pending_user_status_notices, runtime)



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
    row = db.execute("SELECT stage,payload,updated_at FROM sessions WHERE user_id=?", (uid,)).fetchone()
    if not row:
        return None, {}
    if evidence.expired(row["updated_at"]):
        clear_session(uid)
        return None, {}
    try:
        return row["stage"], json.loads(vault.open(f"payload:{uid}", row["payload"]))
    except (TypeError, ValueError):
        return None, {}


def save_session(uid, stage, payload=None):
    db.execute("""
      INSERT INTO sessions(user_id,stage,payload,updated_at) VALUES(?,?,?,?)
      ON CONFLICT(user_id) DO UPDATE SET stage=excluded.stage,
      payload=excluded.payload,updated_at=excluded.updated_at
    """, (uid, stage, vault.seal(f"payload:{uid}", json.dumps(payload or {})), now()))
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
    if status == "approved":
        buttons.append([InlineKeyboardButton("Refresh invitation", callback_data="user:refreshinvite")])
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
        [InlineKeyboardButton("Delivery issues", callback_data="admin:issues"),
         InlineKeyboardButton("System status", callback_data="admin:health")],
        [InlineKeyboardButton("Retry privacy cleanup", callback_data="admin:cleanup")],
    ])


def cancel_button():
    return InlineKeyboardMarkup([[InlineKeyboardButton("Cancel", callback_data="user:cancel")]])


def upload_controls(stage):
    rows = [[InlineKeyboardButton("Correct date of birth", callback_data="user:correctdob")]]
    if stage == "selfie":
        rows.insert(0, [InlineKeyboardButton("Replace ID", callback_data="user:replaceid")])
    return InlineKeyboardMarkup(rows + list(cancel_button().inline_keyboard))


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
                message = "<h2>VERIFICATION APPROVED</h2><p>Your verification is approved, but the private invitation is not currently available. Refresh it below.</p>"
                markup = main_menu(uid)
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
        row = current_application(uid)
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
        case = read_case(uid)["case"]
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("Approve", callback_data=f"admin:approve:{uid}:{case}"),
             InlineKeyboardButton("Reject", callback_data=f"admin:reject:{uid}:{case}")],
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
            "UPDATE users SET review_message_ids=? WHERE user_id=? AND status='pending'",
            (json.dumps(message_ids), uid),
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


send_approval_notification = partial(invitations.send_approval_notification, runtime)

send_invitation = partial(invitations.send_invitation, runtime)


_send_invitation_locked = partial(invitations._send_invitation_locked, runtime)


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


show_pending = partial(administration.show_pending, runtime)


show_member_selector = partial(administration.show_member_selector, runtime)


select_member = partial(administration.select_member, runtime)


admin_callback = partial(administration.admin_callback, runtime)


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


dispatch_callback = partial(applicant.dispatch_callback, runtime)


async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Dispatch every inline-button action and give the user a visible failure state."""
    query = update.callback_query
    try:
        await dispatch_callback(update, context)
    except Exception as exc:
        log.exception("Button action failed (%s)", (query.data or "unknown").split(":")[0])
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
                f"<h3>BUTTON ACTION FAILED</h3><p><code>{escape((query.data or 'unknown').split(':')[0])}</code></p>"
                f"<footer>{escape(type(exc).__name__)}"
                + (": " + escape(str(exc).replace(TOKEN, "[redacted]")[:240])
                   if isinstance(exc, TelegramError) else "") + "</footer>")
        except Exception:
            log.exception("Could not alert administrator about button failure")


revoke_account = partial(moderation.revoke_account, runtime)


_revoke_account_locked = partial(moderation._revoke_account_locked, runtime)


ban_account = partial(moderation.ban_account, runtime)


unban_account = partial(moderation.unban_account, runtime)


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

process_upload = partial(uploads.process_upload, runtime)


handle_photo = partial(uploads.handle_photo, runtime)


handle_document = partial(uploads.handle_document, runtime)


startup_maintenance = partial(maintenance.startup_maintenance, runtime)


expire_pending_applications = partial(maintenance.expire_pending_applications, runtime)


retry_joins = partial(maintenance.retry_joins, runtime)


maintenance_once = partial(maintenance.maintenance_once, runtime)


maintenance_loop = partial(maintenance.maintenance_loop, runtime)


stop_maintenance = partial(maintenance.stop_maintenance, runtime)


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
        stamp = getattr(request, "date", None)
        recovery.enqueue(db, uid, stamp.astimezone(timezone.utc).isoformat() if stamp else now())
        await recovery.deliver(db, context.bot, CHANNEL_ID, uid, get_status)


def main():
    acquire_worker_lock()
    evidence.migrate(db, vault)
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
    app.post_stop = stop_maintenance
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
