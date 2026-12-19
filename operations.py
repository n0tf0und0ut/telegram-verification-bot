"""Owner-only operational overview. No evidence or credentials in diagnostics."""

import os
from datetime import datetime, timedelta, timezone
from html import escape

from telegram import InlineKeyboardButton as Button
from telegram import InlineKeyboardMarkup
from telegram.error import TelegramError

from recovery import MAX_ATTEMPTS


async def status(db, bot, channel, health):
    def count(sql, args=()):
        return db.execute("SELECT count(*) AS n FROM " + sql, args).fetchone()["n"]

    rows = []
    lines = []
    if health:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        lines = [
            "<h2>SYSTEM STATUS</h2>",
            "Database · " + db.backend,
            "Version · " + escape(os.getenv("DEPLOY_COMMIT", "unreported")[:12]),
            f"Overdue sessions · {count('sessions WHERE updated_at<=?', (cutoff,))}",
            f"Overdue reviews · {count('review_evidence WHERE created_at<=?', (cutoff,))}",
        ]
        try:
            member = await bot.get_chat_member(channel, bot.id)
            for key, label in [
                ("can_invite_users", "Invitations"),
                ("can_restrict_members", "Removals"),
            ]:
                lines.append(
                    label
                    + (
                        " · enabled"
                        if getattr(member, key, False)
                        else " · check permission"
                    )
                )
        except TelegramError:
            lines.append("Channel permissions unavailable")
    else:
        blocked = count("join_tasks WHERE attempts>=?", (MAX_ATTEMPTS,))
        lines = [
            "<h2>DELIVERY ISSUES</h2>",
            f"Join requests queued · {count('join_tasks')}",
            f"Join retries stopped · {blocked}",
            f"Membership cleanup · {count('community_removal_tasks')}",
            f"Message cleanup · {count('deletion_tasks')}",
            "Outstanding status notices · "
            + str(
                count(
                    "settings WHERE key LIKE ? AND value <> ?",
                    ("user_status_notice:%", "sent"),
                )
            ),
            "Invites needing review · "
            + str(count("invite_links WHERE notification_status <> 'sent'")),
            "Use Approved accounts to resend an invitation.",
        ]
        if blocked:
            rows.append(
                [Button("Retry stopped joins", callback_data="admin:retryjoins")]
            )
        rows.append([Button("Retry privacy cleanup", callback_data="admin:cleanup")])
    rows.append([Button("Back", callback_data="admin:home")])
    return "<p>" + "\n".join(lines) + "</p>", InlineKeyboardMarkup(rows)
