"""Applicant handlers. The entry point supplies the shared bot runtime."""
from datetime import date

from telegram import Update
from telegram.ext import ContextTypes

from age_check import parse_dob_and_age
from config import local_community_date


async def dispatch_callback(runtime, update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    data = q.data or ""
    parts = data.split(":")
    if parts[0] == "admin":
        await runtime.admin_callback(q, context, parts[1], parts)
        return
    if parts[0] != "user":
        await q.answer()
        return
    uid = q.from_user.id
    await q.answer()
    action = parts[1]
    if runtime.get_status(uid) in ("banned", "unbanning"):
        runtime.clear_session(uid)
        message = "This account is permanently blocked from verification and admission." if runtime.get_status(uid) == "banned" else "The Telegram unban is still processing. Try again shortly."
        await runtime.edit_query(q, "<h2>VERIFICATION UNAVAILABLE</h2><p>" + message + "</p>", reply_markup=runtime.main_menu(uid))
        return
    if action == "start":
        await runtime.begin_verification(q, uid)
    elif action in ("correctdob", "replaceid"):
        stage, payload = runtime.get_session(uid)
        if (runtime.get_status(uid) not in ("new", "expired") or stage not in ("license", "selfie")
                or payload.get("prompt_message_id") != q.message.message_id):
            await runtime.edit_query(q, "<p>Open your current application.</p>", runtime.main_menu(uid))
            return
        if action == "correctdob":
            runtime.save_session(uid, "dob_year", {"prompt_message_id": q.message.message_id, "year_page": 2})
            await runtime.edit_query(q, runtime.dob_year_text(), runtime.dob_year_markup(2))
        elif stage == "selfie":
            payload.pop("license_file", None)
            payload.pop("license_file_id", None)
            runtime.save_session(uid, "license", payload)
            await runtime.edit_query(q, "<h3>REPLACE ID</h3><p>Upload a clear image of the front of your license.</p>", runtime.upload_controls("license"))
    elif action == "refreshinvite":
        async with runtime.account_action_lock():
            if runtime.get_status(uid) != "approved":
                await runtime.edit_query(q, "<p>Check your application status.</p>", runtime.main_menu(uid))
                return
            row = runtime.db.execute("SELECT delivery_status,expires_at FROM invite_links WHERE user_id=?", (uid,)).fetchone()
            if row and row["delivery_status"] in ("manual", "sending"):
                await runtime.edit_query(q, "<p>Contact the administrator about invitation delivery.</p>", runtime.main_menu(uid))
                return
            if row and row["delivery_status"] == "sent" and row["expires_at"] > runtime.now():
                link = await runtime.invitation_for(context, uid)
                markup = runtime.InlineKeyboardMarkup([[runtime.InlineKeyboardButton("REQUEST CHANNEL ACCESS", url=link)]])
                await runtime.edit_query(q, "<h2>APPROVED</h2><p>Your current invitation is still active.</p>", markup)
                return
            outcome = await runtime._send_invitation_locked(context, uid, force=True)
            if outcome != "sent":
                await runtime.edit_query(q, "<p>Invitation unavailable. Contact the administrator.</p>", runtime.main_menu(uid))
    elif action == "resume":
        if runtime.get_status(uid) not in ("new", "expired"):
            await runtime.edit_query(q, "<h2>REQUEST ALREADY RECORDED</h2><p>This account cannot resume a new application.</p>", reply_markup=runtime.main_menu(uid))
            return
        stage, saved = runtime.get_session(uid)
        if stage in ("license", "selfie") and saved.get("prompt_message_id") != q.message.message_id:
            saved["prompt_message_id"] = q.message.message_id
            runtime.save_session(uid, stage, saved)
        if stage == "consent":
            await runtime.edit_query(q, runtime.consent_text(), reply_markup=runtime.consent_markup())
        elif stage in ("dob", "dob_year"):
            runtime.save_session(uid, "dob_year", {"prompt_message_id": q.message.message_id, "year_page": 2})
            await runtime.edit_query(q, runtime.dob_year_text(), reply_markup=runtime.dob_year_markup(2))
        elif stage == "dob_month":
            stage, payload = runtime.get_session(uid)
            year = int(payload["dob_year"])
            page = int(payload.get("year_page", 2))
            await runtime.edit_query(q, runtime.dob_month_text(year), reply_markup=runtime.dob_month_markup(year, page))
        elif stage == "dob_day":
            stage, payload = runtime.get_session(uid)
            year, month = int(payload["dob_year"]), int(payload["dob_month"])
            page = int(payload.get("year_page", 2))
            await runtime.edit_query(q, runtime.dob_day_text(year, month), reply_markup=runtime.dob_day_markup(year, month, page))
        elif stage == "license":
            await runtime.edit_query(q, "<h2>02 / 03</h2><h3>IDENTIFICATION</h3><p>Tap the attachment icon (📎), select Gallery or Photos, and upload a clear photo of the front of your ID.</p>", reply_markup=runtime.upload_controls("license"))
        elif stage == "selfie":
            await runtime.edit_query(q, "<h2>03 / 03</h2><h3>FACE PHOTO</h3><p>Tap the attachment icon (📎), select Gallery or Photos, and upload a clear selfie showing your face.</p>", reply_markup=runtime.upload_controls("selfie"))
        else:
            await runtime.edit_query(q, "<h2>NO ACTIVE SESSION</h2><p>Start a new verification from the main screen.</p>", reply_markup=runtime.main_menu(uid))
    elif action == "consent":
        stage, payload = runtime.get_session(uid)
        if stage != "consent":
            await runtime.edit_query(q, "<h2>SESSION EXPIRED</h2><p>Start again from the main screen.</p>", reply_markup=runtime.main_menu(uid))
            return
        payload["prompt_message_id"] = q.message.message_id
        payload["year_page"] = 2
        runtime.save_session(uid, "dob_year", payload)
        await runtime.edit_query(q, runtime.dob_year_text(), reply_markup=runtime.dob_year_markup(2))
    elif action == "dobyears":
        page = int(parts[2])
        stage, payload = runtime.get_session(uid)
        if page < 0 or page > 12:
            await runtime.edit_query(q, "<h2>INVALID SELECTION</h2><p>Choose a year from the calendar.</p>", reply_markup=runtime.dob_year_markup())
            return
        if stage not in ("dob_year", "dob", "dob_month", "dob_day"):
            await runtime.edit_query(q, "<h2>SESSION EXPIRED</h2><p>Start again from the main screen.</p>", reply_markup=runtime.main_menu(uid))
            return
        payload["year_page"] = page
        runtime.save_session(uid, "dob_year", payload)
        await runtime.edit_query(q, runtime.dob_year_text(), reply_markup=runtime.dob_year_markup(page))
    elif action == "dobyear":
        year, page = int(parts[2]), int(parts[3])
        stage, payload = runtime.get_session(uid)
        current_year = local_community_date().year
        if stage not in ("dob_year", "dob", "dob_month", "dob_day") or year < current_year - 120 or year > current_year:
            await runtime.edit_query(q, "<h2>INVALID SELECTION</h2><p>Choose a birth year from the calendar.</p>", reply_markup=runtime.main_menu(uid))
            return
        payload["dob_year"] = year
        payload["year_page"] = page
        payload.pop("dob_month", None)
        runtime.save_session(uid, "dob_month", payload)
        await runtime.edit_query(q, runtime.dob_month_text(year), reply_markup=runtime.dob_month_markup(year, page))
    elif action == "dobmonth":
        stage, payload = runtime.get_session(uid)
        if stage != "dob_month":
            await runtime.edit_query(q, "<h2>SESSION EXPIRED</h2><p>Choose your birth year again.</p>", reply_markup=runtime.dob_year_markup())
            return
        month = int(parts[2])
        if month < 1 or month > 12:
            await runtime.edit_query(q, "<h2>INVALID SELECTION</h2><p>Choose a valid month.</p>", reply_markup=runtime.main_menu(uid))
            return
        payload["dob_month"] = month
        runtime.save_session(uid, "dob_day", payload)
        await runtime.edit_query(q, runtime.dob_day_text(int(payload["dob_year"]), month),
                         reply_markup=runtime.dob_day_markup(int(payload["dob_year"]), month, int(payload.get("year_page", 2))))
    elif action == "dobbackmonth":
        stage, payload = runtime.get_session(uid)
        if stage not in ("dob_day", "dob_month"):
            await runtime.edit_query(q, runtime.dob_year_text(), reply_markup=runtime.dob_year_markup())
            return
        year, page = int(payload["dob_year"]), int(payload.get("year_page", 2))
        runtime.save_session(uid, "dob_month", payload)
        await runtime.edit_query(q, runtime.dob_month_text(year), reply_markup=runtime.dob_month_markup(year, page))
    elif action == "dobday":
        stage, payload = runtime.get_session(uid)
        if stage != "dob_day":
            await runtime.edit_query(q, "<h2>SESSION EXPIRED</h2><p>Choose your birth year again.</p>", reply_markup=runtime.dob_year_markup())
            return
        year, month, day = int(payload["dob_year"]), int(payload["dob_month"]), int(parts[2])
        try:
            dob = date(year, month, day)
            dob_text = dob.strftime("%m/%d/%Y")
            _, age = parse_dob_and_age(dob_text, local_community_date())
        except (ValueError, TypeError):
            await runtime.edit_query(q, "<h2>INVALID DATE</h2><p>Choose a valid date.</p>", reply_markup=runtime.dob_day_markup(year, month))
            return
        if age < 21:
            # A mistaken calendar selection must not permanently reject an account.
            # The submitted ID is still manually checked before approval.
            runtime.clear_session(uid)
            await runtime.edit_query(
                q,
                "<h2>DATE NOT ELIGIBLE</h2><p>The selected date is under 21. If you selected the wrong date, start again and correct it.</p>",
                reply_markup=runtime.main_menu(uid),
            )
            return
        payload["dob"] = dob_text
        await runtime.edit_query(q,
            "<h2>02 / 03</h2><h3>IDENTIFICATION</h3><p>"
            "Tap the attachment icon (📎), select Gallery or Photos, and upload a clear photo of the front of your ID. "
            "The date of birth and ID photo must be readable.</p>",
            reply_markup=runtime.upload_controls("license"))
        runtime.save_session(uid, "license", payload)
    elif action == "cancel":
        async with runtime.submission_lock(uid):
            status = runtime.get_status(uid)
            stage, _ = runtime.get_session(uid)
            if status not in ("new", "expired"):
                await runtime.edit_query(
                    q,
                    "<h2>REQUEST ALREADY RECORDED</h2><p>This application has already entered processing or received a decision. Use Application status for its current state.</p>",
                    reply_markup=runtime.main_menu(uid),
                )
            elif not stage:
                await runtime.edit_query(
                    q,
                    "<h2>NO ACTIVE VERIFICATION</h2><p>There is no application in progress to cancel.</p>",
                    reply_markup=runtime.main_menu(uid),
                )
            else:
                runtime.clear_session(uid)
                await runtime.edit_query(
                    q,
                    "<h2>VERIFICATION CANCELLED</h2><p>No application was submitted.</p>",
                    reply_markup=runtime.main_menu(uid),
                )
    elif action == "status":
        status = runtime.get_status(uid)
        messages = {
            "new": "<i>No application has been submitted.</i>",
            "pending": "<h3>IN REVIEW</h3><p>Your request is awaiting an administrator decision.</p>",
            "submitting": "<h3>SUBMISSION PROCESSING</h3><p>Your materials are being delivered for review.</p>",
            "approved": "<h3>APPROVED</h3><p>Use the REQUEST CHANNEL ACCESS button in your approval message to request channel access.</p>",
            "rejected": "<h3>NOT APPROVED</h3><p>Contact the administrator if you believe this is an error.</p>",
            "revoked": "<h2>ACCESS REVOKED</h2><p>You may reapply after removal cleanup completes.</p>",
            "expired": "<h3>EXPIRED</h3><p>You can submit a new request.</p>",
        }
        await runtime.edit_query(q, "<h2>REQUEST STATUS</h2><hr/>" + messages.get(status, "Status unavailable."), reply_markup=runtime.main_menu(uid))
    elif action == "delete":
        result = await runtime.withdraw_application(context, uid)
        if result == "locked":
            await runtime.edit_query(q,
                "<h2>RECORD RETAINED</h2><p>This application has already received a decision. Contact the administrator if you need a correction.</p>",
                reply_markup=runtime.main_menu(uid))
            return
        await runtime.edit_query(q,
            "<h2>REQUEST WITHDRAWN</h2><p>Your pending application has been withdrawn. Its review images were deleted or queued for automatic deletion.</p>",
            reply_markup=runtime.main_menu(uid))
    else:
        await runtime.edit_query(q, "<h2>BUTTON UNAVAILABLE</h2><p>Return to the dashboard and try again.</p>",
                         reply_markup=runtime.main_menu(uid))
