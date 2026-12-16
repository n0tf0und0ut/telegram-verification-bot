# The Bus Stop · Private Age Verification

A button-led Telegram admission bot for a private 18+ community. Applicants enter through a direct bot link; there is no verification channel, lobby post, or separate onboarding chat.

## Applicant experience

Share this link wherever applicants should begin:

`https://t.me/<BOT_USERNAME>?start=verify`

The deep link opens the bot directly at the consent screen.

1. Review the age requirement and what must be submitted.
2. Tap **Continue**.
3. Enter date of birth in `YYYY-MM-DD` format.
4. Upload the front of the driver's license.
5. Upload a selfie.
6. Receive a private status update after manual review.
7. If approved, receive a 24-hour join-request invitation.

The applicant flow uses one persistent, edited message. It is rendered with Telegram Bot API Rich Messages: structured headings, paragraphs, lists, dividers, footers, theme-aware button styling, and clear progress markers. The main action is styled as primary, approval as success, and destructive actions as danger. Applicants can resume an in-progress session from the main menu.

Images may be sent as photos or as image documents. Accepted document formats are JPEG, PNG, and WEBP, up to 10 MB. Documents are forwarded as documents so Telegram does not recompress them.

## Privacy and retention

- Review is manual. The bot does not authenticate license security features, verify the issuing authority, or perform facial liveness checks.
- Telegram bot chats are not end-to-end encrypted. The administrator receives the entered DOB, license image, and selfie.
- DOB and Telegram file identifiers are held in the in-progress database session only. Abandoned sessions expire after **24 hours**; submitted, cancelled, and withdrawn sessions are cleared immediately.
- Pending applications expire after **30 days**. The bot attempts to delete administrator review messages when an application expires.
- Review messages are deleted after an approve/reject decision by default. Applicant-submitted DOB and image messages are deleted where Telegram permits.
- Failed Telegram deletions are written to a durable retry queue. The bot retries every 15 minutes and on startup. The administrator can also trigger cleanup from the dashboard.
- Audit events are retained for up to **365 days**. Expired invitation records are purged. Approved/revoked account status records remain so admission enforcement continues to work.
- Database row deletion cannot erase provider backups, Telegram copies, screenshots, downloads, or administrator-saved copies. EthioDeploy Postgres has scheduled backups; backup retention is controlled by the provider.
- Do not collect identity documents without an appropriate legal basis, clear notice, restricted administrator access, and a documented retention policy.

## Administrator controls

Open the bot's private chat and send `/start` once to open the control panel. All subsequent navigation and decisions use inline buttons.

- **Review queue**: view pending applications and submission times.
- **Approve / Reject**: decide from the dashboard or the controls attached to the submitted review media.
- **Approved accounts**: view recently approved accounts and resend invitations.
- **Authorize account**: authorize a trusted exception by Telegram numeric ID without requiring that person to start or message the bot. The bot generates a controlled join-request link for the administrator to share. This is an authorization exception, not age verification.
- **Revoke access**: revoke an outstanding invitation where possible, attempt to remove the user from the community, and decline future join requests.
- **Retry privacy cleanup**: retry outstanding Telegram deletions and show the remaining queue count.
- **Activity log / Statistics**: review recent administrative actions and account counts.

Only the configured `ADMIN_ID` can use administrative callbacks. The bot cannot privately message a person who has never started it; trusted-user invitations therefore have to be shared by the administrator.

## Admission security

The community must remain private. The bot creates join-request invitations, never unrestricted direct-entry links. Every join request is checked against the requesting Telegram account's database status. Only accounts whose status is exactly `approved` are admitted. Unknown, new, pending, rejected, expired, and revoked accounts are declined. Forwarding an invitation does not transfer approval to another Telegram account.

## Telegram permissions

**Private community:** the bot needs administrator permissions to manage invite links, approve join requests, and ban users (for removal on revocation).

There is no verification channel. Applicants start in the bot directly.

## Production deployment: EthioDeploy

EthioDeploy containers do **not** have persistent disks. Do not use SQLite for production state: the database file can disappear on redeploy. Use EthioDeploy's managed PostgreSQL addon instead. It injects `DATABASE_URL` into the project automatically.

Required service configuration:

1. Add a **Postgres** addon to the EthioDeploy project. Confirm that the runtime receives `DATABASE_URL`.
2. Set the project service type to **Background Worker**. This bot uses Telegram long polling and does not serve HTTP.
3. Set the start command to `python bot.py`.
4. Keep one production worker for this bot token.
5. Set the following environment variables:
   - `BOT_TOKEN`: BotFather token.
   - `ADMIN_ID`: numeric Telegram user ID of the administrator.
   - `CHANNEL_ID`: numeric ID of the private community.
   - `DATABASE_URL`: injected automatically by the Postgres addon; do not paste it into source control or chat.

EthioDeploy stops the old worker before starting the new one, which avoids overlapping long-polling processes. The Postgres addon survives app redeployments and has provider-managed backups.

### Local development

SQLite is supported only as an explicit local/test backend:

```sh
export ALLOW_SQLITE=true
export DB_PATH=verification.sqlite3
export BOT_TOKEN=...
export ADMIN_ID=...
export CHANNEL_ID=...
python bot.py
```

Production startup fails if `DATABASE_URL` is missing, preventing a silent fallback to an ephemeral SQLite file.

### Existing SQLite data

Switching from SQLite to Postgres does not magically copy the old database. If a SQLite export is available, enable external access for the Postgres addon temporarily, then run the migration from a machine that has both the SQLite file and the Postgres connection string:

```sh
SQLITE_SOURCE=/path/to/verification.sqlite3 \
DATABASE_URL='postgresql://...' \
python migrate_sqlite_to_postgres.py
```

The migration preserves account statuses, active sessions, outstanding deletion tasks, invite records, and audit records. It intentionally clears legacy DOB values stored in the permanent users table and discards obsolete verification-channel settings. After migration, turn external database access off again. If no SQLite export exists, the old records cannot be migrated by this script.

## Interface implementation

The project uses the Telegram Bot API Rich Message endpoints (`sendRichMessage` and `editMessageText` with `rich_message`) for the applicant and administrator interface. The pinned `python-telegram-bot` library still handles long polling, updates, media, and chat administration; HTTPX calls the newer Rich Message endpoints directly. Inline keyboard callback data remains compatible with the existing callback router.

## Tests

```sh
ALLOW_SQLITE=true python -m unittest discover -v
python -m py_compile bot.py age_check.py admission.py
```

CI runs the suite against both SQLite and PostgreSQL.
