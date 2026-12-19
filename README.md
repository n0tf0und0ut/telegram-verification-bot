# The Bus Stop · Private Age Verification

A button-led Telegram admission bot for a private 21+ community. Applicants enter through a direct bot link; there is no verification channel, lobby post, or separate onboarding chat.

## Applicant experience

Share this link wherever applicants should begin:

`https://t.me/<BOT_USERNAME>?start=verify`

The deep link opens the bot directly at the consent screen. The interface uses restrained community branding, concise copy, clear progress markers, and neutral buttons without colored action styles.

1. Review the age requirement and submission requirements.
2. Tap **Continue**.
3. Select the birth year, month, and day using inline buttons; no date typing is required.
4. Tap the attachment icon (📎), select Gallery or Photos, and upload a clear photo of the front of your ID.
5. Tap the attachment icon (📎), select Gallery or Photos, and upload a clear selfie showing your face.
6. Receive a private status update after manual review. The applicant dashboard is one canonical message: ordinary button navigation edits it in place, while a ban or reinstatement notification replaces it with the updated status. A person does not need an application record to receive a ban or reinstatement notice; they must have opened the bot at least once because Telegram does not allow bots to initiate private conversations. Telegram rejections that require user action (for example, a user who has never opened the bot or has blocked it) are recorded as undeliverable instead of being retried on every maintenance sweep. If the person later opens the bot, `/start` displays the current account state in the canonical dashboard.
7. If approved, the bot deletes the applicant's pending status message and sends one new private approval message with a **REQUEST CHANNEL ACCESS** button. The button opens a private 24-hour invitation that requires an administrator-approved join request.

The approval message itself contains the private invitation button; the bot does not send a second alert or leave a separate pending status message in the chat. The old pending message is deleted before the approval message is sent. If Telegram cannot delete it immediately, the deletion is queued for retry. Invitation delivery and notification delivery are tracked independently. If the approval message cannot be delivered, the invitation remains recorded and the administrator can use **Approved accounts → Resend invite** to retry. A notification left in the ambiguous `sending` state after a process crash is not automatically resent, because Telegram may already have accepted it; an explicit administrator retry is required to avoid accidental duplicate alerts.

The verification bot processes applicant conversations only in private chats. It ignores channel and group posts, including text, photo, and image-document updates; publishing announcements in The Bus Stop does not enter the verification workflow.

The applicant flow uses ordinary Telegram messages with native formatting entities, matching the Daily Bulletin bot's formatting approach: bold section headings, selective emphasis, deliberate paragraph spacing, and neutral inline buttons. No Rich Message API or colored button styles are used. Applicants can resume an in-progress request from the main menu.

Images may be sent as photos or as image documents. Accepted document formats are JPEG, PNG, and WEBP, up to 10 MB. Documents are forwarded as documents so Telegram does not recompress them.

## Privacy and retention

The bot explains the document requirements, the 24-hour expiry, withdrawal,
and Telegram's deletion limit before applicants consent. Production operators
must provide a private way for applicants to reach the administrator for
remaining-data removal requests; never ask applicants to resend their ID or
discuss it in a group. Use a plain direct bot link for onboarding so returning
applicants can resume rather than restart. See [21+ onboarding copy](VERIFICATION_CHANNEL_POST.md).

