# Telegram 18+ Verification and Private-Channel Admission Bot

The bot verifies applicants in private chat and controls admission to a separate private community channel. A separate Telegram **verification channel** acts as the public-facing lobby; it is not the community itself and does not receive identity documents.

## Intended channel layout

- **Verification channel:** Applicants find the instructions and links here. Pin the onboarding post from `VERIFICATION_CHANNEL_POST.md`.
- **Private bot chat:** Applicants submit their date of birth, license-front photo, and selfie directly to the bot.
- **Private community channel:** The Bus Stop. The bot admits only Telegram accounts whose database status is `approved`.

The bot does not need to be a member of the verification channel. The verification channel should not contain applicant documents or the private community's direct unrestricted invite link.

## Applicant flow

1. Applicant opens the verification channel and taps the bot's `Start verification` link.
2. The bot asks for consent, date of birth, the front of a driver's license, and a selfie in private chat.
3. The bot forwards the submission to the administrator for manual review.
4. On approval, the bot automatically creates a 24-hour community join-request link and sends it privately to the applicant.
5. The applicant requests entry through that link. The bot checks the requesting Telegram user ID against the approved database record and approves only that account.
6. A forwarded link does not authorize another Telegram account. Unknown, pending, rejected, and revoked accounts are declined.

The invite is a **join-request link**, not a one-click admission link. Telegram does not bind the URL itself to a Telegram user. The bot enforces account binding when it receives the join request. Do not replace this with a normal unrestricted invite link.

## Administrator controls

- `/pending` — list pending applications.
- `/stats` — show status counts.
- `/allow TELEGRAM_USER_ID` — authorize an account without requiring it to use the bot. The person can then use the reusable entry-request link.
- `/entry_link` — create a reusable community join-request link. Pin this in the verification channel for already-authorized people, or share it directly. The bot still checks every join request against the approved account list.
- `/revoke TELEGRAM_USER_ID` — revoke authorization and attempt to remove the account from the community. Future join requests are declined.
- `/purge TELEGRAM_USER_ID` — attempt to delete retained administrator review messages.

### Letting someone in without the bot

1. Obtain their numeric Telegram user ID.
2. Run `/allow TELEGRAM_USER_ID` in the administrator's private chat with the bot.
3. Send them the reusable join-request link created by `/entry_link`, or make it available in the verification channel.
4. When they request to join, the bot sees their approved status and admits them. They do not need to start or message the bot.

This is an explicit administrator trust exception. It is not age verification.

## Verification-channel pinned post

Use the copy in [VERIFICATION_CHANNEL_POST.md](VERIFICATION_CHANNEL_POST.md). Replace `YOUR_BOT_USERNAME` with the bot's actual username. Generate the reusable community entry-request link with `/entry_link` and place it in the pinned post only if you want approved/allowlisted users to have a self-service route. Do not publish a normal invite link.

## Privacy and security

- Date of birth and images are sent to the configured administrator's private Telegram chat.
- Telegram bot chats are not end-to-end encrypted. The administrator can view or save submissions; Telegram may retain copies outside the bot's control.
- The bot does not download image files to disk.
- New DOB values are not stored in SQLite. On startup, DOB values left by earlier versions are cleared.
- The bot attempts to delete applicant-submitted DOB/photo messages after processing. Administrator review messages are deleted after a decision by default. Telegram may refuse deletion, and separately saved copies cannot be recalled.
- SQLite stores Telegram user ID, status, timestamps, and review message IDs. Configure persistent storage for `DB_PATH`; SQLite on ephemeral storage can lose approvals after a restart or redeploy.
- The bot performs manual review only. It does not authenticate identity documents or perform liveness checks.
- One application per Telegram account does not mean one application per person.

Only collect identity documents if you have an appropriate legal basis, privacy notice, access controls, and retention process.

## Telegram permissions

Make the bot an administrator in the **private community channel** with:
- Invite users / manage invite links.
- Approve join requests.
- Ban users (needed to remove a revoked member).

The bot does not need admin permissions in the verification channel unless you want it to publish or manage posts there.

Keep the community private. The bot must receive `chat_join_request` updates; polling is configured to request all update types.

## Environment variables

- `BOT_TOKEN`: BotFather token; keep it secret.
- `ADMIN_ID`: numeric Telegram user ID of the reviewing administrator.
- `CHANNEL_ID`: numeric ID of the private community channel, commonly beginning with `-100`.
- `DB_PATH`: optional SQLite path; defaults to `verification.sqlite3`.

## Run locally

Python 3.11+.

    pip install -r requirements.txt
    python bot.py

## Render

Create a Background Worker:
- Build command: `pip install -r requirements.txt`
- Start command: `python bot.py`
- Configure the environment variables above.
- Attach a persistent disk and set `DB_PATH` to a path on that disk (for example, `/var/data/verification.sqlite3`).

## Commands

Applicants: `/start`, `/cancel`, `/delete_me`, `/access`.

Administrator: `/pending`, `/stats`, `/allow TELEGRAM_USER_ID`, `/revoke TELEGRAM_USER_ID`, `/entry_link`, `/purge TELEGRAM_USER_ID`.
