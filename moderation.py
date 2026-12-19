"""Moderation handlers. The entry point supplies the shared bot runtime."""
from datetime import datetime, timedelta, timezone

from telegram.error import TelegramError

from config import ADMIN_ID, CHANNEL_ID
from database import db


async def revoke_account(runtime, context, target_id, actor_id=ADMIN_ID):
    """Serialize revocation with join-request admission and invitation delivery."""
    if actor_id != ADMIN_ID:
        raise PermissionError("Only the configured administrator may revoke access.")
    async with runtime.account_action_lock():
        result = await runtime._revoke_account_locked(context, target_id, actor_id)
    # Notify outside the account lock; the notification helper acquires it
    # independently to serialize delivery with reapplication and retry sweeps.
    if result.get("removed") and result.get("invite_revoked"):
        await runtime.notify_reapplication_ready(context, target_id)
    return result


async def _revoke_account_locked(runtime, context, target_id, actor_id):
    """Atomically revoke authorization and persist community removal before API calls."""
    if target_id <= 0 or target_id == ADMIN_ID:
        raise ValueError("Invalid revocation target.")
    if runtime.get_status(target_id) == "banned":
        return {"status": "banned", "removed": False, "invite_revoked": True}
    with db.transaction():
        db.execute(
            "INSERT INTO users(user_id,status,dob,updated_at,review_message_ids,keep_review,source) "
            "VALUES(?,'revoked',NULL,?,'[]',0,'revoked') "
            "ON CONFLICT(user_id) DO UPDATE SET status='revoked',dob=NULL,updated_at=excluded.updated_at,source='revoked'",
            (target_id, runtime.now()),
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
            (target_id, runtime.now(), runtime.now()),
        )

    # Join requests now fail closed; removal is durable even if this worker stops.
    await runtime.delete_review_messages(context, target_id)

    invite = db.execute(
        "SELECT invite_link FROM invite_links WHERE user_id=?", (target_id,)
    ).fetchone()
    invite_revoked = invite is None
    if invite:
        try:
            await context.bot.revoke_chat_invite_link(CHANNEL_ID, invite["invite_link"])
        except TelegramError:
            runtime.log.exception("Could not revoke outstanding invite for %s", target_id)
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
        runtime.log.exception("Could not remove revoked user %s; durable retry remains queued", target_id)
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

    runtime.audit(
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


async def ban_account(runtime, context, target_id, actor_id=ADMIN_ID):
    """Persist a terminal ban before Telegram side effects; retry failures durably."""
    if actor_id != ADMIN_ID:
        raise PermissionError("Only the configured administrator may ban members.")
    if target_id <= 0 or target_id == ADMIN_ID:
        raise ValueError("Invalid ban target.")
    async with runtime.account_action_lock():
        if not runtime.has_interacted_with_bot(target_id):
            raise ValueError("Cannot ban an account that has never interacted with the bot.")
        previous_status = runtime.get_status(target_id)
        with db.transaction():
            if previous_status != "banned":
                db.execute("DELETE FROM settings WHERE key=?", (f"user_status_notice:{target_id}:banned",))
            db.execute("DELETE FROM settings WHERE key=?", (f"user_status_notice:{target_id}:reinstated",))
            runtime.queue_user_status_notice(target_id, "banned")
            db.execute(
                "INSERT INTO users(user_id,status,dob,updated_at,review_message_ids,keep_review,source) "
                "VALUES(?,'banned',NULL,?,'[]',0,'admin_ban') "
                "ON CONFLICT(user_id) DO UPDATE SET status='banned',dob=NULL,updated_at=excluded.updated_at,source='admin_ban'",
                (target_id, runtime.now()),
            )
            db.execute(
                "INSERT INTO community_removal_tasks(user_id,attempts,created_at,next_attempt_at,action) "
                "VALUES(?,0,?,?,'ban') ON CONFLICT(user_id) DO UPDATE SET attempts=0,last_error=NULL,next_attempt_at=excluded.next_attempt_at,action='ban'",
                (target_id, runtime.now(), runtime.now()),
            )
            runtime.queue_terminal_evidence_cleanup(target_id)
        await runtime.delete_review_messages(context, target_id)
        invite = db.execute("SELECT invite_link FROM invite_links WHERE user_id=?", (target_id,)).fetchone()
        invite_revoked = invite is None
        if invite:
            try:
                await context.bot.revoke_chat_invite_link(CHANNEL_ID, invite["invite_link"])
                db.execute("DELETE FROM invite_links WHERE user_id=?", (target_id,))
                db.commit()
                invite_revoked = True
            except TelegramError as exc:
                runtime.log.warning("Could not revoke invitation for banned account %s: %s", target_id, type(exc).__name__)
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
        runtime.audit(actor_id, target_id, 'member_banned', f'banned={banned};invite_revoked={invite_revoked}')
        # The account-level ban is authoritative even if Telegram removal is queued.
        # Notify users who have never submitted an application as well.
        await runtime.deliver_user_status_notice(target_id, "banned")
        return {"banned": banned, "invite_revoked": invite_revoked}


async def unban_account(runtime, context, target_id, actor_id=ADMIN_ID):
    """Persist a non-admissible unbanning state and durable unban task before side effects."""
    if actor_id != ADMIN_ID:
        raise PermissionError("Only the configured administrator may unban members.")
    if target_id <= 0 or target_id == ADMIN_ID:
        raise ValueError("Invalid unban target.")
    async with runtime.account_action_lock():
        if runtime.get_status(target_id) != "banned":
            return False
        # Keep admission closed until Telegram completes the unban.
        with db.transaction():
            db.execute("DELETE FROM settings WHERE key=?", (f"user_status_notice:{target_id}:reinstated",))
            db.execute("DELETE FROM settings WHERE key=?", (f"user_status_notice:{target_id}:banned",))
            db.execute(
                "UPDATE users SET status='unbanning',dob=NULL,updated_at=?,source='unbanning' WHERE user_id=? AND status='banned'",
                (runtime.now(), target_id),
            )
            db.execute("DELETE FROM sessions WHERE user_id=?", (target_id,))
            db.execute("DELETE FROM review_evidence WHERE user_id=?", (target_id,))
            db.execute(
                "INSERT INTO community_removal_tasks(user_id,attempts,last_error,created_at,next_attempt_at,action) "
                "VALUES(?,0,NULL,?,?,'unban') ON CONFLICT(user_id) DO UPDATE SET "
                "attempts=0,last_error=NULL,created_at=excluded.created_at,next_attempt_at=excluded.next_attempt_at,action='unban'",
                (target_id, runtime.now(), runtime.now()),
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
                    runtime.log.warning("Unbanned account %s still has an invitation awaiting revocation", target_id)
            with db.transaction():
                if invite_revoked:
                    db.execute(
                        "UPDATE users SET status='new',dob=NULL,review_message_ids='[]',keep_review=0,updated_at=?,source='unbanned' WHERE user_id=? AND status='unbanning'",
                        (runtime.now(), target_id),
                    )
                if invite_revoked:
                    runtime.queue_user_status_notice(target_id, "reinstated")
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
            runtime.log.warning("Unban for account %s remains queued for retry: %s", target_id, type(exc).__name__)
        ready = runtime.get_status(target_id) == "new" and not db.execute(
            "SELECT 1 FROM community_removal_tasks WHERE user_id=?", (target_id,)
        ).fetchone()
        if ready:
            await runtime.deliver_user_status_notice(target_id, "reinstated")
        runtime.audit(actor_id, target_id, "member_unbanned", "account reset to new after Telegram unban; invitation cleanup retries if needed")
        return "queued" if db.execute("SELECT 1 FROM community_removal_tasks WHERE user_id=?", (target_id,)).fetchone() else True