- The administrator manually reviews the submitted date of birth, license image, and selfie. The bot does not authenticate license security features, verify the issuing authority, or perform facial liveness checks.
- DOB and Telegram file identifiers are held in the in-progress session and, while an application is pending, in the restricted review-evidence record needed to reconstruct the administrator review album. Abandoned sessions expire after **24 hours**; submitted, cancelled, and withdrawn sessions are cleared immediately.
- Pending applications expire after **24 hours**, not 30 days, so the bot has time to attempt review-message deletion within Telegram's private-chat deletion window. [Telegram limits bot-side message deletion to 48 hours](https://core.telegram.org/bots/api#deletemessage); if the worker is offline beyond that limit, the bot cannot guarantee removal of the administrator's Telegram copy. When an applicant's own old ID/selfie upload cannot be deleted, the bot tells that applicant to delete the message manually. Database cleanup cannot erase Telegram copies, screenshots, downloads, or backups.
- Review messages and stored review evidence are deleted after every approve/reject decision; there is no indefinite retention override. Applicant-submitted DOB and image messages are deleted where Telegram permits. If Telegram's deletion window has passed, the applicant is told to remove their own old upload manually.
- Failed Telegram deletions are written to a durable retry queue. Due tasks are retried on startup and every 15 minutes with exponential backoff, up to 12 automatic attempts. Telegram's 48-hour limit is treated as a permanent bot-side failure; the administrator must manually delete the review message from the private bot chat and acknowledge that action in the cleanup screen before the affected revoked account can reapply.
- A worker crash in the narrow interval after Telegram accepts a review album but before the database records its message IDs cannot be made atomic with Telegram's API. The bot recovers the evidence into the review queue, alerts the administrator, and includes a Case ID in every review album so any orphaned duplicate can be located and manually deleted. This is an explicit operational recovery step, not a claim that Telegram media can always be automatically reconciled.
- Audit events are retained for up to **365 days**. Expired invitation records are purged. Approved/revoked account status records remain so admission enforcement continues to work.
- Database row deletion cannot erase provider backups, Telegram copies, screenshots, downloads, or administrator-saved copies. EthioDeploy Postgres has scheduled backups; backup retention is controlled by the provider.
- Do not collect identity documents without an appropriate legal basis, clear notice, restricted administrator access, and a documented retention policy.

## Administrator controls

Open the bot's private chat and send `/start` once to open the control panel. All subsequent navigation and decisions use inline buttons.

The administrator has one canonical dashboard message. Sending `/start`, entering text, or completing an action refreshes that same message rather than opening another dashboard. Buttons from superseded dashboards are rejected. On the first refresh after upgrade, legacy dashboard controls are retired; if Telegram's 48-hour deletion limit prevents removing an old dashboard, its buttons are disabled and its text is replaced with a neutral notice. Per-application review albums remain separate because each pending case needs its own Approve / Reject controls.

- **Review queue**: view pending applications and submission times. Each submission arrives as one Telegram media album: applicant name, username, and DOB appear in the album caption; the license and selfie are grouped together, with Approve / Reject controls on the first item. This replaces the previous three-message submission.
- **Approve / Reject**: decide from the dashboard or the controls attached to the submitted review media.
- **Approved accounts**: view recently approved accounts and resend invitations.
- **Member status**: select a person by name and view their persisted authorization state and available moderation actions.
- **Revoke access**: select a person by name, review a confirmation screen showing their name and current status, then explicitly confirm or cancel. Confirmations expire if the selected account's status changes before confirmation, preventing stale controls from acting on a different state. The **Reapply for verification** button appears only after community removal, invitation revocation, and deletion of the old review media finish; the bot then automatically sends the revoked user a private **You can reapply** message with an inline **Reapply for verification** button. Failed notifications are retried by the maintenance sweep; permanent bans are never notified.
- **Ban member / Unban member**: select a person by name to permanently ban an account or remove its Telegram ban. The ban directory contains only identities learned from an actual private bot interaction or a community join/member event. The ban callback and the underlying ban operation independently enforce that requirement, so a forged callback or direct function call cannot create a ban for an unknown Telegram ID. A person does not need to have applied, but they must have interacted. The owner account is excluded from selection and rejected by the moderation functions themselves. Permanent bans require a separate target-specific confirmation. The unban directory contains only currently banned accounts; if none exist, there is no selectable list. After Telegram confirms an unban, the account is reset to `new`, its old verification session is cleared, and the person can begin verification from the inline **Start verification** button. A user whose access was revoked (not permanently banned) can also submit a fresh application using **Reapply for verification**, but only after the prior community-removal task and outstanding invitation record have both been cleared. This cleanup gate prevents a delayed removal retry from affecting a newly approved account.
- The member directory includes people whose identity the bot has learned through private bot interactions, applications, or join requests. Telegram's Bot API does not provide a method to enumerate every member of a group; people who have never interacted with the bot cannot be discovered automatically. Numeric Telegram IDs remain internal database/callback keys and are not entered or shown in the administrator workflow.
- **Retry privacy cleanup**: retry outstanding Telegram message deletions and queued community removals/bans; show both remaining queue counts.
- **Activity log / Statistics**: review a compact, newest-first activity feed with readable event names and pagination, plus account counts.

