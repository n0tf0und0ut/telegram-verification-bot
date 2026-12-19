"""Maintenance handlers. The entry point supplies the shared bot runtime."""
import asyncio
import json
from datetime import datetime, timedelta, timezone

from telegram.error import TelegramError

import recovery
from config import ADMIN_ID, CHANNEL_ID
from database import db


async def startup_maintenance(runtime, app):
    # Hide the command menu; the platform's built-in Start action still bootstraps private chats.
    try:
        await runtime.telegram_api("setMyCommands", {"commands": []})
    except TelegramError:
        runtime.log.exception("Could not clear the bot command menu")
    db.execute("DELETE FROM settings WHERE key IN ('verification_channel_id','verification_post_id')")
    db.commit()
    await runtime.maintenance_once(app)
    app.bot_data["maintenance"] = asyncio.create_task(runtime.maintenance_loop(app))


async def expire_pending_applications(runtime, context, days=1):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    rows = db.execute(
        "SELECT u.user_id FROM users u LEFT JOIN review_evidence e ON e.user_id=u.user_id "
        "WHERE u.status='pending' AND (u.updated_at<=? OR e.created_at<=?)", (cutoff, cutoff)
    ).fetchall()
    stale_submissions = db.execute(
        "SELECT user_id FROM users WHERE status='submitting' AND updated_at < ?",
        ((datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat(),),
    ).fetchall()
    for stale in stale_submissions:
        uid = stale["user_id"]
        async with runtime.submission_lock(uid):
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
                        (runtime.now(), uid),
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
                        (runtime.now(), uid),
                    ).rowcount
                    if changed == 1:
                        db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
                        recovered = True
                        recovery_event = "submission_recovered_for_admin_review"
                else:
                    changed = db.execute(
                        "UPDATE users SET status='new',dob=NULL,review_message_ids='[]',updated_at=? "
                        "WHERE user_id=? AND status='submitting'",
                        (runtime.now(), uid),
                    ).rowcount
                    if changed == 1:
                        db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
                        recovered = True
                        recovery_event = "submission_reservation_expired"
        if recovered:
            runtime.audit(ADMIN_ID, uid, recovery_event)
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
                    await runtime.send_ui_message(
                        ADMIN_ID,
                        "<h2>SUBMISSION RECOVERED FOR REVIEW</h2>"
                        f"<p>Case <code>{uid}</code> has been restored to the review queue.</p>"
                        f"<p>{detail}</p>",
                    )
                except TelegramError:
                    runtime.log.exception("Could not alert administrator about recovered submission %s", uid)
    expired_count = 0
    for row in rows:
        uid = row["user_id"]
        # The state claim and durable deletion outbox are one transaction.
        # A crash after commit cannot strand review evidence without a retry task.
        if not runtime.claim_expiration_and_queue_cleanup(uid):
            continue
        runtime.audit(ADMIN_ID, uid, "application_expired")
        expired_count += 1
    return expired_count


async def retry_joins(runtime, context):
    rows = db.execute("SELECT user_id FROM join_tasks WHERE attempts<? AND due<=? ORDER BY due LIMIT 50",
                      (recovery.MAX_ATTEMPTS, runtime.now())).fetchall()
    for row in rows:
        async with runtime.account_action_lock():
            await recovery.deliver(db, context.bot, CHANNEL_ID, row["user_id"], runtime.get_status)


async def maintenance_once(runtime, app):
    async def sessions():
        runtime.expire_sessions(24)

    async def reconcile():
        async with runtime.account_action_lock():
            runtime.reconcile_terminal_review_evidence()

    failures = await recovery.sweep([
        ("sessions", sessions), ("expiry", lambda: runtime.expire_pending_applications(app)),
        ("evidence", reconcile), ("deletion", lambda: runtime.retry_deletions(app)),
        ("removals", lambda: runtime.retry_community_removals(app)),
        ("notices", runtime.retry_pending_user_status_notices), ("joins", lambda: runtime.retry_joins(app)),
    ])
    if failures:
        try:
            await runtime.send_ui_message(ADMIN_ID, "<h3>Maintenance failed</h3><p>" + ", ".join(failures) + "</p>")
        except TelegramError:
            runtime.log.exception("Could not send maintenance notice")


async def maintenance_loop(runtime, app):
    deadline = asyncio.get_running_loop().time() + 900
    while True:
        await asyncio.sleep(30)
        if asyncio.get_running_loop().time() >= deadline:
            await runtime.maintenance_once(app)
            deadline = asyncio.get_running_loop().time() + 900
        else:
            await recovery.sweep([("joins", lambda: runtime.retry_joins(app))])


async def stop_maintenance(runtime, app):
    task = app.bot_data.pop("maintenance", None)
    if task:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
