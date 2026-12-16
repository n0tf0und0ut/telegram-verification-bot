# Telegram 18+ Manual Verification Bot

This bot runs via Telegram polling. Applicants interact with the bot; the administrator reviews applications in a private Telegram chat.

## Important privacy and operational notes
- The bot asks applicants for their date of birth, the front of a driver's license, and a selfie.
- It forwards the images to the configured administrator's Telegram chat for manual review. Telegram bot chats are not end-to-end encrypted. Do not deploy this unless you have an appropriate privacy notice, consent, access controls, retention/deletion procedure, and a lawful basis to collect these documents.
- This starter does not download image files to disk, but Telegram and the admin chat may retain message copies. Delete review messages after deciding and configure a short retention period.
- Age is based on the date of birth the applicant enters; the administrator must visually check the license and selfie. This is not an automated authenticity or liveness check.
- "Once" means once per Telegram account ID, not once per human. Multiple Telegram accounts cannot reliably be linked to one person.
- SQLite data on many free hosting plans is ephemeral. Use persistent storage before relying on permanent approval records. Render persistent disks may require a paid plan.
- The bot should be an administrator in the private channel with permission to create invite links. It needs permission to manage invite links; don't grant unrelated admin rights.
- Set CHANNEL_ID to the numeric channel ID (often begins -100). Do not use a public @username for a private channel.

## Environment variables
- BOT_TOKEN: token from BotFather (keep secret)
- ADMIN_ID: your numeric Telegram user ID
- CHANNEL_ID: numeric ID of your private channel
- DB_PATH: optional SQLite path, defaults to `verification.sqlite3`

## Run locally
Python 3.11+
```bash
pip install -r requirements.txt
python bot.py
```

## Render
Create a Background Worker from this repository:
- Build command: `pip install -r requirements.txt`
- Start command: `python bot.py`
- Add the environment variables above.
- Use persistent storage for `DB_PATH` if the host/plan supports it. Without persistent storage, records can be lost on redeploy/restart.
- A continuously running worker may require a paid hosting plan. Check current Render pricing and plan limits.

## Applicant commands
- `/start` begin
- `/cancel` cancel
- `/access` request a fresh one-use, 24-hour invitation after approval

## Admin commands
- `/pending` list pending applications
- `/stats` show counts