Only the configured `ADMIN_ID` can use administrative callbacks. The owner account is excluded from moderation selectors and protected again inside the ban/revoke/unban operations. Authorization is granted through the application review decision; the separate manual-authorization bypass is not part of the administrator dashboard. The bot cannot privately message a person who has never started it.

## Workflow state machine

The workflow uses explicit persisted states:

| State | Meaning | Available applicant action |
|---|---|---|
| `new` | No submitted application | Start or continue |
| `expired` | An abandoned session or stale request expired | Start again |
| `submitting` | The final upload is being delivered to the review queue | Check status |
| `pending` | Review materials were delivered; awaiting a decision | Check status or withdraw |
| `approved` | Administrator approved this Telegram account | Request channel access using the private invitation button sent in the approval message |
| `rejected` | Administrator rejected the application or the age gate was not met | Check status |
| `revoked` | Administrator removed authorization | Reapply after removal and invitation cleanup completes |
| `banned` | Administrator permanently banned the Telegram account | Dashboard states that access is blocked; no applicant actions are shown. The bot sends a ban notice even when the person has never applied. |
| `unbanning` | Telegram unban is being processed or retried | Verification remains unavailable until Telegram confirms the unban |
| `new` after unban | Permanent ban has been lifted and cleanup is complete | Dashboard states that the account is reinstated and offers **Start verification**. A reinstatement notice is sent even if the person has never applied. |

The applicant flow advances through consent, year, month, day, license, and selfie session stages. Session data contains the DOB and Telegram file identifiers only while the application is in progress. The permanent user row deliberately stores no DOB.

The final upload uses a short-lived `submitting` reservation. The reservation prevents duplicate uploads from producing multiple review albums. The bot changes `submitting` to `pending` only if that reservation still exists. A concurrent withdrawal wins over a late upload completion; any late-created review messages are queued for deletion rather than restoring the application. A crashed reservation is reset after 15 minutes. Administrator approval/rejection and applicant withdrawal use compare-and-set transitions so stale or repeated taps cannot overwrite a completed decision.

Pending-application expiration claims `pending -> expired` and writes every review-message deletion to the durable deletion queue in one database transaction, before any Telegram API call. A process restart therefore cannot lose the cleanup work. Queue reconciliation removes only the completed message IDs from the current record, so a later resubmission keeps its own review evidence. Administrator revocation commits the `revoked` state and a durable community-removal task in the same database transaction before Telegram API calls. Permanent unbans replace any pending ban task with a durable `unban` task and persist `unbanning` before contacting Telegram; a crash or API failure can therefore retry the unban without ever reapplying the ban. Once Telegram confirms the unban, the account is reset to `new` and can submit a fresh verification application. If the Telegram unban fails, the account remains `unbanning` and applicant controls stay closed until the retry succeeds. Failed invite revocations remain recorded; failed community removals remain in a bounded exponential-backoff outbox retried at startup and every 15 minutes. The administrator retry control can requeue exhausted work. If an external Telegram operation fails, the account remains unauthorized and future join requests are declined. Invitation creation/delivery, join-request admission, and revocation are serialized within the single polling process, so a join request cannot pass an approved-state check concurrently with revocation. Duplicate approval callbacks do not send duplicate invitations. The explicit administrator resend action can deliver the existing unexpired invitation again.

Telegram delivery is treated as an external side effect, not as proof that a database transition succeeded. If album controls cannot be attached, the bot attempts a separate fallback control message; the administrator queue remains the recovery path if that also fails. Admission remains fail-closed: only the exact `approved` state can pass a join request.

## Admission security

