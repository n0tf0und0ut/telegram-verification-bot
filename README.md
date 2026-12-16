# Telegram 18+ Manual Verification Bot

## Applicant flow
1. The bot displays a concise age-verification consent screen: the 18+ restriction, the date of birth/license photo/selfie required, the channel administrator as reviewer, and the privacy notice. The only buttons are **Continue** and **Cancel**.
2. The applicant explicitly chooses **Continue** or **Cancel**.
3. After consent, the applicant enters a date of birth. The bot checks the 18+ threshold before requesting images.
4. The applicant sends the front of a driver's license and a selfie.
5. The bot sends the application to the configured administrator for manual review.
6. The administrator can save either photo manually in Telegram, or toggle **Keep review messages** before approving/rejecting. The default is OFF, so review messages are deleted after the decision. If enabled, the review messages remain in the administrator's chat.

Follow-up prompts explain the required date format, license-photo requirements, and selfie requirements. The submission confirmation provides **/delete_me** for withdrawing a pending application and requesting deletion of review messages. Applicants can use **/cancel** before submission. Administrator: use `/purge TELEGRAM_USER_ID` to attempt deletion of retained review messages later.

## Privacy and security
- Date of birth and images are sent to the configured administrator's private Telegram chat.
- Telegram bot chats are not end-to-end encrypted. The administrator can view or save submissions; Telegram may retain copies outside the bot's control.
- The bot does not download image files to disk.
- New DOB values are not stored in SQLite. On startup, DOB values left by earlier versions are cleared.
- The bot attempts to delete applicant-submitted DOB/photo messages from the applicant's chat after processing. Administrator review messages are deleted after a decision by default. The administrator can explicitly toggle **Keep review messages** on the review card to retain those messages in the admin chat, then use `/purge TELEGRAM_USER_ID` to attempt deletion later. The administrator can also manually save individual photos using Telegram before deciding. Telegram may refuse deletion, and separately saved copies cannot be recalled.
- SQLite stores Telegram user ID, status, timestamps, and review message IDs for cleanup. Use persistent storage if approval records must survive restarts.
- This is manual review, not automated identity verification, document-authenticity detection, or liveness checking.
- One application per Telegram account does not mean one application per person.

Only collect identity documents if you have an appropriate legal basis, privacy notice, access controls, and retention process.

## Environment variables
- BOT_TOKEN: BotFather token; keep it secret.
- ADMIN_ID: numeric Telegram user ID of the reviewing administrator.
- CHANNEL_ID: numeric ID of the private channel, commonly beginning with -100.
- DB_PATH: optional SQLite path; defaults to verification.sqlite3.

The bot must be a channel administrator with permission to create invite links. Use the numeric CHANNEL_ID, not a public @username. Grant only required permissions.

## Run locally
Python 3.11+.

    pip install -r requirements.txt
    python bot.py

## Render
Create a Background Worker:
- Build command: pip install -r requirements.txt
- Start command: python bot.py
- Configure the environment variables above.
- Configure persistent storage for DB_PATH if records must survive restarts. SQLite on ephemeral storage can lose records on redeploy or restart.

## Commands
Applicants: /start, /cancel, /delete_me, /access.
Administrator: /pending, /stats, /purge TELEGRAM_USER_ID.
