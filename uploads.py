"""Uploads handlers. The entry point supplies the shared bot runtime."""
import json
from html import escape

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from age_check import session_dob_is_eligible
from config import ADMIN_ID, local_community_date
from database import db
from formatting import rich_content


async def process_upload(runtime, update: Update, context: ContextTypes.DEFAULT_TYPE, file_ref):
    # Channel/group posts are not applicant messages. Ignore them before
    # dereferencing effective_user or attempting to reply into a channel.
    if not update.effective_chat or update.effective_chat.type != "private":
        return
    if not update.effective_user:
        return
    uid = update.effective_user.id
    if runtime.is_admin(uid):
        return

    runtime.enqueue_deletion(uid, update.message.message_id, "applicant_identity_upload")
    await runtime.delete_message_tracked(context, uid, update.message.message_id, "applicant_identity_upload")

    async with runtime.submission_lock(uid):
        status = runtime.get_status(uid)
        stage, payload = runtime.get_session(uid)
        if status not in ("new", "expired"):
            await runtime.send_ui_message(
                uid,
                "<h2>REQUEST ALREADY RECORDED</h2><p>Your account already has an application or decision on file.</p>",
                reply_markup=runtime.main_menu(uid),
            )
            return
        if stage not in ("license", "selfie"):
            await runtime.send_ui_message(
                uid,
                "<p>Use the buttons below to begin verification.</p>",
                reply_markup=runtime.main_menu(uid),
            )
            return
        if not session_dob_is_eligible(payload.get("dob"), local_community_date()):
            runtime.clear_session(uid)
            await runtime.send_ui_message(
                uid,
                "<h2>VERIFICATION UPDATE</h2><p>Age requirements have changed. Restart verification and select your date of birth again.</p>",
                reply_markup=runtime.main_menu(uid),
            )
            return

        if stage == "license":
            payload["license_file"] = file_ref
            # Persist the new stage before updating Telegram so a transient edit
            # failure cannot leave the applicant's saved state one step behind.
            runtime.save_session(uid, "selfie", payload)
            await runtime.edit_prompt(
                context,
                uid,
                payload,
                "<h2>03 / 03</h2><h3>FACE PHOTO</h3><p>"
                "Tap the attachment icon (📎), select Gallery or Photos, and upload a clear selfie showing your face. "
                "</p><footer>Send as a photo or image file to preserve original quality.</footer>",
                runtime.upload_controls("selfie"),
            )
            return

        license_file = payload.get("license_file")
        if not license_file and payload.get("license_file_id"):
            license_file = {"kind": "photo", "file_id": payload["license_file_id"]}
        dob = payload.get("dob")
        if not license_file or not dob:
            runtime.clear_session(uid)
            await runtime.send_ui_message(
                uid,
                "<h2>SESSION INCOMPLETE</h2><p>Start again from the main screen.</p>",
                reply_markup=runtime.main_menu(uid),
            )
            return

        # Ensure first-time applicants have a row before the compare-and-set.
        runtime.ensure_user(uid)

        # Reserve and complete this applicant's submission under a per-user lock.
        # Recovery and cancellation use the same lock, so they cannot mistake a
        # live Telegram upload for a crashed worker or cancel half a submission.
        reserved = runtime.transition_user(uid, "new", "submitting")
        if not reserved:
            reserved = runtime.transition_user(uid, "expired", "submitting")
        if not reserved:
            await runtime.send_ui_message(
                uid,
                "<h2>REQUEST ALREADY RECORDED</h2><p>Your submission is already being processed.</p>",
                reply_markup=runtime.main_menu(uid),
            )
            return

        user = update.effective_user
        username = "@" + user.username if user.username else "(no username)"
        review_ids = []
        submission_committed = False
        try:
            runtime.record_profile(user)
            review_html = (
                "<b>NEW APPLICATION</b>\n"
                + "CASE ID · <code>" + str(uid) + "</code>\n"
                + escape(user.full_name) + "\n"
                + escape(username) + "\n"
                + "DOB · <code>" + escape(dob) + "</code>\n"
                + "<i>Manual review only · authenticity and liveness are not verified.</i>"
            )
            caption, caption_entities = rich_content(review_html)
            case = runtime.set_review_evidence(uid, dob, (license_file, file_ref))
            keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton("Approve", callback_data=f"admin:approve:{uid}:{case}"),
                 InlineKeyboardButton("Reject", callback_data=f"admin:reject:{uid}:{case}")],
            ])

            review_ids.extend(await runtime.send_review_album(
                ADMIN_ID, (license_file, file_ref), caption, caption_entities, keyboard
            ))
            # Persist Telegram IDs while still submitting so crash recovery can
            # enqueue deletion of a completed album before resetting the state.
            db.execute(
                "UPDATE users SET review_message_ids=?,updated_at=? WHERE user_id=? AND status='submitting'",
                (json.dumps(review_ids), runtime.now(), uid),
            )
            db.commit()
            if not runtime.transition_user(uid, "submitting", "pending", review_ids):
                # A concurrent withdrawal or state change won. Remove the review
                # material rather than resurrecting the application.
                for mid in review_ids:
                    await runtime.delete_message_tracked(context, ADMIN_ID, mid, f"review:{uid}")
                runtime.clear_review_evidence(uid)
                runtime.clear_session(uid)
                return
            submission_committed = True
            runtime.clear_session(uid)
            try:
                runtime.audit(uid, uid, "application_submitted")
            except Exception:
                # The pending state and review evidence are already committed.
                runtime.log.exception("Application %s is pending but its audit event failed", uid)
        except Exception:
            # Once pending is committed, never roll back or delete its review
            # album because a later notification/audit operation failed.
            if submission_committed or runtime.get_status(uid) in ("pending", "approved", "rejected", "revoked", "banned", "unbanning"):
                try:
                    runtime.clear_session(uid)
                except Exception:
                    runtime.log.exception("Could not clear residual session after committed submission for %s", uid)
                runtime.log.exception("Application %s was already committed; post-submit processing failed", uid)
                return
            runtime.log.exception("Could not submit review for applicant %s", uid)
            for mid in review_ids:
                await runtime.delete_message_tracked(context, ADMIN_ID, mid, f"failed_submission:{uid}")
            runtime.transition_user(uid, "submitting", "new")
            runtime.clear_review_evidence(uid)
            runtime.clear_session(uid)
            try:
                await runtime.send_ui_message(
                    uid,
                    "<h2>SUBMISSION NOT SENT</h2><p>Your application was not recorded. Please try again later.</p>",
                    reply_markup=runtime.main_menu(uid),
                )
            except Exception:
                runtime.log.exception("Could not notify applicant %s that submission failed", uid)
            return

    # Applicant confirmation is deliberately outside the submission critical
    # section. Failure to edit the old prompt must not roll back a pending case.
    try:
        await runtime.edit_prompt(
            context,
            uid,
            payload,
            "<h2>REQUEST RECEIVED</h2>"
            "<p>Your materials are with the administrator for review.</p>"
            "<footer>You will receive a message when a decision is made.</footer>",
            runtime.main_menu(uid),
        )
    except Exception:
        runtime.log.exception("Application %s is pending but its confirmation prompt could not be updated", uid)
        try:
            await runtime.upsert_ui_message(
                uid,
                uid,
                "home",
                "<h2>REQUEST RECEIVED</h2><p>Your materials are with the administrator for review.</p>",
                runtime.main_menu(uid),
            )
        except Exception:
            runtime.log.exception("Could not send fallback submission confirmation to applicant %s", uid)


