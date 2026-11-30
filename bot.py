# language: Python 3.11+, file: bot.py, target: Telegram Bot API on Render (polling + health server)
# Single-file redeem bot with bulletproof universal parser and fixed stock allocation.

import os
import re
import html
import json
import time
import secrets
import sqlite3
import threading
import logging
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

import telebot
from telebot import types

# ---------- config ----------
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("redeem-bot")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise SystemExit("BOT_TOKEN env var is required.")

ADMIN_IDS = sorted({int(x) for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if x})
DB_PATH = os.environ.get("DB_PATH", "redeem_bot.db")
PORT = int(os.environ.get("PORT", "8080"))
KEEPALIVE_URL = os.environ.get("KEEPALIVE_URL", "").strip()

CODE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/I/1
CODE_LEN = 8
DEVELOPER = "@SHAKIB2016"

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")
pending = {}  # user_id -> {"state": "..."}
admin_recent_codes = {} # admin_id -> [list of codes]

# ---------- helpers ----------
def now_str():
    return datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")

def is_admin(uid: int) -> bool:
    return uid in ADMIN_IDS

def get_conn():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn

def init_db():
    conn = get_conn()
    with conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            user_id       INTEGER PRIMARY KEY,
            username      TEXT,
            first_name    TEXT,
            joined_at     TEXT,
            total_redeems INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS configs (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            content    TEXT NOT NULL,
            status     TEXT DEFAULT 'available',
            added_by   INTEGER,
            added_at   TEXT,
            claimed_by INTEGER,
            claimed_at TEXT
        );
        CREATE TABLE IF NOT EXISTS codes (
            code        TEXT PRIMARY KEY,
            config_id   INTEGER NOT NULL,
            created_by  INTEGER,
            created_at  TEXT,
            used        INTEGER DEFAULT 0,
            redeemed_by INTEGER,
            redeemed_at TEXT,
            FOREIGN KEY (config_id) REFERENCES configs(id)
        );
        CREATE INDEX IF NOT EXISTS idx_configs_status ON configs(status);
        CREATE INDEX IF NOT EXISTS idx_codes_used     ON codes(used);
        """)
        
        # Auto-migrate: mark any configs that already have generated codes as 'assigned' 
        # so they don't get picked again by a new /cd command.
        conn.execute("""
            UPDATE configs SET status='assigned' 
            WHERE id IN (SELECT config_id FROM codes WHERE used=0) AND status='available'
        """)
    conn.close()

def register_user(tg_user):
    conn = get_conn()
    with conn:
        conn.execute(
            "INSERT INTO users (user_id, username, first_name, joined_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, first_name=excluded.first_name",
            (tg_user.id, tg_user.username, tg_user.first_name, now_str()),
        )
    conn.close()

def available_stock() -> int:
    conn = get_conn()
    try:
        return conn.execute("SELECT COUNT(*) c FROM configs WHERE status IN ('available', 'assigned')").fetchone()["c"]
    finally:
        conn.close()

def _gen_unique_code(conn, prefix="SK") -> str:
    while True:
        body = "".join(secrets.choice(CODE_CHARS) for _ in range(CODE_LEN))
        code = f"{prefix}-{body}"
        if not conn.execute("SELECT 1 FROM codes WHERE code=?", (code,)).fetchone():
            return code

# ---------- Bulletproof Universal Stock Parsing ----------
def parse_stock(raw: str):
    if not raw: return []
    raw = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not raw: return []

    lines = raw.split("\n")
    blobs = []
    current_blob = []
    
    meta_keywords = [
        "plan:", "expiry:", "pc key:", "key expiry:", "status:", "found:", 
        "country:", "api:", "downloaded:", "config by", "configby", 
        "memberships:", "purchased:", "started:", "date:", "time:",
        "courses:", "courses =", "role:", "course purchased:", "enrolled courses",
        "plan =", "expiry =", "country =", "api =", "memberships =", "purchased ="
    ]
    
    for line in lines:
        line = line.strip()
        if not line: continue
        
        # Strip common hit prefixes
        line = re.sub(r'^(?:🎯 HIT \| |HIT \| |HIT \|)', '', line, flags=re.IGNORECASE).strip()
            
        # Skip separator lines
        if line.startswith("===") or line.startswith("---"):
            continue
            
        lower_line = line.lower()
        is_meta = any(lower_line.startswith(mk) for mk in meta_keywords)
        
        is_cred = False
        if ":" in line and not is_meta:
            pre_colon = line.split(":")[0].strip()
            
            # Check if it's a valid Email, Phone, or User format
            if re.match(r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$', pre_colon) or re.match(r'^01\d{9}$', pre_colon):
                is_cred = True
            elif " | " not in pre_colon and not pre_colon.startswith("http"):
                is_cred = True
                
        if is_cred:
            if current_blob:
                blobs.append(" ".join(current_blob))
                current_blob = []
            current_blob.append(line)
        else:
            if current_blob:
                current_blob.append(line)
                
    if current_blob:
        blobs.append(" ".join(current_blob))
        
    valid_blobs = []
    seen = set()
    
    for b in blobs:
        if ":" not in b: continue
        
        # Split only on the FIRST colon to separate user and pass
        parts = b.split(":", 1)
        if len(parts) < 2: continue
        
        user = parts[0].strip()
        pass_part = parts[1].strip()
        
        # Extract just the password part before any spaces or pipes
        password = re.split(r'[\s|]', pass_part)[0].strip()
        
        if not user or not password:
            continue
            
        dedupe_key = f"{user}:{password}".lower()
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        
        valid_blobs.append(b)
        
    return valid_blobs

def add_configs(configs, added_by):
    if not configs:
        return 0
    conn = get_conn()
    try:
        with conn:
            conn.executemany(
                "INSERT INTO configs (content, status, added_by, added_at) VALUES (?, 'available', ?, ?)",
                [(c, added_by, now_str()) for c in configs],
            )
        return len(configs)
    finally:
        conn.close()

# ---------- codes ----------
def generate_codes(n, admin_id, prefix="SK"):
    prefix = re.sub(r'[^A-Z0-9]', '', prefix.upper())
    conn = get_conn()
    out = []
    try:
        cur = conn.cursor()
        # Lock only 'available' configs
        rows = cur.execute(
            "SELECT id FROM configs WHERE status='available' ORDER BY id LIMIT ?", (n,)
        ).fetchall()
        
        if not rows:
            return [], 0
        n = min(n, len(rows))
        for r in rows:
            cid = r["id"]
            code = _gen_unique_code(conn, prefix)
            cur.execute(
                "INSERT INTO codes (code, config_id, created_by, created_at, used) VALUES (?, ?, ?, ?, 0)",
                (code, cid, admin_id, now_str()),
            )
            # Mark as assigned so the NEXT /cd doesn't pick it up again
            cur.execute("UPDATE configs SET status='assigned' WHERE id=?", (cid,))
            out.append(code)
        conn.commit()
        return out, n
    finally:
        conn.close()

# ---------- redeem ----------
def redeem(code, tg_user):
    conn = get_conn()
    try:
        cur = conn.cursor()
        
        if "-" not in code:
            return ("not_found", None)
            
        prefix = code.split("-")[0]
        
        redeemed_count = cur.execute(
            "SELECT COUNT(*) c FROM codes WHERE redeemed_by=? AND code LIKE ?", 
            (tg_user.id, f"{prefix}-%")
        ).fetchone()["c"]
        
        if redeemed_count >= 1:
            return ("limit_reached", prefix)

        row = cur.execute("SELECT config_id, used FROM codes WHERE code=?", (code,)).fetchone()
        if not row:
            return ("not_found", None)
        if row["used"]:
            return ("already_used", None)
            
        cfg = cur.execute("SELECT id, content, status FROM configs WHERE id=?", (row["config_id"],)).fetchone()
        if not cfg or cfg["status"] not in ("available", "assigned"):
            return ("no_stock", None)
            
        u1 = cur.execute(
            "UPDATE codes SET used=1, redeemed_by=?, redeemed_at=? WHERE code=? AND used=0",
            (tg_user.id, now_str(), code),
        )
        if u1.rowcount != 1:
            conn.rollback()
            return ("already_used", None)
            
        u2 = cur.execute(
            "UPDATE configs SET status='claimed', claimed_by=?, claimed_at=? WHERE id=? AND status IN ('available', 'assigned')",
            (tg_user.id, now_str(), cfg["id"]),
        )
        if u2.rowcount != 1:
            conn.rollback()
            return ("no_stock", None)
            
        cur.execute("UPDATE users SET total_redeems = COALESCE(total_redeems,0) + 1 WHERE user_id=?", (tg_user.id,))
        conn.commit()
        return ("ok", cfg["content"])
    finally:
        conn.close()

def normalize_code(raw: str) -> str:
    raw = (raw or "").strip().upper().replace(" ", "")
    if "-" in raw:
        return raw
    m = re.match(r'^([A-Z]{2,4})([A-Z0-9]{6,10})$', raw)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    return raw

# ---------- message builders ----------
def send_redeemed(chat_id, tg_user, code, content):
    safe = html.escape(content)
    name = html.escape(tg_user.first_name or "User")
    text = (
        "🎉 <b>REDEEMED SUCCESSFULLY</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"<pre>{safe}</pre>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"🔑 <b>Code:</b> <code>{html.escape(code)}</code>\n"
        f"⏱️ <b>Time:</b> {now_str()}\n"
        f"👤 <b>Redeemed by:</b> {name}\n"
        "💌 <b>Please take a screenshot and send it to the bot.</b>\n\n"
        "⚠️ <i>This code is now used and cannot be redeemed again.</i>\n"
        f"🛠 <b>DEVELOPER :</b> <a href=\"https://t.me/{DEVELOPER.lstrip('@')}\">{DEVELOPER}</a>"
    )
    bot.send_message(chat_id, text, disable_web_page_preview=True)

def notify_admins_redeem(tg_user, code):
    for aid in ADMIN_IDS:
        try:
            bot.send_message(
                aid,
                f"🔔 <b>New Redeem</b>\n\n"
                f"👤 {html.escape(tg_user.first_name or 'User')} (<code>{tg_user.id}</code>)\n"
                f"🔑 <code>{html.escape(code)}</code>",
            )
        except Exception:
            pass

# ---------- screenshot handler ----------
def _handle_screenshot(m, file_id, is_file=False):
    sender_name = html.escape(m.from_user.first_name or "User")
    username = f"@{m.from_user.username}" if m.from_user.username else "No username"
    caption = (
        f"📸 <b>New Screenshot Received</b>\n\n"
        f"👤 <b>From:</b> {sender_name} ({username})\n"
        f"🆔 <b>User ID:</b> <code>{m.from_user.id}</code>"
    )
    for aid in ADMIN_IDS:
        try:
            if is_file:
                bot.send_document(aid, file_id, caption=caption, parse_mode="HTML")
            else:
                bot.send_photo(aid, file_id, caption=caption, parse_mode="HTML")
        except Exception as e:
            log.error(f"Failed to send screenshot to admin {aid}: {e}")
            
    bot.reply_to(
        m, 
        "✅ <b>Screenshot Received!</b>\n\nAdmin will verify it shortly. Thank you!", 
        parse_mode="HTML"
    )

@bot.message_handler(content_types=["photo"])
def on_photo(m):
    if is_admin(m.from_user.id):
        return
    _handle_screenshot(m, m.photo[-1].file_id, is_file=False)

# ---------- panels ----------
def user_panel():
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("🔑 Redeem Code", callback_data="u:redeem"),
        types.InlineKeyboardButton("📊 My Stats",   callback_data="u:stats"),
    )
    kb.add(
        types.InlineKeyboardButton("📥 My Redeem", callback_data="u:configs"),
        types.InlineKeyboardButton("❓ Help",       callback_data="u:help"),
    )
    return kb

def admin_panel():
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("📦 Add Stock",       callback_data="a:addstock"),
        types.InlineKeyboardButton("🎲 Generate Codes",  callback_data="a:gen"),
    )
    kb.add(
        types.InlineKeyboardButton("📊 Stats",           callback_data="a:stats"),
        types.InlineKeyboardButton("📋 Recent Codes",    callback_data="a:codes"),
    )
    kb.add(
        types.InlineKeyboardButton("👥 Users",           callback_data="a:users"),
        types.InlineKeyboardButton("📢 Broadcast",       callback_data="a:broadcast"),
    )
    kb.add(
        types.InlineKeyboardButton("♻️ Reset Code",      callback_data="a:resetcode"),
        types.InlineKeyboardButton("🗑 Clear Unused Stock", callback_data="a:clearstock"),
    )
    return kb

# ---------- commands ----------
@bot.message_handler(commands=["start"])
def cmd_start(m):
    register_user(m.from_user)
    name = html.escape(m.from_user.first_name or "there")
    if is_admin(m.from_user.id):
        bot.send_message(
            m.chat.id,
            f"👋 <b>Welcome back, Boss!</b>\n\n"
            f"📦 Available Stock: <b>{available_stock()}</b>\n\n"
            f"🛠 DEVLOPER : {DEVELOPER}\n\n"
            "Manage the bot from the panel below.",
            reply_markup=admin_panel(),
            disable_web_page_preview=True,
        )
    else:
        bot.send_message(
            m.chat.id,
            f"👋 <b>Welcome, {name}!</b>\n\n"
            "Redeem a config code in seconds. Each code is <b>single-use</b>.\n\n"
            "👉 Tap <b>Redeem Code</b> below and send your code.\n"
            "Or type <code>/redeem CODE</code>.",
            reply_markup=user_panel(),
        )

@bot.message_handler(commands=["admin"])
def cmd_admin(m):
    if not is_admin(m.from_user.id):
        return bot.reply_to(m, "⛔ Admin only.")
    bot.reply_to(
        m,
        f"👑 <b>Admin Panel</b>\n\n📦 Available Stock: <b>{available_stock()}</b>",
        reply_markup=admin_panel(),
    )

@bot.message_handler(commands=["help"])
def cmd_help(m):
    bot.reply_to(
        m,
        "🔑 <code>/redeem CODE</code> — redeem a code\n"
        "📸 Send screenshot — verify your redeem\n"
        "📊 /start — open your panel\n\n"
        f"🛠 DEVLOPER : {DEVELOPER}",
        disable_web_page_preview=True,
    )

@bot.message_handler(commands=["cancel"])
def cmd_cancel(m):
    pending.pop(m.from_user.id, None)
    bot.reply_to(m, "❌ Cancelled.")

# ---------- /redeem ----------
def _handle_redeem(m, raw_code):
    code = normalize_code(raw_code)
    status, content = redeem(code, m.from_user)
    if status == "ok":
        send_redeemed(m.chat.id, m.from_user, code, content)
        notify_admins_redeem(m.from_user, code)
    elif status == "limit_reached":
        bot.reply_to(m, f"⚠️ <b>Limit Reached!</b>\n\nYou have already redeemed a <b>{content}</b> code.\nYou can only redeem 1 code per category.")
    elif status == "not_found":
        bot.reply_to(m, "❌ Invalid code.")
    elif status == "already_used":
        bot.reply_to(m, "⚠️ This code has already been redeemed.")
    elif status == "no_stock":
        bot.reply_to(m, "😔 No stock is available for this code. Contact admin.")

@bot.message_handler(commands=["redeem"])
def cmd_redeem(m):
    register_user(m.from_user)
    parts = (m.text or "").split(None, 1)
    if len(parts) < 2:
        pending[m.from_user.id] = {"state": "waiting_redeem"}
        return bot.reply_to(m, "🔑 Send me the code now (e.g. <code>SK-ABCD1234</code>).")
    _handle_redeem(m, parts[1])

# ---------- /cd ----------
@bot.message_handler(commands=["cd", "gen"])
def cmd_cd(m):
    if not is_admin(m.from_user.id):
        return bot.reply_to(m, "⛔ Admin only.")
    
    parts = (m.text or "").split()
    prefix = "SK"
    n = 10
    
    if len(parts) == 2:
        if parts[1].isdigit():
            n = int(parts[1])
        else:
            prefix = parts[1].upper()
    elif len(parts) >= 3:
        prefix = parts[1].upper()
        if parts[2].isdigit():
            n = int(parts[2])
        else:
            return bot.reply_to(m, "Usage: <code>/cd EX 10</code> (Prefix Count) or <code>/cd 10</code>")
            
    prefix = re.sub(r'[^A-Z0-9]', '', prefix)
    if not prefix:
        prefix = "SK"

    if n < 1 or n > 500:
        return bot.reply_to(m, "Count must be between 1 and 500.")
        
    codes, actual = generate_codes(n, m.from_user.id, prefix)
    if not codes:
        return bot.reply_to(m, "😔 No available stock. Add stock first via /addstock.")
    
    admin_recent_codes[m.from_user.id] = codes
    
    header = f"✅ <b>Generated {actual} {prefix} codes</b>\n\n"
    chunks, cur = [], header
    for c in codes:
        line = f"<code>{html.escape(c)}</code>\n"
        if len(cur) + len(line) > 3800:
            chunks.append(cur)
            cur = line
        else:
            cur += line
    if cur:
        chunks.append(cur)
    for ch in chunks:
        bot.send_message(m.chat.id, ch)
        
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("📋 Post to TG", callback_data="a:post"))
    
    bot.send_message(
        m.chat.id, 
        f"📦 Remaining available stock: <b>{available_stock()}</b>\n\n👉 <i>Tap below to format these codes for posting.</i>", 
        reply_markup=kb
    )

# ---------- /addstock ----------
@bot.message_handler(commands=["addstock"])
def cmd_addstock(m):
    if not is_admin(m.from_user.id):
        return bot.reply_to(m, "⛔ Admin only.")
    pending[m.from_user.id] = {"state": "waiting_stock"}
    bot.reply_to(
        m,
        "📦 Send me the bulk stock now.\n\n"
        "• Paste all configs in one message, OR\n"
        "• Upload a <code>.txt</code> file (e.g. <code>hit.txt</code>)\n\n"
        "Send /cancel to abort.",
    )

# ---------- stock input shared ----------
def _handle_stock_input(m, raw_text: str):
    configs = parse_stock(raw_text)
    if not configs:
        return bot.reply_to(
            m,
            "❌ No valid configs found.\n"
            "Format must be <b>user:pass</b>, <b>email:pass</b>, or <b>phone:pass</b>.",
        )
    added = add_configs(configs, m.from_user.id)
    total = available_stock()
    preview_lines = []
    for c in configs[:3]:
        clip = c if len(c) <= 110 else c[:110] + "…"
        preview_lines.append(f"<code>{html.escape(clip)}</code>")
    preview = "\n".join(preview_lines)
    bot.reply_to(
        m,
        f"✅ <b>Stock added</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📥 Parsed: <b>{len(configs)}</b> configs\n"
        f"✅ Inserted: <b>{added}</b>\n"
        f"📦 Available stock: <b>{total}</b>\n\n"
        f"<b>Preview (first 3):</b>\n{preview}\n\n"
        f"👉 Now run <code>/cd N</code> to generate codes.",
    )

@bot.message_handler(content_types=["document"])
def on_document(m):
    doc = m.document
    fname = (doc.file_name or "").lower()
    
    if fname.endswith((".txt", ".text", ".log")):
        if not is_admin(m.from_user.id):
            return bot.reply_to(m, "⛔ Admin only.")
        if doc.file_size and doc.file_size > 5 * 1024 * 1024:
            return bot.reply_to(m, "❌ File too large (max 5 MB).")
        try:
            file_info = bot.get_file(doc.file_id)
            data = bot.download_file(file_info.file_path)
            # Use utf-8-sig to automatically ignore any BOM character
            raw = data.decode("utf-8-sig", errors="ignore")
        except Exception as e:
            log.exception("download failed")
            return bot.reply_to(m, f"❌ Download failed: {e}")
        _handle_stock_input(m, raw)
        return
        
    if fname.endswith((".jpg", ".jpeg", ".png", ".webp")):
        if is_admin(m.from_user.id):
            return
        _handle_screenshot(m, doc.file_id, is_file=True)
        return
        
    bot.reply_to(m, "❌ Unsupported file type.")

# ---------- stats / codes / users ----------
def _send_stats(chat_id):
    conn = get_conn()
    try:
        avail   = conn.execute("SELECT COUNT(*) c FROM configs WHERE status IN ('available', 'assigned')").fetchone()["c"]
        claimed = conn.execute("SELECT COUNT(*) c FROM configs WHERE status='claimed'").fetchone()["c"]
        codes_t = conn.execute("SELECT COUNT(*) c FROM codes").fetchone()["c"]
        codes_u = conn.execute("SELECT COUNT(*) c FROM codes WHERE used=1").fetchone()["c"]
        users   = conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
    finally:
        conn.close()
    bot.send_message(
        chat_id,
        "📊 <b>Bot Stats</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"📦 Available Stock: <b>{avail}</b>\n"
        f"✅ Claimed Configs: <b>{claimed}</b>\n"
        f"🎲 Total Codes: <b>{codes_t}</b>\n"
        f"🔑 Used Codes: <b>{codes_u}</b>\n"
        f"👥 Users: <b>{users}</b>",
    )

def _send_recent_codes(chat_id):
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT code, used FROM codes ORDER BY created_at DESC LIMIT 30"
        ).fetchall()
    finally:
        conn.close()
    if not rows:
        return bot.send_message(chat_id, "No codes generated yet.")
    lines = ["📋 <b>Recent 30 Codes</b>\n"]
    for r in rows:
        mark = "✅" if r["used"] else "🟢"
        lines.append(f"{mark} <code>{html.escape(r['code'])}</code>")
    bot.send_message(chat_id, "\n".join(lines))

def _send_users(chat_id):
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT user_id, username, first_name FROM users ORDER BY joined_at DESC LIMIT 30"
        ).fetchall()
    finally:
        conn.close()
    if not rows:
        return bot.send_message(chat_id, "No users yet.")
    lines = ["👥 <b>Recent Users</b>\n"]
    for r in rows:
        handle = f"@{r['username']}" if r["username"] else "—"
        lines.append(f"• {html.escape(r['first_name'] or '')} (<code>{r['user_id']}</code>) {handle}")
    bot.send_message(chat_id, "\n".join(lines))

@bot.message_handler(commands=["stats"])
def cmd_stats(m):
    if not is_admin(m.from_user.id):
        return bot.reply_to(m, "⛔ Admin only.")
    _send_stats(m.chat.id)

@bot.message_handler(commands=["codes"])
def cmd_codes(m):
    if not is_admin(m.from_user.id):
        return bot.reply_to(m, "⛔ Admin only.")
    _send_recent_codes(m.chat.id)

@bot.message_handler(commands=["users"])
def cmd_users(m):
    if not is_admin(m.from_user.id):
        return bot.reply_to(m, "⛔ Admin only.")
    _send_users(m.chat.id)

# ---------- broadcast ----------
def do_broadcast(chat_id, text):
    conn = get_conn()
    try:
        rows = conn.execute("SELECT user_id FROM users").fetchall()
    finally:
        conn.close()
    ok = fail = 0
    for r in rows:
        try:
            bot.send_message(r["user_id"], text)
            ok += 1
        except Exception:
            try:
                bot.send_message(r["user_id"], text, parse_mode=None)
                ok += 1
            except Exception:
                fail += 1
        time.sleep(0.05)
    bot.send_message(chat_id, f"📢 Broadcast: <b>{ok}</b> delivered, <b>{fail}</b> failed.")

@bot.message_handler(commands=["broadcast"])
def cmd_broadcast(m):
    if not is_admin(m.from_user.id):
        return bot.reply_to(m, "⛔ Admin only.")
    parts = (m.text or "").split(None, 1)
    if len(parts) < 2:
        pending[m.from_user.id] = {"state": "waiting_broadcast"}
        return bot.reply_to(m, "📢 Send the broadcast message now.\n\nSend /cancel to abort.")
    do_broadcast(m.chat.id, parts[1])

# ---------- /reset ----------
@bot.message_handler(commands=["reset", "resetcode"])
def cmd_reset(m):
    if not is_admin(m.from_user.id):
        return bot.reply_to(m, "⛔ Admin only.")
    parts = (m.text or "").split(None, 1)
    if len(parts) < 2:
        return bot.reply_to(m, "Usage: <code>/reset SK-XXXXXXXX</code>")
    code = normalize_code(parts[1])
    conn = get_conn()
    try:
        cur = conn.cursor()
        row = cur.execute("SELECT config_id, redeemed_by FROM codes WHERE code=?", (code,)).fetchone()
        if not row:
            return bot.reply_to(m, "❌ Code not found.")
        cid = row["config_id"]
        uid = row["redeemed_by"]
        
        cur.execute("UPDATE codes SET used=0, redeemed_by=NULL, redeemed_at=NULL WHERE code=?", (code,))
        cur.execute(
            "UPDATE configs SET status='assigned', claimed_by=NULL, claimed_at=NULL WHERE id=? AND status='claimed'",
            (cid,),
        )
        if uid:
            cur.execute("UPDATE users SET total_redeems = MAX(0, COALESCE(total_redeems,1) - 1) WHERE user_id=?", (uid,))
            
        conn.commit()
    finally:
        conn.close()
    bot.reply_to(m, f"♻️ Reset <code>{html.escape(code)}</code>. Reusable now.")

# ---------- /delstock ----------
@bot.message_handler(commands=["delstock"])
def cmd_delstock(m):
    if not is_admin(m.from_user.id):
        return bot.reply_to(m, "⛔ Admin only.")
    pending[m.from_user.id] = {"state": "confirm_clearstock"}
    bot.reply_to(
        m,
        "⚠️ This deletes <b>ALL unused stock</b> and their unused codes.\nReply <code>yes</code> to confirm.",
    )

# ---------- state router ----------
@bot.message_handler(func=lambda m: m.from_user.id in pending and m.content_type == "text")
def state_handler(m):
    st = pending.get(m.from_user.id)
    if not st:
        return
    state = st.get("state")

    if state == "waiting_stock":
        pending.pop(m.from_user.id, None)
        _handle_stock_input(m, m.text or "")
        return

    if state == "waiting_broadcast":
        pending.pop(m.from_user.id, None)
        do_broadcast(m.chat.id, m.text or "")
        return

    if state == "waiting_redeem":
        pending.pop(m.from_user.id, None)
        register_user(m.from_user)
        _handle_redeem(m, m.text or "")
        return
        
    if state == "waiting_post_title":
        pending.pop(m.from_user.id, None)
        title_text = m.text.strip()
        
        formatted_title = f"💙 {title_text} 💙|By @SHAKIB2016"
        
        codes = admin_recent_codes.get(m.from_user.id, [])
        if not codes:
            return bot.reply_to(m, "❌ No recent codes found to post.")
            
        bot_info = bot.get_me()
        bot_username = f"@{bot_info.username}"
        
        code_lines = "\n".join(codes)
        
        full_text = (
            f"{formatted_title}\n\n"
            f"Redeem Codes ✅\n\n"
            f"{code_lines}\n\n"
            f"Redeem from this bot {bot_username} ✅"
        )
        
        safe_text = f"<pre>{html.escape(full_text)}</pre>"
        
        bot.send_message(
            m.chat.id,
            "📋 <b>Copy & Paste to Telegram:</b>\n\n" + safe_text,
            disable_web_page_preview=True
        )
        return

    if state == "confirm_clearstock":
        pending.pop(m.from_user.id, None)
        if (m.text or "").strip().lower() != "yes":
            return bot.reply_to(m, "❌ Cancelled.")
        conn = get_conn()
        try:
            with conn:
                conn.execute("DELETE FROM codes WHERE used=0")
                conn.execute("DELETE FROM configs WHERE status IN ('available', 'assigned')")
        finally:
            conn.close()
        bot.reply_to(m, "🗑 Cleared all unused stock and their codes.")
        return

# ---------- callbacks ----------
@bot.callback_query_handler(func=lambda c: True)
def on_cb(c):
    if not c.message:
        return
    data, uid = c.data or "", c.from_user.id
    chat = c.message.chat.id

    if data == "u:redeem":
        pending[uid] = {"state": "waiting_redeem"}
        bot.answer_callback_query(c.id)
        bot.send_message(chat, "🔑 Send me the code (e.g. <code>SK-ABCD1234</code>).")

    elif data == "u:stats":
        conn = get_conn()
        try:
            row = conn.execute(
                "SELECT total_redeems, joined_at FROM users WHERE user_id=?", (uid,)
            ).fetchone()
        finally:
            conn.close()
        bot.answer_callback_query(c.id)
        if row:
            bot.send_message(
                chat,
                f"📊 <b>Your Stats</b>\n\n"
                f"✅ Total redeems: <b>{row['total_redeems'] or 0}</b>\n"
                f"📅 Joined: {row['joined_at'] or '—'}",
            )

    elif data == "u:configs":
        conn = get_conn()
        try:
            rows = conn.execute(
                "SELECT content, claimed_at FROM configs WHERE claimed_by=? ORDER BY claimed_at DESC LIMIT 20",
                (uid,),
            ).fetchall()
        finally:
            conn.close()
        bot.answer_callback_query(c.id)
        if not rows:
            return bot.send_message(chat, "📥 You haven't redeemed anything yet.")
        for r in rows:
            safe = html.escape(r["content"])
            bot.send_message(
                chat,
                f"📥 <b>Your Redeem</b>\n⏱ {r['claimed_at']}\n\n<pre>{safe}</pre>",
            )

    elif data == "u:help":
        bot.answer_callback_query(c.id)
        bot.send_message(
            chat,
            "🔑 <b>How to redeem</b>\n\n"
            "1. Get a code from admin (e.g. <code>SK-A1B2C3D4</code>)\n"
            "2. Tap <b>Redeem Code</b> or send <code>/redeem CODE</code>\n"
            "3. Receive your config instantly.\n\n"
            "⚠️ Limit: 1 code per category (e.g. 1 SK, 1 EX).\n\n"
            f"🛠 DEVLOPER : {DEVELOPER}",
            disable_web_page_preview=True,
        )

    elif data == "a:addstock" and is_admin(uid):
        pending[uid] = {"state": "waiting_stock"}
        bot.answer_callback_query(c.id)
        bot.send_message(chat, "📦 Send the bulk stock now (paste text or upload .txt). /cancel to abort.")

    elif data == "a:gen" and is_admin(uid):
        bot.answer_callback_query(c.id)
        bot.send_message(chat, "🎲 Send <code>/cd N</code> for SK codes (e.g. /cd 10).\nOr <code>/cd EX 10</code> for different prefixes.")
        
    elif data == "a:post" and is_admin(uid):
        if uid not in admin_recent_codes or not admin_recent_codes[uid]:
            return bot.answer_callback_query(c.id, "No recent codes found. Generate new ones.", show_alert=True)
        pending[uid] = {"state": "waiting_post_title"}
        bot.answer_callback_query(c.id)
        bot.send_message(chat, "✍️ Send the title for the post (e.g. <code>62x ghoorilearning accounts</code>):\n\n<i>Emojis and credit will be added automatically.</i>")

    elif data == "a:stats" and is_admin(uid):
        bot.answer_callback_query(c.id)
        _send_stats(chat)

    elif data == "a:codes" and is_admin(uid):
        bot.answer_callback_query(c.id)
        _send_recent_codes(chat)

    elif data == "a:users" and is_admin(uid):
        bot.answer_callback_query(c.id)
        _send_users(chat)

    elif data == "a:broadcast" and is_admin(uid):
        pending[uid] = {"state": "waiting_broadcast"}
        bot.answer_callback_query(c.id)
        bot.send_message(chat, "📢 Send the broadcast message now. /cancel to abort.")

    elif data == "a:resetcode" and is_admin(uid):
        bot.answer_callback_query(c.id)
        bot.send_message(chat, "Send <code>/reset SK-XXXXXXXX</code> to make a code reusable.")

    elif data == "a:clearstock" and is_admin(uid):
        pending[uid] = {"state": "confirm_clearstock"}
        bot.answer_callback_query(c.id)
        bot.send_message(chat, "⚠️ Delete ALL unused stock and codes? Reply <code>yes</code> to confirm.")

    else:
        bot.answer_callback_query(c.id, "Not allowed.")

# ---------- health server + keepalive ----------
class _Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")
    def log_message(self, *a):
        pass

def start_health():
    srv = HTTPServer(("0.0.0.0", PORT), _Health)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log.info("Health server on :%d", PORT)

def keepalive_loop():
    while True:
        try:
            urllib.request.urlopen(KEEPALIVE_URL, timeout=10).read()
        except Exception:
            pass
        time.sleep(600)

# ---------- main ----------
def main():
    init_db()
    start_health()
    if KEEPALIVE_URL:
        threading.Thread(target=keepalive_loop, daemon=True).start()
        log.info("Self-ping every 10 min → %s", KEEPALIVE_URL)
    log.info("Bot polling started. Admins: %s", ADMIN_IDS)
    bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=25)

if __name__ == "__main__":
    main()
