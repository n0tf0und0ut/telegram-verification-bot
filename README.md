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

For better legibility, applicants can send images as **files/documents** rather than Telegram photos. Accepted document formats are JPEG, PNG, and WEBP, up to 10 MB. Document uploads are forwarded as documents so Telegram does not recompress them.

## Privacy, retention, and deletion

- The bot does not authenticate license security features, verify the issuing authority, or perform facial liveness checks. Review is manual.
- Telegram bot chats are not end-to-end encrypted. The administrator receives the entered DOB, license image, and selfie.
- DOB and Telegram file identifiers are held in the in-progress SQLite session only. Abandoned sessions expire after **24 hours**; submitted/cancelled/withdrawn sessions are cleared immediately.
- Pending applications expire after **30 days**. The bot attempts to delete the administrator's review messages when an application expires.
- Review messages are deleted after an approve/reject decision by default. Applicant-submitted DOB and image messages are deleted where Telegram permits.
- Failed Telegram message deletions are written to a durable retry queue. The bot retries every 15 minutes and on startup. The administrator can also tap **Retry document cleanup** in the dashboard. A message that Telegram reports as already deleted is treated as complete.
- SQLite secure-delete is enabled and the WAL is checkpointed after retention cleanup. This reduces residual data in the active database; it does not guarantee erasure from filesystem snapshots, backups, Telegram infrastructure, screenshots, downloads, or administrator-saved copies.
- Audit events retain administrative actions for up to **365 days**. Expired invitation records are purged. Approved/revoked account status records remain so admission enforcement continues to work.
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

## Deployment and environment

Required environment variables:

- `BOT_TOKEN`: BotFather token.
- `ADMIN_ID`: numeric Telegram user ID of the administrator.
- `CHANNEL_ID`: numeric ID of the private community.
- `DB_PATH`: absolute path to the SQLite database on **persistent storage**. The default relative path is suitable only for local development.

Runtime command: `python bot.py`.

For EthioDeploy, configure the service to run that command, provide the three required secrets/IDs, and set `DB_PATH` to a persistent mounted storage path. Run **one bot instance only**: Telegram long polling and the SQLite database are not configured for multi-replica operation. Do not assume the container's ordinary filesystem survives redeployments; verify persistent-volume behavior before production use. The EthioDeploy account is not connected to this workspace, so platform-side settings and the live deployment cannot be inspected or changed from this repository workflow.

Python 3.11+:

```sh
pip install -r requirements.txt
python -m unittest discover -v
python -m py_compile bot.py age_check.py admission.py
python bot.py
```
