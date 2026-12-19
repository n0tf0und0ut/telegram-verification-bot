"""Administration handlers. The entry point supplies the shared bot runtime."""
import json
from html import escape

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError

import evidence
import operations
import recovery
from age_check import session_dob_is_eligible
from config import ADMIN_ID, CHANNEL_ID, local_community_date
from database import db


async def show_pending(runtime, q, page=0):
    for item in db.execute("SELECT user_id FROM users WHERE status='pending'").fetchall():
        runtime.current_application(item["user_id"])
    rows = db.execute(
        "SELECT user_id,updated_at FROM users WHERE status='pending' ORDER BY updated_at LIMIT 8 OFFSET ?",
        (page * 8,)).fetchall()
    buttons = []
    for row in rows:
        buttons.append([InlineKeyboardButton(
            runtime.member_label(row["user_id"]), callback_data=f"admin:applicant:{row['user_id']}")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("Previous", callback_data=f"admin:pending:{page-1}"))
    if len(rows) == 8:
        nav.append(InlineKeyboardButton("Next", callback_data=f"admin:pending:{page+1}"))
    if nav:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton("Back", callback_data="admin:home")])
    body = ("<ul>" + "".join(
        f"<li>{runtime.member_label(r['user_id'])} · {r['updated_at'][:16]}</li>" for r in rows
    ) + "</ul>") if rows else "<p>No applications are waiting.</p>"
    await runtime.edit_query(q, "<h2>REVIEW QUEUE</h2><p>Awaiting administrator decision</p><hr/>" + body,
                     reply_markup=InlineKeyboardMarkup(buttons))


async def show_member_selector(runtime, q, context, action, page=0):
    """List identities known to the bot; IDs remain internal callback/database keys."""
    page = max(0, min(int(page), 10000))
    legacy = db.execute(
        """SELECT u.user_id FROM users u LEFT JOIN user_profiles p ON p.user_id=u.user_id
           WHERE p.user_id IS NULL ORDER BY u.updated_at DESC LIMIT 40"""
    ).fetchall()
    for item in legacy:
        try:
            member = await context.bot.get_chat_member(CHANNEL_ID, item["user_id"])
            runtime.record_profile(member.user)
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
    await runtime.edit_query(q, f"<h2>{heading}</h2>{body}", reply_markup=InlineKeyboardMarkup(buttons))


