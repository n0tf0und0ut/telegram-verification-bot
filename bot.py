import os, sqlite3, logging, re
from datetime import date, datetime
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, MessageHandler, CallbackQueryHandler, ContextTypes, filters

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
CHANNEL_ID = os.environ["CHANNEL_ID"]  # private channel numeric ID, e.g. -1001234567890
DB_PATH = os.environ.get("DB_PATH", "verification.sqlite3")
logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)

db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.execute("""CREATE TABLE IF NOT EXISTS users (
 user_id INTEGER PRIMARY KEY, status TEXT NOT NULL DEFAULT 'new',
 dob TEXT, updated_at TEXT NOT NULL
)""")
db.commit()

def set_user(uid, status, dob=None):
    db.execute("""INSERT INTO users(user_id,status,dob,updated_at) VALUES(?,?,?,?)
    ON CONFLICT(user_id) DO UPDATE SET status=excluded.status,
    dob=COALESCE(excluded.dob, users.dob), updated_at=excluded.updated_at""",
    (uid, status, dob, datetime.utcnow().isoformat()))
    db.commit()

def get_status(uid):
    row=db.execute("SELECT status FROM users WHERE user_id=?", (uid,)).fetchone()
    return row[0] if row else "new"

def is_admin(uid): return uid == ADMIN_ID

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid=update.effective_user.id
    status=get_status(uid)
    if status == "approved":
        await update.message.reply_text("You are already verified. Use /access to request a new channel invitation.")
        return
    if status == "pending":
        await update.message.reply_text("Your application is awaiting administrator review.")
        return
    if status == "rejected":
        await update.message.reply_text("Your application was not approved. Contact an administrator if you believe this is an error.")
        return
    context.user_data.clear()
    context.user_data["stage"]="dob"
    await update.message.reply_text(
        "18+ verification\\n\\nYou must be at least 18 to apply. You will be asked for your date of birth, "
        "the FRONT of your driver's license, and a selfie. Your images will be sent to the channel administrator "
        "for manual review in Telegram. Do not continue unless you consent. Send /cancel to stop.\\n\\n"
        "Enter your date of birth as YYYY-MM-DD (example: 2000-04-23)."
    )

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("Application cancelled. Use /start when you're ready.")

async def access(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid=update.effective_user.id
    if get_status(uid)!="approved":
        await update.message.reply_text("You must be approved before requesting access.")
        return
    try:
        link=await context.bot.create_chat_invite_link(
            chat_id=CHANNEL_ID, member_limit=1, expire_date=int(datetime.utcnow().timestamp())+86400
        )
        await update.message.reply_text("Your one-use channel invitation (expires in 24 hours):\\n"+link.invite_link)
    except Exception:
        log.exception("Could not create invite link")
        await update.message.reply_text("I couldn't create an invitation. Please contact the administrator.")

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_admin(update.effective_user.id):
        return
    stage=context.user_data.get("stage")
    if stage=="dob":
        raw=update.message.text.strip()
        try:
            dob=date.fromisoformat(raw)
            today=date.today()
            age=today.year-dob.year-((today.month,today.day)<(dob.month,dob.day))
            if dob>today or age<0: raise ValueError()
        except Exception:
            await update.message.reply_text("Please enter a valid date in YYYY-MM-DD format.")
            return
        if age < 18:
            context.user_data.clear()
            set_user(update.effective_user.id,"rejected",raw)
            await update.message.reply_text("You do not meet the 18+ requirement.")
            return
        context.user_data["dob"]=raw
        context.user_data["stage"]="license"
        await update.message.reply_text("Thank you. Now send a clear photo of the FRONT of your driver's license.")
    else:
        await update.message.reply_text("Use /start to begin or /cancel to stop.")

async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid=update.effective_user.id
    stage=context.user_data.get("stage")
    if stage not in ("license","selfie"):
        await update.message.reply_text("Please use /start to begin verification.")
        return
    if stage=="license":
        context.user_data["license_file_id"]=update.message.photo[-1].file_id
        context.user_data["stage"]="selfie"
        await update.message.reply_text("License photo received. Now send a selfie where your face is clearly visible.")
        return
    # Send the two images and DOB to the administrator for review; no image files are downloaded by this bot.
    dob=context.user_data.get("dob","not supplied")
    name=update.effective_user.full_name
    uname="@"+update.effective_user.username if update.effective_user.username else "(no username)"
    uid=update.effective_user.id
    keyboard=InlineKeyboardMarkup([[
        InlineKeyboardButton("Approve", callback_data=f"approve:{uid}"),
        InlineKeyboardButton("Reject", callback_data=f"reject:{uid}")
    ]])
    try:
        await context.bot.send_message(ADMIN_ID, f"New 18+ verification\\nName: {name}\\nUsername: {uname}\\nTelegram ID: {uid}\\nDOB entered: {dob}")
        await context.bot.send_photo(ADMIN_ID, context.user_data["license_file_id"], caption=f"Driver's license FRONT — {uid}")
        await context.bot.send_photo(ADMIN_ID, update.message.photo[-1].file_id, caption=f"Selfie — {uid}", reply_markup=keyboard)
        set_user(uid,"pending",dob)
        context.user_data.clear()
        await update.message.reply_text("Your application has been submitted. You'll receive a message after the administrator reviews it.")
    except Exception:
        log.exception("Admin notification failed")
        await update.message.reply_text("Submission failed. Please try again later or contact the administrator.")

async def admin_actions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query
    if not is_admin(q.from_user.id):
        await q.answer("Not authorized.", show_alert=True); return
    action, uid_s=q.data.split(":")
    uid=int(uid_s)
    if action=="approve":
        set_user(uid,"approved")
        await q.answer("Approved")
        await q.edit_message_reply_markup(reply_markup=None)
        try: await context.bot.send_message(uid,"Your verification was approved. Send /access to receive your private channel invitation.")
        except Exception: pass
    elif action=="reject":
        set_user(uid,"rejected")
        await q.answer("Rejected")
        await q.edit_message_reply_markup(reply_markup=None)
        try: await context.bot.send_message(uid,"Your verification was not approved. Contact an administrator if you believe this is an error.")
        except Exception: pass

async def pending(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    rows=db.execute("SELECT user_id,updated_at FROM users WHERE status='pending' ORDER BY updated_at").fetchall()
    msg="Pending applications:\\n"+("\\n".join(f"{r[0]} — {r[1]}" for r in rows) if rows else "None")
    await update.message.reply_text(msg)

async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    rows=db.execute("SELECT status,COUNT(*) FROM users GROUP BY status").fetchall()
    await update.message.reply_text("Verification counts:\\n"+("\\n".join(f"{s}: {n}" for s,n in rows) if rows else "No applications yet."))

def main():
    app=Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start",start))
    app.add_handler(CommandHandler("cancel",cancel))
    app.add_handler(CommandHandler("access",access))
    app.add_handler(CommandHandler("pending",pending))
    app.add_handler(CommandHandler("stats",stats))
    app.add_handler(CallbackQueryHandler(admin_actions, pattern=r"^(approve|reject):"))
    app.add_handler(MessageHandler(filters.PHOTO,handle_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND,handle_text))
    app.run_polling()

if __name__=="__main__": main()