async def handle_photo(runtime, update: Update, context: ContextTypes.DEFAULT_TYPE):
    await runtime.process_upload(update, context, {"kind": "photo", "file_id": update.message.photo[-1].file_id})


async def handle_document(runtime, update: Update, context: ContextTypes.DEFAULT_TYPE):
    doc = update.message.document
    if update.effective_chat.type != "private":
        await runtime.send_ui_message(update.effective_chat.id, "<h3>PRIVATE CHAT REQUIRED</h3><p>Continue verification in a private chat with this bot.</p>")
        return
    if doc.mime_type not in {"image/jpeg", "image/png", "image/webp"} or (doc.file_size and doc.file_size > 10 * 1024 * 1024):
        uid = update.effective_user.id
        await runtime.delete_message_tracked(context, uid, update.message.message_id, "rejected_identity_document")
        stage, payload = runtime.get_session(uid)
        await runtime.edit_prompt(
            context, uid, payload,
            "<h3>FILE NOT ACCEPTED</h3><p>Send a JPEG, PNG, or WEBP image up to 10 MB.</p>",
            runtime.cancel_button() if stage in ("license", "selfie") else runtime.main_menu(uid))
        if stage:
            runtime.save_session(uid, stage, payload)
        return
    await runtime.process_upload(update, context, {"kind": "document", "file_id": doc.file_id})
