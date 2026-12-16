# The Bus Stop · 18+ Verification Bot

A private Telegram admission bot. Applicants and administrators use inline buttons for navigation and decisions. Applicants enter their date of birth as text and submit two images.

## Applicant flow

1. Open the bot and tap **Start verification** (or use the **START VERIFICATION** button in the private verification channel).
2. Read the age and privacy notice and tap **I agree — continue**.
3. Enter date of birth in `YYYY-MM-DD` format.
4. Upload the front of the driver's license.
5. Upload a selfie.
6. The administrator receives the submission privately and reviews it manually.
7. The applicant can check status or withdraw a pending application using the buttons.
8. On approval, the bot sends a 24-hour, join-request invitation. The community checks the requesting Telegram account against the approved-user database.

Applicants can send images as **files/documents** rather than Telegram photos. Accepted document formats are JPEG, PNG, and WEBP, up to 10 MB. Document uploads are forwarded as documents so Telegram does not recompress them.

## Privacy, retention, and deletion

- The bot does not authenticate license security features, verify the issuing authority, or perform facial liveness checks. Review is manual.
- Telegram bot chats are not end-to-end encrypted. The administrator receives the entered DOB, license image, and selfie.
- DOB and Telegram file identifiers are held in the in-progress database session only. Abandoned sessions expire after **24 hours**; submitted/cancelled/withdrawn sessions are cleared immediately.
- Pending applications expire after **30 days**. The bot attempts to delete the administrator's review messages when an application expires.
- Review messages are deleted after an approve/reject decision by default. Applicant-submitted DOB and image messages are deleted where Telegram permits.
- Failed Telegram message deletions are written to a durable retry queue. The bot retries every 15 minutes and on startup. The administrator can also tap **Retry document cleanup** in the dashboard.
- Audit events retain administrative actions for up to **365 days**. Expired invitation records are purged. Approved/revoked account status records remain so admission enforcement continues to work.
- Database row deletion cannot erase provider backups, Telegram copies, screenshots, downloads, or administrator-saved copies. EthioDeploy Postgres has scheduled backups; backup retention is controlled by the provider.
- Do not collect identity documents without an appropriate legal basis, clear notice, restricted administrator access, and a documented retention policy.

## Administrator controls

Open the bot's private chat and use Telegram's initial `/start` command once to open the dashboard. Subsequent navigation uses buttons.

- **Pending applications**: view outstanding applications and their submission time.
- **Approve / Reject**: decide from the dashboard or the buttons attached to the review media.
- **Approved users**: view recently approved accounts and **Resend invite** when delivery needs recovery.
- **Authorize trusted user**: enter a Telegram numeric ID to authorize an exception without requiring that person to contact the bot. The bot generates a controlled join-request link and shows it to the administrator to share manually. This is an authorization exception, not age verification.
- **Revoke access**: change the account status to revoked, revoke its outstanding invitation where possible, and attempt to remove the user from the community. Future join requests are declined.
- **Retry document cleanup**: retry outstanding Telegram deletions and show the remaining queue count.
- **Recent activity**: review recent approval, rejection, invitation, trusted-user, revocation, and expiry events.
- **Statistics**: view account counts by status.

Only the configured `ADMIN_ID` can use administrative callbacks. The bot cannot privately message a person who has never started it; trusted-user invitations therefore have to be shared by the administrator.

## Admission security

The community must remain private. The bot creates join-request invitations, never unrestricted direct-entry links. Every join request is checked against the requesting Telegram account's database status. Only accounts whose status is exactly `approved` are admitted. Unknown, new, pending, rejected, expired, and revoked accounts are declined. Forwarding an invitation does not transfer approval to another Telegram account.

## Telegram permissions

**Private community:** the bot needs administrator permissions to manage invite links, approve join requests, and ban users (for removal on revocation).

**Private verification channel:** the bot needs permission to post messages and pin messages. It does not need permission to create invite links there. The bot detects this channel when the configured administrator adds it as an administrator.

Keep both channels private. Polling requests all Telegram update types, including join requests.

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

EthioDeploy stops the old worker before starting the new worker, which avoids overlapping long-polling processes. The Postgres addon survives app redeployments and has provider-managed backups.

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

The migration preserves account statuses, active sessions, settings, outstanding deletion tasks, invite records, and audit records. It intentionally clears legacy DOB values stored in the permanent users table. After migration, turn external database access off again. If no SQLite export exists, the old records cannot be migrated by this script.

## Tests

```sh
ALLOW_SQLITE=true python -m unittest discover -v
python -m py_compile bot.py age_check.py admission.py
``

CI runs the suite against both SQLite and PostgreSQL.
