# Redeem Bot

Telegram bot for single-use config code redemption. Admin pastes bulk stock, generates N codes with `/cd N`, users redeem once.

## Features
- Admin panel: add stock, generate codes, stats, users, broadcast, reset code, clear unused stock
- User panel: redeem, my stats, my configs
- Single-use codes (`CD-XXXXXXXX`) — enforced in one SQLite transaction
- Beautiful config delivery with code block + time + redeemer
- Health endpoint for Render web service + optional keepalive ping
- Stock parser handles the pasted `phone:pass | NAME = ... | ROLE = ...` format

## Local run

```bash
python -m venv venv && source venv/bin/activate
pip install -r requirements.txt
export BOT_TOKEN=...        # from @BotFather
export ADMIN_IDS=123456789  # your Telegram id (get from @userinfobot)
python bot.py