async def select_member(runtime, q, context, action, target, page=0):
    if target <= 0 or target == ADMIN_ID:
        await runtime.edit_query(q, "<h2>INVALID TARGET</h2><p>This account cannot be selected.</p>", reply_markup=runtime.admin_menu())
        return
    status = runtime.get_status(target)
    label = runtime.member_label(target)
    if action == "ban" and not runtime.has_interacted_with_bot(target):
        await runtime.edit_query(q, "<h2>ACCOUNT NOT KNOWN</h2><p>A person must first interact with the bot or submit a community join request before they can be banned.</p>",
                         reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Back to people", callback_data=f"admin:members:ban:{page}")],
                                                             [InlineKeyboardButton("Dashboard", callback_data="admin:home")]]))
        return
    if action == "unban" and status != "banned":
        await runtime.edit_query(q, "<h2>NO LONGER BANNED</h2><p>This account is not in the banned list.</p>",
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
        await runtime.edit_query(q, f"<h2>MEMBER STATUS</h2><p><b>{label}</b></p><p>Current status: <b>{escape(status.upper())}</b></p>",
                         reply_markup=InlineKeyboardMarkup(controls))
    elif action == "allow":
        await runtime.edit_query(q, "<h2>USE APPLICATION REVIEW</h2><p>Authorize people by approving a submitted application in the review queue.</p>",
                         reply_markup=runtime.admin_menu())
    elif action == "unban":
        changed = await runtime.unban_account(context, target, actor_id=q.from_user.id)
        if changed is True:
            message = "Telegram ban removed. The person can start verification again as a new applicant."
        elif changed == "queued" and runtime.get_status(target) == "new":
            message = "Telegram ban removed. Verification is available; cleanup of the old invitation remains queued."
        elif changed == "queued":
            message = "Unban is queued for retry. Verification remains unavailable until Telegram confirms the unban."
        else:
            message = "This account is not currently banned."
        await runtime.edit_query(q, f"<h2>UNBAN RESULT</h2><p><b>{label}</b></p><p>{message}</p>", reply_markup=runtime.admin_menu())
    elif action in ("revoke", "ban"):
        is_ban = action == "ban"
        stage = "admin_ban_confirm" if is_ban else "admin_revoke_confirm"
        confirm = "ban_confirm" if is_ban else "revoke_confirm"
        cancel = "ban_cancel" if is_ban else "revoke_cancel"
        runtime.save_session(q.from_user.id, stage, {"target_id": target, "target_name": label, "target_status": status, "return_page": page})
        verb = "PERMANENT BAN" if is_ban else "ACCESS REVOCATION"
        consequence = ("This permanently blocks the account until explicitly unbanned."
                       if is_ban else "This revokes authorization, invalidates its invitation where possible, and attempts community removal.")
        await runtime.edit_query(q, f"<h2>CONFIRM {verb}</h2><p>Selected person: <b>{label}</b></p>"
                            f"<p>Current status: <b>{escape(status.upper())}</b></p><footer>{consequence}</footer>",
                         reply_markup=InlineKeyboardMarkup([
                             [InlineKeyboardButton("Confirm", callback_data=f"admin:{confirm}:{target}")],
                             [InlineKeyboardButton("Cancel", callback_data=f"admin:{cancel}")],
                         ]))
    else:
        await runtime.edit_query(q, "<h2>SELECTION UNAVAILABLE</h2>", reply_markup=runtime.admin_menu())


async def admin_callback(runtime, q, context, action, parts):
    uid = q.from_user.id
    if not runtime.is_admin(uid):
        await q.answer("Not authorized.", show_alert=True)
        return
    # Review-album decision buttons are separate case controls. Every other
    # admin callback must originate from the one currently registered dashboard.
    current_id = runtime.get_setting(f"ui_message:{uid}:home")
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

    if action in ("approve", "reject") and (not message or getattr(getattr(message, "chat", None), "id", None) != ADMIN_ID):
        await q.answer("Open the private review queue.", show_alert=True)
        return
    if message and action in ("approve", "reject"):
        # Approve/reject controls are valid only on the Telegram messages
        # recorded for that applicant's review album, never on an old dashboard.
        try:
            applicant_id = int(parts[2])
            applicant = runtime.get_user(applicant_id)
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
                    await runtime.disable_message_keyboard(uid, message_id)
                except TelegramError:
                    runtime.enqueue_deletion(uid, message_id, "stale_admin_review_control")
                    return
                await runtime.delete_message_tracked(context, uid, message_id, "stale_admin_review_control")
            return

    elif message and (
        (registered_id and str(message_id) != registered_id)
        or (not registered_id and tracked_message)
    ):
        await q.answer("This dashboard is no longer active. Open the current dashboard with /start.", show_alert=True)
        if tracked_message and message_id:
            try:
                await runtime.disable_message_keyboard(uid, message_id)
            except TelegramError:
                runtime.enqueue_deletion(uid, message_id, "stale_admin_dashboard")
                return
            await runtime.delete_message_tracked(context, uid, message_id, "stale_admin_dashboard")
        return
    await q.answer()
    if action == "home":
        runtime.clear_session(uid)
        await runtime.send_home(q, uid, edit=True)
    elif action in ("health", "issues", "retryjoins"):
        if action == "retryjoins":
            db.execute("UPDATE join_tasks SET attempts=0,due='' WHERE attempts>=?", (recovery.MAX_ATTEMPTS,))
            db.commit()
            await runtime.retry_joins(context)
        text, markup = await operations.status(db, context.bot, CHANNEL_ID, action == "health")
        await runtime.edit_query(q, text, reply_markup=markup)
    elif action == "pending":
        await runtime.show_pending(q, int(parts[2]))
    elif action in ("revoke", "ban", "unban", "status"):
        await runtime.show_member_selector(q, context, action, 0)
    elif action == "allow":
        await runtime.edit_query(q, "<h2>USE APPLICATION REVIEW</h2><p>Approve a submitted application from the review queue.</p>", reply_markup=runtime.admin_menu())
    elif action == "members":
        await runtime.show_member_selector(q, context, parts[2], int(parts[3]))
    elif action == "select":
        await runtime.select_member(q, context, parts[2], int(parts[3]), int(parts[4]))
    elif action == "applicant":
        applicant = int(parts[2])
        row = runtime.current_application(applicant)
        if not row or row["status"] != "pending":
            await runtime.edit_query(q, "<h2>APPLICATION UPDATED</h2><p>This application is no longer pending.</p>", reply_markup=runtime.admin_back())
            return
        restored = runtime.read_case(applicant) and await runtime.restore_review_evidence(context, applicant)
        if not restored:
            await runtime.edit_query(q, "<h2>REVIEW EVIDENCE UNAVAILABLE</h2><p>This pending application has no recoverable image archive. Do not approve or reject it without reviewing the original evidence.</p>", reply_markup=runtime.admin_back())
            return
        case = restored and runtime.read_case(applicant)
        if not case:
            return
        token = case["case"]
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("Approve", callback_data=f"admin:approve:{applicant}:{token}"),
             InlineKeyboardButton("Reject", callback_data=f"admin:reject:{applicant}:{token}")],
            [InlineKeyboardButton("Back to pending", callback_data="admin:pending:0")],
        ])
        await runtime.edit_query(q, 
            f"<h2>APPLICATION</h2><p><b>{runtime.member_label(applicant)}</b></p>"
            f"<p>Pending · {row['updated_at'][:16]}</p><hr/>"
            "<p>The date of birth and images were delivered to this private admin chat.</p>"
            "<footer>Use the decision controls attached to the submission.</footer>",
            reply_markup=keyboard)
    elif action in ("approve", "reject"):
        applicant = int(parts[2])
        status = "approved" if action == "approve" else "rejected"
        # Serialize the pending->decision transition with review restoration.
        # A restored album cannot be sent after the decision has been claimed.
        async with runtime.account_action_lock():
            row = runtime.current_application(applicant)
            case = runtime.read_case(applicant)
            valid = (row and row["status"] == "pending" and case and len(parts) == 4
                     and parts[3] == case["case"] and message is not None
                     and message.chat.id == ADMIN_ID and not evidence.expired(case["created"])
                     and (action == "reject" or session_dob_is_eligible(case["dob"], local_community_date())))
            claimed = bool(valid and runtime.transition_user(applicant, "pending", status))
        if not claimed:
            await runtime.edit_query(q, "<h2>REVIEW UNAVAILABLE</h2><p>Open the current review queue. This case changed, expired or lacks eligible evidence.</p>", reply_markup=runtime.admin_back())
            return
        # Claim the decision before external side effects; duplicate taps cannot
        # overwrite the decision or trigger a second invitation.
        await runtime.delete_review_messages(context, applicant)
        runtime.audit(uid, applicant, status)
        if status == "approved":
            delivery = await runtime.send_invitation(context, applicant)
            message = f"<p><b>{runtime.member_label(applicant)}</b> · APPROVED</p><footer>Invitation delivery: {escape(delivery)}.</footer>"
        else:
            try:
                await runtime.send_ui_message(applicant, "<h2>APPLICATION NOT APPROVED</h2><p>Contact the administrator if you believe this is an error.</p>")
            except TelegramError as exc:
                runtime.log.warning("Could not notify rejected applicant %s: %s", applicant, exc)
            message = f"{runtime.member_label(applicant)}: REJECTED."
        # Decision controls may originate from a review album, not the dashboard.
        # Reuse the canonical dashboard slot instead of sending another interface.
        await runtime.upsert_admin_dashboard(ADMIN_ID, message, runtime.admin_menu())
    elif action == "unban_target":
        try:
            target = int(parts[2])
        except (IndexError, TypeError, ValueError):
            target = 0
        if target <= 0 or target == ADMIN_ID:
            await runtime.edit_query(q, "<h2>INVALID TARGET</h2><p>This account cannot be moderated from this control.</p>", reply_markup=runtime.admin_menu())
            return
        changed = await runtime.unban_account(context, target, actor_id=uid)
        message = ("Telegram ban removed; account remains unauthorized." if changed is True else
                   "Unban/cleanup is queued for retry; account remains unauthorized and no ban retry can reverse the action." if changed == "queued" else
                   "Account is not currently banned.")
        await runtime.edit_query(q, f"<h2>UNBAN RESULT</h2><p><b>{runtime.member_label(target)}</b></p><p>{escape(message)}</p>", reply_markup=runtime.admin_menu())
    elif action in ("revoke_target", "ban_target"):
        try:
            target = int(parts[2])
        except (IndexError, TypeError, ValueError):
            target = 0
        if target <= 0 or target == ADMIN_ID:
            await runtime.edit_query(q, "<h2>INVALID TARGET</h2><p>This account cannot be moderated from this control.</p>", reply_markup=runtime.admin_menu())
            return
        is_ban = action == "ban_target"
        if is_ban and not runtime.has_interacted_with_bot(target):
            await runtime.edit_query(q, "<h2>ACCOUNT NOT KNOWN</h2><p>This person has never interacted with the bot. No ban was applied.</p>", reply_markup=runtime.admin_menu())
            return
        stage = "admin_ban_confirm" if is_ban else "admin_revoke_confirm"
        confirm = "ban_confirm" if is_ban else "revoke_confirm"
        cancel = "ban_cancel" if is_ban else "revoke_cancel"
        runtime.save_session(uid, stage, {"target_id": target, "target_name": runtime.member_label(target), "target_status": runtime.get_status(target)})
        status = runtime.get_status(target)
        verb = "PERMANENT BAN" if is_ban else "ACCESS REVOCATION"
        await runtime.edit_query(q, f"<h2>CONFIRM {verb}</h2><p>Selected person: <b>{runtime.member_label(target)}</b></p><p>Current status: <b>{escape(status.upper())}</b></p><footer>Confirm only if this is the intended Telegram account.</footer>",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Confirm", callback_data=f"admin:{confirm}:{target}")],
                                               [InlineKeyboardButton("Cancel", callback_data=f"admin:{cancel}")]]))
    elif action == "revoke_confirm":
        stage, payload = runtime.get_session(uid)
        try:
            target = int(parts[2])
            pending_target = int(payload.get("target_id", 0))
        except (IndexError, TypeError, ValueError):
            target = pending_target = 0
        if (stage != "admin_revoke_confirm" or target <= 0 or target != pending_target
                or runtime.get_status(target) != payload.get("target_status")):
            runtime.clear_session(uid)
            await runtime.edit_query(q, "<h2>CONFIRMATION EXPIRED</h2><p>No access was changed. Start the revoke action again if needed.</p>", reply_markup=runtime.admin_menu())
            return
        runtime.clear_session(uid)
        result = await runtime.revoke_account(context, target, actor_id=uid)
        if result.get("status") == "banned":
            await runtime.edit_query(q, "<h2>ACCOUNT IS BANNED</h2><p>Unban it first. This confirmation did not change access.</p>", reply_markup=runtime.admin_menu())
            return
        details = []
        details.append("The account was removed from the community." if result["removed"]
                       else "Removal could not be confirmed; future join requests will be declined.")
        if not result["invite_revoked"]:
            details.append("The outstanding invitation could not be revoked; its join requests will still be declined.")
        await runtime.edit_query(q,
            f"<h2>ACCESS REVOKED</h2><p><b>{runtime.member_label(target)}</b>.</p><footer>{escape(' '.join(details))}</footer>",
            reply_markup=runtime.admin_menu())
    elif action == "revoke_cancel":
        stage, _ = runtime.get_session(uid)
        if stage == "admin_revoke_confirm":
            runtime.clear_session(uid)
        await runtime.edit_query(q, "<h2>REVOCATION CANCELLED</h2><p>No access was changed.</p>", reply_markup=runtime.admin_menu())
    elif action == "ban_confirm":
        stage, payload = runtime.get_session(uid)
        try:
            target = int(parts[2])
            pending_target = int(payload.get("target_id", 0))
        except (IndexError, TypeError, ValueError):
            target = pending_target = 0
        if (stage != "admin_ban_confirm" or target <= 0 or target != pending_target
                or target == ADMIN_ID or runtime.get_status(target) != payload.get("target_status")):
            runtime.clear_session(uid)
            await runtime.edit_query(q, "<h2>INVALID BAN TARGET</h2><p>The confirmation is invalid or the account status changed. No ban was applied.</p>", reply_markup=runtime.admin_menu())
            return
        if not runtime.has_interacted_with_bot(target):
            runtime.clear_session(uid)
            await runtime.edit_query(q, "<h2>ACCOUNT NOT KNOWN</h2><p>This person has never interacted with the bot. No ban was applied.</p>", reply_markup=runtime.admin_menu())
            return
        runtime.clear_session(uid)
        result = await runtime.ban_account(context, target, actor_id=uid)
        message = "Permanent ban applied." if result["banned"] else "Ban is queued for retry; the account remains unauthorized."
        await runtime.edit_query(q, f"<h2>BAN RESULT</h2><p><b>{runtime.member_label(target)}</b></p><p>{escape(message)}</p>", reply_markup=runtime.admin_menu())
    elif action == "ban_cancel":
        stage, _ = runtime.get_session(uid)
        if stage == "admin_ban_confirm":
            runtime.clear_session(uid)
        await runtime.edit_query(q, "<h2>BAN CANCELLED</h2><p>No account was banned.</p>", reply_markup=runtime.admin_menu())
    elif action == "approved":
        page = max(0, min(int(parts[2]) if len(parts) > 2 else 0, 10000))
        page_size = 30
        total = db.execute("SELECT COUNT(*) n FROM users WHERE status='approved'").fetchone()["n"]
        rows = db.execute(
            "SELECT user_id,source FROM users WHERE status='approved' "
            "ORDER BY updated_at DESC,user_id DESC LIMIT ? OFFSET ?",
            (page_size, page * page_size),
        ).fetchall()
        buttons = [[InlineKeyboardButton(f"Resend · {runtime.member_label(r['user_id'])}"[:60], callback_data=f"admin:resend:{r['user_id']}")] for r in rows]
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
            f"<li>{runtime.member_label(r['user_id'])} · {escape(r['source'])}</li>" for r in rows
        ) + "</ul>") if rows else "<p>No approved accounts on this page.</p>"
        await runtime.edit_query(
            q,
            f"<h2>APPROVED ACCOUNTS</h2><p>Showing {start}–{end} of {total}. Select an account to resend its invitation.</p><hr/>" + body,
            reply_markup=InlineKeyboardMarkup(buttons),
        )
    elif action == "resend":
        target = int(parts[2])
        if runtime.get_status(target) != "approved":
            await runtime.edit_query(q, "<h2>ACCOUNT NOT APPROVED</h2><p>No active authorization was found.</p>", reply_markup=runtime.admin_back())
            return
        result = await runtime.send_invitation(context, target, force=True)
        invite_row = db.execute(
            "SELECT delivery_status,notification_status FROM invite_links WHERE user_id=?",
            (target,),
        ).fetchone()
        invite_state = invite_row["delivery_status"] if invite_row else "missing"
        notify_state = invite_row["notification_status"] if invite_row else "missing"
        await runtime.edit_query(q,
            f"<h2>INVITATION STATUS</h2><p><b>{runtime.member_label(target)}</b></p>"
            f"<p>Invitation: <b>{escape(invite_state.upper())}</b></p>"
            f"<p>Notification: <b>{escape(notify_state.upper())}</b></p>"
            f"<footer>Action result: {escape(result.upper())}</footer>",
            reply_markup=runtime.admin_back())
    elif action == "cleanup_ack":
        task_id = int(parts[2])
        task = db.execute(
            "SELECT id,message_id,reason,attempts FROM deletion_tasks WHERE id=?", (task_id,)
        ).fetchone()
        if (not task or not task["reason"].startswith("review:")
                or task["attempts"] < runtime.MAX_DELETION_ATTEMPTS):
            await runtime.edit_query(q, "<h2>CLEANUP ITEM UNAVAILABLE</h2><p>No matching review deletion is awaiting acknowledgement.</p>", reply_markup=runtime.admin_menu())
            return
        applicant = int(task["reason"].split(":", 1)[1])
        with db.transaction():
            user_row = runtime.get_user(applicant)
            if user_row:
                try:
                    refs = json.loads(user_row["review_message_ids"] or "[]")
                except (TypeError, json.JSONDecodeError):
                    refs = []
                refs = [mid for mid in refs if int(mid) != int(task["message_id"])]
                db.execute(
                    "UPDATE users SET review_message_ids=?,updated_at=? WHERE user_id=?",
                    (json.dumps(refs), runtime.now(), applicant),
                )
            db.execute("DELETE FROM deletion_tasks WHERE id=?", (task_id,))
        runtime.audit(ADMIN_ID, applicant, "review_deletion_manually_acknowledged", str(task["message_id"]))
        await runtime.edit_query(q, "<h2>DELETION ACKNOWLEDGED</h2><p>The review message was marked handled. Only use this after manually deleting it from the administrator chat.</p>", reply_markup=runtime.admin_menu())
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
            (runtime.now(),),
        )
        db.execute(
            "UPDATE community_removal_tasks SET attempts=0,next_attempt_at=?",
            (runtime.now(),),
        )
        db.commit()
        await runtime.retry_deletions(context)
        await runtime.retry_community_removals(context)
        remaining = db.execute("SELECT COUNT(*) n FROM deletion_tasks").fetchone()["n"]
        removals = db.execute("SELECT COUNT(*) n FROM community_removal_tasks").fetchone()["n"]
        exhausted = db.execute(
            "SELECT id,message_id,reason FROM deletion_tasks WHERE attempts>=? "
            "AND substr(reason,1,7)='review:' ORDER BY id LIMIT 8",
            (runtime.MAX_DELETION_ATTEMPTS,),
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
        await runtime.edit_query(q, f"<h2>PRIVACY CLEANUP</h2><p>Outstanding message deletions: <b>{remaining}</b></p><p>Outstanding community removals: <b>{removals}</b></p>{notice}", reply_markup=ack_markup if exhausted else runtime.admin_back())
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
            f" · {runtime.member_label(r['target_id'])}"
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
        await runtime.edit_query(q, f"<h2>RECENT ACTIVITY</h2><p>Page {page + 1} · newest first</p>{body}",
                         reply_markup=InlineKeyboardMarkup(buttons))
    elif action == "stats":
        rows = db.execute("SELECT status,COUNT(*) n FROM users GROUP BY status").fetchall()
        body = ("<ul>" + "".join(
            f"<li><b>{escape(r['status'].title())}</b> · {r['n']}</li>" for r in rows
        ) + "</ul>") if rows else "<p>No records.</p>"
        await runtime.edit_query(q, "<h2>VERIFICATION OVERVIEW</h2><hr/>" + body, reply_markup=runtime.admin_back())
    else:
        await runtime.edit_query(q, "<h2>BUTTON UNAVAILABLE</h2><p>Return to the dashboard and try again.</p>",
                         reply_markup=runtime.admin_back())