The community must remain private. The bot creates join-request invitations, never unrestricted direct-entry links. Every join request is checked against the requesting Telegram account's database status. Only accounts whose status is exactly `approved` are admitted. Unknown, new, pending, rejected, expired, revoked, and banned accounts are declined. A revoked account may submit a fresh application only after its old removal and invitation cleanup have completed; a banned account cannot restart verification or downgrade its ban through stale applicant controls. Forwarding an invitation does not transfer approval to another Telegram account.

## Telegram permissions

**Private community:** the bot needs administrator permissions to manage invite links, approve join requests, and ban users (for removal on revocation and enforcement against direct additions). The bot also listens for membership updates and removes any account that enters without an approved status. Telegram only sends these updates while the bot is an administrator and `chat_member` updates are enabled. Keep the channel administrator list restricted: Telegram does not allow the bot to remove another administrator, and a failed removal triggers an administrator alert.

There is no verification channel. Applicants start in the bot directly.

## Production deployment: EthioDeploy

EthioDeploy containers do **not** have persistent disks. Do not use SQLite for production state: the database file can disappear on redeploy. Use EthioDeploy's managed PostgreSQL addon instead. It injects `DATABASE_URL` into the project automatically.

Required service configuration:

1. Add a **Postgres** addon to the EthioDeploy project. Confirm that the runtime receives `DATABASE_URL`.
2. Set the project service type to **Background Worker**. This bot uses Telegram long polling and does not serve HTTP.
3. Set the start command to `python bot.py`.
4. Keep one production worker for this bot token.
5. Set the following environment variables:
   - `EVIDENCE_KEYS` (required runtime secret): a persistent 64-character random hexadecimal key. Generate once with `openssl rand -hex 32` in a secure environment. Store it in the secret manager and recovery escrow, never in Git or chat.
   - `DEPLOY_COMMIT` (optional): deployed Git SHA for System status. Missing values display as unreported.
   - `BOT_TOKEN`: BotFather token.
   - `ADMIN_ID`: numeric Telegram user ID of the administrator.
   - `CHANNEL_ID`: numeric ID of the private community.
   - `COMMUNITY_TIMEZONE`: IANA timezone used for age eligibility; defaults to `America/New_York` (US Eastern Time, automatically observing EST/EDT daylight-saving changes).
   - `DATABASE_URL`: injected automatically by the Postgres addon; do not paste it into source control or chat.

EthioDeploy stops the old worker before starting the new one, which avoids overlapping long-polling processes. The Postgres addon survives app redeployments and has provider-managed backups.

### Local development

SQLite is supported only as an explicit local/test backend:

```sh
export ALLOW_SQLITE=true
export DB_PATH=verification.sqlite3
export EVIDENCE_KEYS=...  # persistent 64 hex characters, never regenerate on restart
export BOT_TOKEN=...
export ADMIN_ID=...
export CHANNEL_ID=...
python bot.py
```

Production startup fails if `DATABASE_URL` is missing, preventing a silent fallback to an ephemeral SQLite file.

### Existing SQLite data

Switching from SQLite to Postgres does not magically copy the old database. Stop the production worker first so no writes occur during the snapshot/import. Take a consistent SQLite backup and a PostgreSQL backup before migration. If a SQLite export is available, enable external access for the Postgres addon temporarily, then run the migration from a machine that has both the SQLite file and the Postgres connection string:

```sh
SQLITE_SOURCE=/path/to/verification.sqlite3 \
DATABASE_URL='postgresql://...' \
python migrate_sqlite_to_postgres.py
```

The migration preserves account statuses, active sessions, profile/name records, tracked private-chat message IDs, outstanding message-deletion tasks, revoked-account community-removal tasks (including remove, ban, and unban actions), invite records, and audit records. It creates or upgrades the PostgreSQL moderation-task `action` column before importing queued tasks. It intentionally clears legacy DOB values stored in the permanent users table and discards obsolete verification-channel settings. Compare the imported row counts printed by the script with the source backup before restarting the worker. After migration, turn external database access off again. If no SQLite export exists, the old records cannot be migrated by this script.

## Interface implementation

