# The Bus Stop · 18+ Verification Bot

A private Telegram admission bot. Routine applicant and administrator workflows are button-driven. The only required command is Telegram's initial `/start` entry point; after that, users navigate using inline buttons. Applicants still enter their date of birth as text and upload the two required images.

## Applicant experience

1. Open the bot and tap **Start verification**.
2. Read the age/privacy notice and tap **I agree — continue**.
3. Enter date of birth in `YYYY-MM-DD` format.
4. Upload the front of the driver's license.
5. Upload a clear selfie.
6. The bot sends the application to the administrator and displays **Application submitted**.
7. The applicant can use **Application status** or **Withdraw / delete my application** from the persistent menu.
8. On approval, the bot creates a 24-hour community join-request link and sends it directly to the applicant.

The applicant's DOB and uploaded Telegram file IDs are temporarily stored in the SQLite session table so the flow survives process restarts. The session is deleted after submission, cancellation, or withdrawal. New DOB values are not copied into the users table. Telegram may retain messages or media outside the bot's control.

## Private verification channel automation

When the configured administrator adds the bot as an administrator to the separate private verification channel, Telegram notifies the bot. It automatically creates or refreshes the onboarding post, pins it, and places a reusable community join-request link in that post. The link is account-checked: only users already marked approved can enter. This gives trusted exceptions a route that does not require them to start or message the bot. The administrator dashboard also exposes a button to generate/retrieve the private verification-channel invite link.

The bot must have permission in the verification channel to post messages, pin messages, and create invite links. It detects the channel automatically from the membership update; no channel ID needs to be copied into environment variables. Applicants can also start verification directly from the bot's deep link.

## Administrator experience

Open the bot's private chat as the configured administrator and tap `/start` once to open the dashboard.

- **Pending applications** lists outstanding applications. Select one to inspect its status and decide. The submitted DOB and images are delivered to the administrator's private chat; the image message includes **Approve** and **Reject** buttons.
- **Authorize trusted user** marks a Telegram numeric ID as approved without requiring that person to start or submit documents. This is a trust exception, not age verification.
- **Revoke access** changes the account status to revoked, attempts to remove a current member, and causes future join requests to be declined.
- **Approved users** lists recently approved accounts and whether they were approved by application or trusted exception.
- **Statistics** shows status counts.

All administrative callback actions verify the configured administrator Telegram ID. Text input is requested only when a numeric Telegram ID is necessary; all navigation and decisions use buttons. The administrator can use Telegram's own review messages' Approve/Reject buttons or the dashboard.

## Admission security

The community remains private. The bot creates join-request invitations, not unrestricted direct-entry links. Every join request is checked against the requesting Telegram account's database status. Only `approved` is admitted. Unknown, new, pending, rejected, and revoked accounts are declined. Forwarding an invitation does not transfer approval to another Telegram account.

A trusted exception does not need to start or message the bot. The administrator only needs their numeric Telegram ID; they can then use an existing controlled join-request route. Telegram does not allow a bot to initiate a private message to a user who has never started it, so the bot cannot privately deliver an invitation to a never-contacted trusted user. They must obtain the controlled invitation through a channel or an administrator-provided route.

## Privacy and limitations

- Bot chats are not end-to-end encrypted.
- The administrator receives the entered DOB, license-front image, and selfie for manual review.
- The bot does not authenticate document security features, verify the issuer, or perform liveness detection.
- Applicant-sent messages are deleted where Telegram permits. Review messages are deleted after a decision by default; deletion failures are logged.
- SQLite stores Telegram IDs, status, timestamps, source, review message IDs, and in-progress session data. Session data contains DOB and Telegram file IDs only until submission/cancellation. Use persistent storage for `DB_PATH`.
- Deleting bot-held records cannot recall Telegram copies, screenshots, downloads, or administrator-saved copies.
- One Telegram account per application does not prove one application per person.

Collect identity documents only with an appropriate legal basis, clear notice, access controls, and retention policy.

## Required Telegram permissions

In the private community, the bot needs administrator permissions to:
- Manage invite links / invite users.
- Approve join requests.
- Ban users (required for removal on revocation).

In the private verification channel, the bot also needs administrator permissions to post messages, pin messages, and create invite links. Keep both channels private. Polling requests all Telegram update types, including join requests.

## Environment

- `BOT_TOKEN`: BotFather token.
- `ADMIN_ID`: numeric Telegram user ID of the administrator.
- `CHANNEL_ID`: numeric ID of the private community.
- `DB_PATH`: optional SQLite path, default `verification.sqlite3`.

Python 3.11+:

```sh
pip install -r requirements.txt
python bot.py
```

For Render, deploy as a Background Worker with build command `pip install -r requirements.txt`, start command `python bot.py`, and a persistent disk mounted at the configured `DB_PATH`.

## Tests

```sh
python -m unittest discover -v
python -m py_compile bot.py age_check.py admission.py
```