Every private-chat `/start` deletes the command itself and all previously tracked incoming and outgoing conversational messages in that private chat, invalidates old home-message references, and rebuilds the correct home screen for the account's current status. An ordinary `/start` preserves an in-progress applicant session so the refreshed home screen can offer **Continue**. A `/start verify` deep link intentionally resets the applicant session and opens the consent screen. The bot can delete messages it has tracked, plus known UI/prompt messages from earlier releases; Telegram does not let a bot enumerate arbitrary chat history, so untracked historical messages cannot be discovered. Pending administrator review albums are deliberately retained until the application is decided so `/start` cannot destroy evidence awaiting review. Failed deletions remain in the durable cleanup queue. The applicant and administrator interface uses the standard Telegram Bot API `sendMessage` and `editMessageText` methods with native message entities. Existing HTML message templates are converted to plain text plus Telegram formatting entities before sending. Review submissions use one `sendMediaGroup` album with the applicant details in the caption and decision controls attached to the first media item. Inline buttons use Telegram's default neutral styling; no primary, success, or danger color styles are applied. The same restrained formatting approach is used by the Daily Bulletin bot.

## Backup, restore, and rollback

Use the managed PostgreSQL provider's backup feature as the primary production backup. Before a release that changes persistence behavior, take an additional logical backup from an authorized operator workstation:

```sh
pg_dump --format=custom --no-owner --no-acl --file=verification-pre-release.dump "$DATABASE_URL"
```

Restore into a separate, empty recovery database first; validate row counts and application startup before considering a production restore:

```sh
createdb verification_recovery
pg_restore --no-owner --no-acl --dbname="$RECOVERY_DATABASE_URL" verification-pre-release.dump
```

For a full disaster restore, stop the polling worker, restore the selected backup, verify the `users`, `sessions`, `invite_links`, `deletion_tasks`, `community_removal_tasks`, and `audit_events` tables, then restart exactly one worker. Restoring an older backup can lose decisions and queued cleanup created after that backup; reconcile those events before reopening admission.

Rollback the application by redeploying a version that understands the current moderation schema. Do not roll back to a pre-ban-aware version while any account has status `banned` or any `community_removal_tasks.action='ban'` row remains: older retry logic treats every queued action as a temporary removal (ban followed by unban), which can undo a permanent Telegram ban, and older applicant entry can overwrite the `banned` database state. Before any such rollback, reconcile every banned account and queued moderation task, and ensure no permanent-ban task can be processed by legacy code. Do not drop the action column or moderation task table during rollback.

## Live Telegram smoke test

Run this against a private test group and a non-production test bot before switching the community to the new build:

1. Confirm the bot is an administrator with invite-link, join-request approval, and ban-member permissions.
2. Open the direct `?start=verify` link as a fresh test account. Confirm the screen says **21+**, and DOB selection is button-only.
3. Complete a test submission. Confirm the administrator receives one consolidated review album with the expected controls.
4. Withdraw a pending test request. Confirm the status changes and review images are deleted or appear in the cleanup queue.
5. Submit again and approve the account. Confirm the pending status message is deleted and replaced by one private approval message containing exactly one **REQUEST CHANNEL ACCESS** button. Confirm the invitation expires after 24 hours and requires a join request.
6. Submit a join request from the approved test account and confirm admission. Forward the invite to an unapproved test account and confirm it is declined.
7. Revoke the approved test account. Confirm it is removed, its invitation is revoked, and a subsequent join request is declined.
8. Temporarily simulate a Telegram API failure in a test environment. Confirm cleanup remains queued and succeeds after recovery.

Do not use real applicant identity documents for this smoke test. The bot checks the submitted DOB and account authorization; it does not authenticate document authenticity or face liveness.

## Operational limits

- Run exactly one polling worker for a bot token. Production PostgreSQL startup acquires a session-level advisory lock and exits if another worker already owns it; the lock is released on graceful shutdown and automatically on database disconnect. SQLite development mode does not provide cross-process worker exclusion. The in-process account lock serializes admission, invitation, revocation, ban/unban operations, and removal retries.
- The GitHub Actions suite uses simulated Telegram interactions. A green CI run does not prove live Bot API permissions, message editing behavior, join-request admission, or EthioDeploy startup.
- Age eligibility is calculated from the submitted DOB; identity-document authenticity and facial liveness are not independently verified.
- The bot uses PostgreSQL for production persistence. SQLite is for local development and tests only.
- The polling entry point binds applicant, uploads, administration, invitations, notifications, moderation and maintenance handlers to one worker runtime. Configuration, database, evidence protection, Telegram formatting, recovery and operational status live in separate modules.

## Environment variables

| Variable | Required | Purpose |
|---|---|---|
| `BOT_TOKEN` | Yes | Telegram bot token. |
| `ADMIN_ID` | Yes | Numeric Telegram ID authorized for administrator controls. |
| `CHANNEL_ID` | Yes | Numeric ID of the private community. |
| `DATABASE_URL` | Production | EthioDeploy-managed PostgreSQL connection string. |
| `ALLOW_SQLITE` | Local/tests | Must be exactly `true` to enable SQLite. |
| `DB_PATH` | Local/tests | Optional SQLite database file path; defaults to `verification.sqlite3`. |
| `SQLITE_SOURCE` | Migration only | Path to the source SQLite database for the migration script. |

The complete inline callback payload and authorization matrix is documented in [CALLBACK_MATRIX.md](CALLBACK_MATRIX.md).

## Tests

```sh
ALLOW_SQLITE=true python -m unittest discover -v
python -m py_compile bot.py age_check.py admission.py
```

CI runs the suite against both SQLite and PostgreSQL.

## Dependency and merge checks

The default install uses `requirements.lock` as constraints for the supported
Python 3.12 runtime. Update the reviewed constraints as part of a dependency
change and rerun both SQLite and PostgreSQL suites against disposable databases.
A green unit suite does not validate behavior against a live Telegram bot.

Recommended repository-owner controls: protect `main` with pull requests,
resolved review conversations, and the SQLite and PostgreSQL test checks. Keep
these settings outside deployment and do not bypass them to merge. Check
administration access and logs separately from this code change; rotate the bot
token through BotFather and update the host secret if real log exposure is
confirmed. Never copy credentials or applicant evidence into a GitHub issue.


## Upgrade and operation

Before switching workers, stop the old version and take a restricted backup. Set EVIDENCE_KEYS before starting this version. Both the SQLite development entry point and PostgreSQL worker require it. Startup under the worker lock seals legacy session JSON, review DOBs and Telegram media references with AES-256-GCM, binding each field to its account. It does not encrypt Telegram copies, invite URLs, profile data or provider backups. Old database snapshots may still include plaintext. Never start an older plaintext worker against a migrated database. Roll back with a compatible backup while the worker is stopped.

To rotate, set EVIDENCE_KEYS to the new key followed by a comma and the previous key. Restart once to authenticate and reseal all current records. Verify the worker started, then remove the previous key from the worker and restart. Escrow old keys for the lifetime of any corresponding encrypted backups. Authentication failure aborts the migration transaction. Restore the correct keys instead of deleting records. After an offline SQLite import, start the new worker before allowing access.

Each new submission has a random review identifier. For pre-upgrade albums use Review queue to open fresh controls. A missing, expired, superseded or ineligible record cannot be approved. The review deadline uses the original evidence timestamp even if an album is restored. Session expiry is based on inactivity. Applicants can correct DOB or replace the ID before sending a selfie. After submission use Withdraw request while pending. Approved applicants can reopen the bot to refresh expired invitations. Manual delivery remains under admin control.

System status checks channel permissions, version, storage and overdue records. Delivery issues shows operational queues. Join decisions are persisted before calling Telegram, rechecked against current status and retried with backoff up to six attempts. Check permissions and actual channel state before retrying stopped joins. A lost Telegram response can leave an already processed request in the queue. The worker checks joins every 30 seconds and runs isolated privacy and notification jobs every 15 minutes. Review albums request Telegram content protection. This does not prevent all copies.

Run `python -m unittest` using isolated test storage. For PostgreSQL set DATABASE_URL only to a disposable test database. Never point tests at production. After rollout use synthetic fixtures to verify both upload formats, approval, denial, withdrawal, expired invitation refresh, revocation, and restart recovery in a private test channel.
