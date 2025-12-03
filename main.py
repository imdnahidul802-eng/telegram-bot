"""
Follow & Earn Bot — v5.6 (PTB v13.15 style)
Features:
- UI: show only page names in list (compact). Click name or 'Follow' shows full details.
- On open: previous list messages are deleted to keep UI clean.
- On open -> details: instruction header shown (e.g., "Facebook পেজ ফলো করে প্রোফাইলের স্ক্রিনশট পাঠান")
- Submit proof flow: ask screenshot; smart verification unchanged
- Same-user can send same screenshot multiple times; but can earn only once per page
- /resetme (user) and /cleardb (admin)
- DB: users, pages, proofs, rewards, user_follows, admin_logs
- Keepalive endpoint for Replit
"""
import os
import re
import time
import json
import sqlite3
import hashlib
import tempfile
import logging
from datetime import datetime
from threading import Thread
from flask import Flask
from PIL import Image, ImageFilter, ImageOps
import pytesseract
from dotenv import load_dotenv

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ParseMode
from telegram.ext import Updater, CommandHandler, CallbackQueryHandler, MessageHandler, Filters, CallbackContext

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID") or 0)

DB_PATH = "bot.db"
WELCOME_BONUS = 5
REFERRAL_BONUS = 5
FOLLOW_REWARD = 10
FOLLOW_COST = 5

RATE_LIMIT_WINDOW = 60
USER_RATE_LIMIT = 8
PAGE_RATE_LIMIT = 12

# UI list page size
PAGE_LIST_SIZE = 5

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ---------- KEEP ALIVE ----------
app = Flask("")

@app.route("/")
def home():
    return "✅ Follow & Earn Bot v5.6 is live"

def keep_alive():
    Thread(target=lambda: app.run(host="0.0.0.0", port=5000), daemon=True).start()

# ---------- DATABASE ----------
def init_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    c = conn.cursor()
    c.execute("""CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY, username TEXT, points INTEGER DEFAULT 0, referred_by INTEGER, total_referrals INTEGER DEFAULT 0
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS pages (
        id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER, name TEXT, url TEXT, reward INTEGER, remaining INTEGER, active INTEGER DEFAULT 1, created_at INTEGER DEFAULT (strftime('%s','now'))
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS proofs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, page_id INTEGER, photo_id TEXT, status TEXT DEFAULT 'pending', image_hash TEXT, created_at INTEGER DEFAULT (strftime('%s','now'))
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS rewards (
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, page_id INTEGER, points INTEGER, reason TEXT, proof_id INTEGER, created_at INTEGER DEFAULT (strftime('%s','now'))
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS admin_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, event_type TEXT, details TEXT, created_at INTEGER DEFAULT (strftime('%s','now'))
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS user_follows (
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, page_id INTEGER, proof_id INTEGER, created_at INTEGER DEFAULT (strftime('%s','now'))
    )""")
    conn.commit()
    conn.close()

def get_conn():
    return sqlite3.connect(DB_PATH, check_same_thread=False)

def log_admin(event_type, details):
    try:
        conn = get_conn(); c = conn.cursor()
        c.execute("INSERT INTO admin_logs (event_type, details) VALUES (?,?)", (event_type, json.dumps(details, ensure_ascii=False)))
        conn.commit(); conn.close()
    except Exception:
        logger.exception("admin log failed")

# ---------- OCR & VERIFY HELPERS ----------
def sha256_of_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()

def ocr_text_from_path(path):
    try:
        img = Image.open(path)
        img = ImageOps.grayscale(img).filter(ImageFilter.SHARPEN)
        txt = pytesseract.image_to_string(img)
        return (txt or "").lower()
    except Exception:
        logger.exception("ocr whole error")
        return ""

def remove_stats_patterns(text):
    # remove follower/following numeric stats like '12K Followers', '10 following', '12,345 followers'
    return re.sub(r'\d[\d,\,\.kKmM]*\s*(followers|followers\.|following|following\.)', '', text, flags=re.IGNORECASE)

def normalize(text):
    return re.sub(r'[^\w\s]', ' ', (text or "").lower()).strip()

def smart_verify_image(path, expected_page_name=None):
    """
    Returns (decision, reason, confidence)
    decision in {'approve','reject','pending'}
    Behavior: same heuristic as v5.4/v5.5
    """
    try:
        full_txt = ocr_text_from_path(path)
        if not full_txt or full_txt.strip() == "":
            return 'pending', 'ocr_empty', 0.2

        cleaned = remove_stats_patterns(full_txt)
        cleaned_norm = normalize(cleaned)

        # check page name fuzzy presence
        if expected_page_name:
            expected_norm = normalize(expected_page_name)
            if expected_norm not in cleaned_norm:
                tokens = [t for t in expected_norm.split() if len(t) > 2]
                if tokens and all(tok in cleaned_norm for tok in tokens):
                    name_ok = True
                else:
                    name_ok = False
            else:
                name_ok = True
        else:
            name_ok = True

        if not name_ok:
            return 'reject', 'page_name_mismatch', 0.05

        if any(p in cleaned for p in ["you are following", "you followed", "আপনি ফলো করছেন", "আপনি ফলো করেছেন"]):
            return 'approve', 'explicit_phrase', 0.95

        if re.search(r'\bfollowing\b', cleaned, flags=re.IGNORECASE):
            return 'approve', 'following_keyword', 0.85

        if re.search(r'\bfollow\b', cleaned, flags=re.IGNORECASE):
            return 'reject', 'follow_button_present', 0.6

        return 'pending', 'unclear_text', 0.35

    except Exception:
        logger.exception("smart verify failed")
        return 'pending', 'verify_exception', 0.2

# ---------- RATE LIMIT ----------
user_submissions = {}
page_submissions = {}
def is_rate_limited(user_id, page_id):
    now = time.time()
    arr = user_submissions.get(user_id, [])
    arr = [t for t in arr if t > now - RATE_LIMIT_WINDOW]
    if len(arr) >= USER_RATE_LIMIT:
        user_submissions[user_id] = arr
        return True, "user"
    arr.append(now); user_submissions[user_id] = arr
    parr = page_submissions.get(page_id, [])
    parr = [t for t in parr if t > now - RATE_LIMIT_WINDOW]
    if len(parr) >= PAGE_RATE_LIMIT:
        page_submissions[page_id] = parr
        return True, "page"
    parr.append(now); page_submissions[page_id] = parr
    return False, None

# ---------- UI helpers ----------
BACK_BTN = InlineKeyboardMarkup([[InlineKeyboardButton("🏠 মেনুতে ফিরে যান", callback_data="main_menu")]])

def main_menu_markup():
    kb = [
        [InlineKeyboardButton("🪙 পয়েন্ট বাড়াও", callback_data="earn")],
        [InlineKeyboardButton("➕ ফলোয়ার বাড়াও", callback_data="boost")],
        [InlineKeyboardButton("👤 প্রোফাইল", callback_data="profile")],
        [InlineKeyboardButton("👥 রেফার করুন", callback_data="refer")],
        [InlineKeyboardButton("💬 সহায়তা", callback_data="help")]
    ]
    return InlineKeyboardMarkup(kb)

# Helper to clear any page-list messages sent earlier for this user
def clear_user_page_messages(context: CallbackContext, uid: int):
    msgs = context.user_data.get('open_msgs', [])
    if not msgs:
        return
    for chat_id, msg_id in msgs:
        try:
            context.bot.delete_message(chat_id=chat_id, message_id=msg_id)
        except Exception:
            pass
    context.user_data['open_msgs'] = []

# ---------- HANDLERS ----------
def start(update, context: CallbackContext):
    user = update.effective_user
    conn = get_conn(); c = conn.cursor()
    c.execute("SELECT user_id, referred_by FROM users WHERE user_id=?", (user.id,))
    existing = c.fetchone()
    if not existing:
        # referral handling
        referrer_id = None
        if context.args:
            try:
                referrer_id = int(context.args[0])
                c.execute("SELECT user_id FROM users WHERE user_id=?", (referrer_id,))
                if not c.fetchone():
                    referrer_id = None
            except:
                referrer_id = None
        c.execute("INSERT INTO users (user_id, username, points, referred_by) VALUES (?,?,?,?)", (user.id, user.username or "", WELCOME_BONUS, referrer_id))
        conn.commit()
        if referrer_id:
            c.execute("UPDATE users SET points = points + ?, total_referrals = total_referrals + 1 WHERE user_id=?", (REFERRAL_BONUS, referrer_id))
            conn.commit()
            try:
                context.bot.send_message(chat_id=referrer_id, text=f"🎉 নতুন রেফারেল! আপনি {REFERRAL_BONUS} পয়েন্ট পেয়েছেন!")
            except:
                pass
        log_admin("user_registered", {"user_id": user.id, "username": user.username, "referred_by": referrer_id})
    conn.close()
    update.message.reply_text("🏠 বট এ স্বাগতম!", reply_markup=None)
    context.bot.send_message(chat_id=user.id, text="🏠 মূল মেনু — নিচ থেকে বেছে নিন:", reply_markup=main_menu_markup(), parse_mode=ParseMode.HTML)

def callback_menu(update, context: CallbackContext):
    query = update.callback_query
    try:
        query.answer()
    except:
        pass  # Non-blocking answer, ignore timeout errors
    uid = query.from_user.id
    data = query.data
    conn = get_conn(); c = conn.cursor()

    if data == "profile":
        c.execute("SELECT points FROM users WHERE user_id=?", (uid,))
        row = c.fetchone(); pts = row[0] if row else 0
        text = f"👤 আপনার প্রোফাইল\n\n💰 ব্যালেন্স: {pts} পয়েন্ট\n\n"
        c.execute("SELECT id, name, url, reward, remaining FROM pages WHERE owner_id=?", (uid,))
        pages = c.fetchall()
        if not pages:
            text += "📄 আপনি কোনো পেজ যোগ করেননি।"
        else:
            for pid, name, url, reward, rem in pages:
                c.execute("SELECT COUNT(*) FROM proofs WHERE page_id=? AND status='approved'", (pid,))
                completed = c.fetchone()[0]
                c.execute("SELECT COUNT(*) FROM proofs WHERE page_id=? AND status='pending'", (pid,))
                pending = c.fetchone()[0]
                text += f"📄 {name}\n🔗 {url}\n✅ সম্পন্ন: {completed}  |  ⏳ পেন্ডিং: {pending}  |  অবশিষ্ট: {rem}\n\n"
        query.edit_message_text(text, reply_markup=BACK_BTN)
        conn.close(); return

    if data == "help":
        query.edit_message_text("ℹ️ সাহায্য:\n• 'পয়েন্ট বাড়াও' → পেজ লিস্ট পাবে\n• 'ফলোয়ার বাড়াও' → তোমার পেজ যুক্ত করো", reply_markup=BACK_BTN)
        conn.close(); return

    if data == "refer":
        c.execute("SELECT total_referrals FROM users WHERE user_id=?", (uid,))
        row = c.fetchone()
        total_refs = row[0] if row and row[0] else 0
        bot_username = context.bot.get_me().username
        ref_link = f"https://t.me/{bot_username}?start={uid}"
        text = f"👥 রেফারেল সিস্টেম\n\nআপনার রেফারেল লিংক:\n{ref_link}\n\n🎁 প্রতি রেফারেলে {REFERRAL_BONUS} পয়েন্ট\n✅ মোট সফল রেফারেল: {total_refs}\n\nবন্ধুদের সাথে এই লিংক শেয়ার করুন!"
        query.edit_message_text(text, reply_markup=BACK_BTN)
        conn.close(); return

    if data == "boost":
        context.user_data.clear()
        context.user_data['step'] = 'page_name'
        query.edit_message_text("📝 আপনার পেজের নাম লিখুন:", reply_markup=BACK_BTN)
        conn.close(); return

    if data == "earn":
        # show paginated active pages (compact) - page index 0
        clear_user_page_messages(context, uid)
        c.execute("SELECT id, name, url, reward, remaining FROM pages WHERE active=1 AND remaining>0 AND owner_id!=?", (uid,))
        rows = c.fetchall()
        choices = []
        for pid, name, url, reward, rem in rows:
            c.execute("SELECT COUNT(*) FROM user_follows WHERE user_id=? AND page_id=?", (uid, pid))
            if c.fetchone()[0] == 0:
                choices.append((pid, name, url, reward, rem))
        if not choices:
            query.edit_message_text("❌ এখন কোনো পেজ নেই — পরে চেষ্টা করুন।", reply_markup=BACK_BTN)
            conn.close(); return

        # pagination: send first PAGE_LIST_SIZE as individual messages (compact). Only show name + two buttons.
        to_send = choices[:PAGE_LIST_SIZE]
        context.user_data['open_msgs'] = []
        for i, (pid, name, url, reward, rem) in enumerate(to_send, start=1):
            kb = [
                [InlineKeyboardButton("📸 ফলো করুন", callback_data=f"open_{pid}"),
                 InlineKeyboardButton("🏠 মেনু", callback_data="main_menu")]
            ]
            sent = context.bot.send_message(chat_id=uid, text=f"{i}. {name}", reply_markup=InlineKeyboardMarkup(kb))
            msgs = context.user_data.get('open_msgs', [])
            msgs.append((sent.chat_id, sent.message_id))
            context.user_data['open_msgs'] = msgs

        # if more pages exist, add "More" navigation
        if len(choices) > PAGE_LIST_SIZE:
            nav_kb = [[InlineKeyboardButton("➡️ আরও দেখাও", callback_data=f"page_next_1")],
                      [InlineKeyboardButton("🏠 মেনু", callback_data="main_menu")]]
            sent_nav = context.bot.send_message(chat_id=uid, text=f"📃 আরো পেজ আছে — '➡️ আরও দেখাও' চাপুন", reply_markup=InlineKeyboardMarkup(nav_kb))
            msgs = context.user_data.get('open_msgs', [])
            msgs.append((sent_nav.chat_id, sent_nav.message_id))
            context.user_data['open_msgs'] = msgs

        query.edit_message_text("📋 পেজগুলো দেখানো হয়েছে — পেজ নাম বা 'ফলো করুন' চাপুন।", reply_markup=BACK_BTN)
        conn.close(); return

    if data.startswith("page_next_") or data.startswith("page_prev_"):
        # handle pagination index
        parts = data.split("_")
        try:
            idx = int(parts[-1])
        except:
            idx = 0
        clear_user_page_messages(context, uid)
        c.execute("SELECT id, name, url, reward, remaining FROM pages WHERE active=1 AND remaining>0 AND owner_id!=?", (uid,))
        rows = c.fetchall()
        choices = []
        for pid, name, url, reward, rem in rows:
            c.execute("SELECT COUNT(*) FROM user_follows WHERE user_id=? AND page_id=?", (uid, pid))
            if c.fetchone()[0] == 0:
                choices.append((pid, name, url, reward, rem))
        total = len(choices)
        start = idx * PAGE_LIST_SIZE
        to_send = choices[start:start+PAGE_LIST_SIZE]
        context.user_data['open_msgs'] = []
        for i, (pid, name, url, reward, rem) in enumerate(to_send, start=start+1):
            kb = [
                [InlineKeyboardButton("📸 ফলো করুন", callback_data=f"open_{pid}"),
                 InlineKeyboardButton("🏠 মেনু", callback_data="main_menu")]
            ]
            sent = context.bot.send_message(chat_id=uid, text=f"{i}. {name}", reply_markup=InlineKeyboardMarkup(kb))
            msgs = context.user_data.get('open_msgs', [])
            msgs.append((sent.chat_id, sent.message_id))
            context.user_data['open_msgs'] = msgs
        # nav
        nav_rows = []
        if start + PAGE_LIST_SIZE < total:
            nav_rows.append(InlineKeyboardButton("➡️ আরও দেখাও", callback_data=f"page_next_{idx+1}"))
        if idx > 0:
            nav_rows.append(InlineKeyboardButton("⬅️ ফিরুন", callback_data=f"page_prev_{idx-1}"))
        nav_kb = [nav_rows] if nav_rows else []
        nav_kb.append([InlineKeyboardButton("🏠 মেনু", callback_data="main_menu")])
        sent_nav = context.bot.send_message(chat_id=uid, text=f"📃 পেজ পেজ {idx+1}", reply_markup=InlineKeyboardMarkup(nav_kb))
        msgs = context.user_data.get('open_msgs', [])
        msgs.append((sent_nav.chat_id, sent_nav.message_id))
        context.user_data['open_msgs'] = msgs
        query.edit_message_text("📋 পেজগুলো দেখানো হয়েছে — পেজ নাম বা 'ফলো করুন' চাপুন।", reply_markup=BACK_BTN)
        conn.close(); return

    if data == "main_menu":
        clear_user_page_messages(context, uid)
        try:
            query.edit_message_text("🏠 প্রধান মেনুতে ফিরলেন।", reply_markup=None)
        except:
            pass
        context.bot.send_message(chat_id=uid, text="🏠 মূল মেনু — নিচ থেকে বেছে নিন:", reply_markup=main_menu_markup(), parse_mode=ParseMode.HTML)
        conn.close(); return

    conn.close()

def open_page_cb(update, context: CallbackContext):
    # When user clicks the compact page name or 'ফলো করুন' (open_{pid})
    q = update.callback_query; q.answer()
    uid = q.from_user.id
    data = q.data
    if not data.startswith("open_"):
        q.edit_message_text("Invalid action", reply_markup=BACK_BTN); return
    pid = int(data.split("_",1)[1])

    # delete any existing page-list messages for this user
    clear_user_page_messages(context, uid)

    # fetch page details and send detailed view
    conn = get_conn(); c = conn.cursor()
    c.execute("SELECT name, url, reward, remaining FROM pages WHERE id=?", (pid,))
    row = c.fetchone()
    if not row:
        conn.close()
        try: q.edit_message_text("❌ পেজ পাওয়া যায়নি।", reply_markup=BACK_BTN)
        except: pass
        return
    name, url, reward, rem = row

    # build detailed message
    header = "📢 Facebook পেজ ফলো করে প্রোফাইলের স্ক্রিনশট পাঠান।"
    details = f"\n\n🔗 {name}\n🌐 {url}\n\n🎁 প্রতি ফলোতে {reward} পয়েন্ট\n🔢 অবশিষ্ট: {rem}"
    kb = [
        [InlineKeyboardButton("📸 প্রমাণ পাঠান", callback_data=f"submit_{pid}")],
        [InlineKeyboardButton("🏠 মেনু", callback_data="main_menu")]
    ]
    try:
        q.edit_message_text(header + details, reply_markup=InlineKeyboardMarkup(kb))
    except Exception:
        # if edit fails (message gone), just send new
        context.bot.send_message(chat_id=uid, text=header + details, reply_markup=InlineKeyboardMarkup(kb))
    conn.close()

def submit_proof_cb(update, context: CallbackContext):
    # When user clicks "প্রমাণ পাঠান" (submit_{pid})
    q = update.callback_query; q.answer()
    uid = q.from_user.id
    data = q.data
    if not data.startswith("submit_"):
        q.edit_message_text("Invalid action", reply_markup=BACK_BTN); return
    pid = int(data.split("_",1)[1])

    # clear page list messages for tidiness
    clear_user_page_messages(context, uid)

    # set pending pid and prompt user to send screenshot
    context.user_data['pending_pid'] = pid
    context.user_data['step'] = 'await_screenshot'
    try:
        q.edit_message_text("📸 অনুগ্রহ করে ফলো করা প্রোফাইল (প্রোফাইল+বোতন অংশ) এর স্ক্রিনশট পাঠান 📸", reply_markup=BACK_BTN)
    except Exception:
        context.bot.send_message(chat_id=uid, text="📸 অনুগ্রহ করে ফলো করা প্রোফাইল (প্রোফাইল+বোতন অংশ) এর স্ক্রিনশট পাঠান 📸", reply_markup=BACK_BTN)

def text_message(update, context: CallbackContext):
    uid = update.effective_user.id
    text = (update.message.text or "").strip()
    conn = get_conn(); c = conn.cursor()

    # page add flow
    step = context.user_data.get('step')
    if step == 'page_name':
        context.user_data['page_name'] = text
        context.user_data['step'] = 'page_link'
        update.message.reply_text("🔗 এখন আপনার পেজের লিংক দিন:", reply_markup=BACK_BTN)
        conn.close(); return
    if step == 'page_link':
        context.user_data['page_link'] = text
        context.user_data['step'] = 'page_count'
        update.message.reply_text("👥 কয়জন ফলোয়ার চান? (সংখ্যায় লিখুন)", reply_markup=BACK_BTN)
        conn.close(); return
    if step == 'page_count':
        try:
            cnt = int(re.sub(r'\D','', text))
        except:
            update.message.reply_text("❌ কেবল সংখ্যা লিখুন।", reply_markup=BACK_BTN)
            conn.close(); return
        owner = uid
        page_name = context.user_data.get('page_name')
        page_link = context.user_data.get('page_link')
        # ensure user exists
        c.execute("SELECT points FROM users WHERE user_id=?", (owner,))
        row = c.fetchone()
        if not row:
            c.execute("INSERT OR IGNORE INTO users (user_id, username, points) VALUES (?,?,?)", (owner, update.effective_user.username or "", 0))
            conn.commit(); c.execute("SELECT points FROM users WHERE user_id=?", (owner,)); row = c.fetchone()
        points = row[0]
        need = cnt * FOLLOW_COST
        if points < need:
            update.message.reply_text(f"❌ পর্যাপ্ত পয়েন্ট নেই ({points}/{need})", reply_markup=BACK_BTN)
            conn.close(); return
        c.execute("INSERT INTO pages (owner_id, name, url, reward, remaining) VALUES (?,?,?,?,?)", (owner, page_name, page_link, FOLLOW_REWARD, cnt))
        page_id = c.lastrowid
        c.execute("UPDATE users SET points=points-? WHERE user_id=?", (need, owner))
        conn.commit()
        log_admin("page_created", {"owner": owner, "page_id": page_id, "name": page_name, "link": page_link, "count": cnt})
        context.user_data.clear()
        update.message.reply_text(f"✅ পেজ যুক্ত হয়েছে! (ID: {page_id})\nপেমেন্ট কাটা হয়েছে: {need} পয়েন্ট", reply_markup=BACK_BTN)
        conn.close(); return

    # commands: /resetme and /cleardb (admin)
    if text.startswith("/resetme"):
        # delete user's pages, proofs, rewards, user_follows and reset points
        try:
            # ensure user exists
            c.execute("SELECT user_id FROM users WHERE user_id=?", (uid,))
            if not c.fetchone():
                update.message.reply_text("❌ আপনি বট ব্যবহার করেননি।", reply_markup=BACK_BTN)
                conn.close(); return
            # delete pages owned by user
            c.execute("SELECT id FROM pages WHERE owner_id=?", (uid,))
            owned = [r[0] for r in c.fetchall()]
            if owned:
                for pid in owned:
                    c.execute("DELETE FROM proofs WHERE page_id=?", (pid,))
                    c.execute("DELETE FROM rewards WHERE page_id=?", (pid,))
                    c.execute("DELETE FROM user_follows WHERE page_id=?", (pid,))
                c.execute("DELETE FROM pages WHERE owner_id=?", (uid,))
            # delete user's proofs, rewards, user_follows
            c.execute("DELETE FROM proofs WHERE user_id=?", (uid,))
            c.execute("DELETE FROM rewards WHERE user_id=?", (uid,))
            c.execute("DELETE FROM user_follows WHERE user_id=?", (uid,))
            # reset points
            c.execute("UPDATE users SET points=0 WHERE user_id=?", (uid,))
            conn.commit()
            log_admin("user_reset", {"user_id": uid})
            update.message.reply_text("✅ আপনার ডাটা মুছে ফেলা হয়েছে (পয়েন্টস, পেজ, প্রুফ, রিওয়ার্ড)।", reply_markup=BACK_BTN)
        except Exception:
            logger.exception("resetme failed")
            conn.rollback()
            update.message.reply_text("❌ ডাটা মুছে ফেলার সময়ে সমস্যা হয়েছে।", reply_markup=BACK_BTN)
        finally:
            conn.close()
        return

    if text.startswith("/cleardb"):
        # admin-only dangerous wipe
        if update.effective_user.id != ADMIN_ID:
            update.message.reply_text("❌ Unauthorized", reply_markup=BACK_BTN); conn.close(); return
        try:
            c.execute("DELETE FROM pages")
            c.execute("DELETE FROM proofs")
            c.execute("DELETE FROM rewards")
            c.execute("DELETE FROM user_follows")
            c.execute("DELETE FROM admin_logs")
            conn.commit()
            log_admin("cleardb", {"admin": update.effective_user.id})
            update.message.reply_text("✅ ডাটাবেস টেবিল (pages/proofs/rewards/user_follows/admin_logs) মুছে ফেলা হয়েছে।", reply_markup=BACK_BTN)
        except Exception:
            logger.exception("cleardb failed")
            conn.rollback()
            update.message.reply_text("❌ DB wipe failed", reply_markup=BACK_BTN)
        finally:
            conn.close()
        return

    # default reply
    update.message.reply_text("⚠️ বোঝা যায়নি — মেনুতে যেতে /start লিখুন বা নিচের বাটন ব্যবহার করুন.", reply_markup=BACK_BTN)
    conn.close()

def photo_message(update, context: CallbackContext):
    user = update.effective_user
    uid = user.id
    pid = context.user_data.get('pending_pid')
    if not pid:
        update.message.reply_text("❗ আগে 'প্রমাণ পাঠান' চাপুন এবং পেজ নির্বাচন করো।", reply_markup=BACK_BTN)
        return

    limited, which = is_rate_limited(uid, pid)
    if limited:
        if which == "user":
            update.message.reply_text("⚠️ আপনি খুব দ্রুত অনেক প্রুফ পাঠাচ্ছেন — পরে চেষ্টা করুন।", reply_markup=BACK_BTN)
        else:
            update.message.reply_text("⚠️ এই পেজে অনেকে সাবমিট করছেন — পরে চেষ্টা করুন।", reply_markup=BACK_BTN)
        return

    photo = update.message.photo[-1]
    file = context.bot.get_file(photo.file_id)
    tmp = tempfile.gettempdir()
    path = os.path.join(tmp, f"proof_{uid}_{pid}_{int(time.time())}.jpg")
    try:
        file.download(path)
    except Exception:
        logger.exception("file download failed")
        update.message.reply_text("❌ ফাইল ডাউনলোডে সমস্যা হয়েছে।", reply_markup=BACK_BTN)
        return

    # compute hash (we log but do not block duplicate per-user anymore)
    try:
        h = sha256_of_file(path)
    except Exception:
        h = None

    conn = get_conn(); c = conn.cursor()

    # fetch page
    c.execute("SELECT owner_id, name, url, reward, remaining FROM pages WHERE id=?", (pid,))
    page = c.fetchone()
    if not page:
        conn.close()
        try:
            os.remove(path)
        except:
            pass
        update.message.reply_text("❌ পেজ পাওয়া যায়নি।", reply_markup=BACK_BTN)
        return
    owner, page_name, url, reward, rem = page

    # owner cannot earn on own page
    if owner == uid:
        conn.close()
        try:
            os.remove(path)
        except:
            pass
        log_admin("self_follow_attempt", {"user": uid, "page": pid})
        update.message.reply_text("🚫 আপনি নিজের পেজ দিয়ে পয়েন্ট নিতে পারবেন না!", reply_markup=BACK_BTN)
        return

    # prevent user earning twice for same page (this prevents repeating earning)
    c.execute("SELECT COUNT(*) FROM user_follows WHERE user_id=? AND page_id=?", (uid, pid))
    if c.fetchone()[0] > 0:
        conn.close()
        try:
            os.remove(path)
        except:
            pass
        update.message.reply_text("⚠️ আপনি ইতিমধ্যে এই পেজে পয়েন্ট পেয়েছেন।", reply_markup=BACK_BTN)
        return

    # perform smart verification (with expected page name)
    decision, reason, confidence = smart_verify_image(path, expected_page_name=page_name)
    log_admin("proof_submitted", {"user_id": uid, "page_id": pid, "hash": h, "decision_hint": reason, "confidence": confidence})

    if decision == 'approve':
        try:
            c.execute("INSERT INTO proofs (user_id, page_id, photo_id, status, image_hash) VALUES (?,?,?,?,?)", (uid, pid, photo.file_id, 'approved', h))
            proof_id = c.lastrowid
            c.execute("UPDATE users SET points=points+? WHERE user_id=?", (FOLLOW_REWARD, uid))
            new_rem = max(0, rem-1); active = 1 if new_rem>0 else 0
            c.execute("UPDATE pages SET remaining=?, active=? WHERE id=?", (new_rem, active, pid))
            c.execute("INSERT INTO rewards (user_id, page_id, points, reason, proof_id) VALUES (?,?,?,?,?)", (uid, pid, FOLLOW_REWARD, 'auto_approved', proof_id))
            c.execute("INSERT INTO user_follows (user_id, page_id, proof_id) VALUES (?,?,?)", (uid, pid, proof_id))
            conn.commit()
            log_admin("proof_auto_approved", {"user_id": uid, "page_id": pid, "proof_id": proof_id, "confidence": confidence})
            try: update.message.reply_text(f"✅ যাচাই সফল — আপনি {FOLLOW_REWARD} পয়েন্ট পেয়েছেন!", reply_markup=BACK_BTN)
            except: pass
        except Exception:
            logger.exception("db error approve")
            conn.rollback()
            update.message.reply_text("❌ সার্ভার ত্রুটি — পরে চেষ্টা করুন।", reply_markup=BACK_BTN)
        finally:
            conn.close()
            try:
                os.remove(path)
            except:
                pass
        return

    if decision == 'reject':
        try:
            c.execute("INSERT INTO proofs (user_id, page_id, photo_id, status, image_hash) VALUES (?,?,?,?,?)", (uid, pid, photo.file_id, 'rejected', h))
            conn.commit()
            log_admin("proof_rejected", {"user_id": uid, "page_id": pid, "reason": reason, "confidence": confidence})
            update.message.reply_text("❌ যাচাই হয়নি — পেজ নাম মিলছে না বা আপনি এখনও ফলো করেননি। সঠিক স্ক্রিনশট পাঠান।", reply_markup=BACK_BTN)
        except Exception:
            logger.exception("db error reject")
            conn.rollback()
            update.message.reply_text("❌ সার্ভার ত্রুটি — পরে চেষ্টা করো।", reply_markup=BACK_BTN)
        finally:
            conn.close()
            try:
                os.remove(path)
            except:
                pass
        return

    # pending -> forward to admin
    try:
        c.execute("INSERT INTO proofs (user_id, page_id, photo_id, status, image_hash) VALUES (?,?,?,?,?)", (uid, pid, photo.file_id, 'pending', h))
        proof_id = c.lastrowid; conn.commit()
        log_admin("proof_pending", {"user_id": uid, "page_id": pid, "proof_id": proof_id, "reason": reason, "confidence": confidence})
    except Exception:
        logger.exception("db error pending")
        conn.rollback(); conn.close()
        try: os.remove(path)
        except: pass
        update.message.reply_text("❌ সার্ভার ত্রুটি — পরে চেষ্টা করো।", reply_markup=BACK_BTN)
        return

    if ADMIN_ID:
        kb = [
            [InlineKeyboardButton("✅ Approve", callback_data=f"admin_approve_{proof_id}"),
             InlineKeyboardButton("❌ Reject", callback_data=f"admin_reject_{proof_id}")],
            [InlineKeyboardButton("🏠 মেনু", callback_data="main_menu")]
        ]
        caption = (f"🕵️♂️ Proof pending\nUser: {uid}\nPage ID: {pid}\nProof ID: {proof_id}\n"
                   f"Name match hint: {reason}\nConfidence: {confidence:.2f}")
        try:
            context.bot.send_photo(chat_id=ADMIN_ID, photo=photo.file_id, caption=caption, reply_markup=InlineKeyboardMarkup(kb))
        except Exception:
            logger.exception("forward to admin failed")
    conn.close()
    update.message.reply_text("🕵️♂️ যাচাই অসম্পূর্ণ — অ্যাডমিন যাচাই করবেন।", reply_markup=BACK_BTN)
    try: os.remove(path)
    except: pass

def admin_callback(update, context: CallbackContext):
    q = update.callback_query; q.answer()
    if q.from_user.id != ADMIN_ID:
        q.answer("❌ Unauthorized", show_alert=True); return
    parts = q.data.split("_")
    if len(parts) < 3:
        q.answer("❌ Invalid", show_alert=True); return
    action = parts[1]; proof_id = int(parts[2])
    conn = get_conn(); c = conn.cursor()
    c.execute("SELECT user_id, page_id, status FROM proofs WHERE id=?", (proof_id,))
    pr = c.fetchone()
    if not pr:
        conn.close(); q.edit_message_caption(caption="❌ Proof not found"); return
    uid, pid, status = pr
    if status != 'pending':
        conn.close(); q.edit_message_caption(caption=f"⚠️ Already {status}"); return
    c.execute("SELECT owner_id, name, url, reward, remaining FROM pages WHERE id=?", (pid,))
    page = c.fetchone()
    if not page:
        conn.close(); q.edit_message_caption(caption="❌ Page not found"); return
    owner, name, url, reward, rem = page

    if action == "approve":
        try:
            c.execute("UPDATE proofs SET status='approved' WHERE id=?", (proof_id,))
            c.execute("UPDATE users SET points=points+? WHERE user_id=?", (FOLLOW_REWARD, uid))
            new_rem = max(0, rem-1); active = 1 if new_rem>0 else 0
            c.execute("UPDATE pages SET remaining=?, active=? WHERE id=?", (new_rem, active, pid))
            c.execute("INSERT INTO rewards (user_id, page_id, points, reason, proof_id) VALUES (?,?,?,?,?)", (uid, pid, FOLLOW_REWARD, 'admin_approved', proof_id))
            c.execute("INSERT INTO user_follows (user_id, page_id, proof_id) VALUES (?,?,?)", (uid, pid, proof_id))
            conn.commit()
            log_admin("proof_admin_approved", {"admin": q.from_user.id, "proof_id": proof_id, "user_id": uid, "page_id": pid})
            q.edit_message_caption(caption=f"✅ APPROVED\nUser {uid} got {FOLLOW_REWARD} points")
            try: context.bot.send_message(chat_id=uid, text=f"✅ আপনার প্রমাণ অনুমোদিত হয়েছে! {FOLLOW_REWARD} পয়েন্ট পেয়েছেন।")
            except: pass
        except Exception:
            logger.exception("admin approve db error")
            conn.rollback(); conn.close()
            q.answer("❌ DB error", show_alert=True)
    elif action == "reject":
        try:
            c.execute("UPDATE proofs SET status='rejected' WHERE id=?", (proof_id,))
            conn.commit()
            log_admin("proof_admin_rejected", {"admin": q.from_user.id, "proof_id": proof_id, "user_id": uid, "page_id": pid})
            conn.close()
            q.edit_message_caption(caption=f"❌ REJECTED\nUser {uid}")
            try: context.bot.send_message(chat_id=uid, text="❌ আপনার প্রমাণ প্রত্যাখ্যাত হয়েছে। সঠিক স্ক্রিনশট পাঠান।")
            except: pass
        except Exception:
            logger.exception("admin reject db error")
            conn.rollback(); conn.close()
            q.answer("❌ DB error", show_alert=True)
    else:
        conn.close(); q.answer("❌ Unknown action", show_alert=True)

def adminlog_cmd(update, context):
    if update.effective_user.id != ADMIN_ID:
        update.message.reply_text("❌ Unauthorized"); return
    conn = get_conn(); c = conn.cursor()
    n = 20
    if context.args:
        try: n = int(context.args[0])
        except: pass
    c.execute("SELECT event_type, details, created_at FROM admin_logs ORDER BY created_at DESC LIMIT ?", (n,))
    rows = c.fetchall(); conn.close()
    if not rows:
        update.message.reply_text("No logs found."); return
    text = ""
    for et, details, ts in rows:
        tstr = datetime.utcfromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
        text += f"[{tstr}] {et} — {details}\n\n"
    for chunk in [text[i:i+3900] for i in range(0, len(text), 3900)]:
        update.message.reply_text(chunk)

def adminstats_cmd(update, context):
    if update.effective_user.id != ADMIN_ID:
        update.message.reply_text("❌ Unauthorized"); return
    conn = get_conn(); c = conn.cursor()
    c.execute("SELECT COUNT(*) FROM users"); users = c.fetchone()[0]
    c.execute("SELECT COUNT(*) FROM pages"); pages = c.fetchone()[0]
    c.execute("SELECT COUNT(*) FROM proofs WHERE status='pending'"); pending = c.fetchone()[0]
    c.execute("SELECT SUM(points) FROM rewards"); total_payout = c.fetchone()[0] or 0
    conn.close()
    update.message.reply_text(f"📊 Stats:\nUsers: {users}\nPages: {pages}\nPending proofs: {pending}\nTotal payout: {total_payout} points")

# ---------- ERROR HANDLER ----------
def error_handler(update, context):
    """Handle errors to prevent bot crashes"""
    try:
        raise context.error
    except Exception as e:
        print(f"⚠️ Error handled: {type(e).__name__}")

# ---------- STARTUP ----------
def main():
    if not BOT_TOKEN:
        print("❌ BOT_TOKEN সেট করুন।")
        return
    print("🔄 Initializing database and keepalive...")
    init_db()
    keep_alive()
    print("🤖 Starting Telegram bot...")

    # Create request with increased timeout
    from telegram.utils.request import Request
    request = Request(con_pool_size=8, connect_timeout=10.0, read_timeout=15.0)
    updater = Updater(BOT_TOKEN, use_context=True, request_kwargs={'read_timeout': 15, 'connect_timeout': 10})
    dp = updater.dispatcher

    # Add error handler
    dp.add_error_handler(error_handler)

    dp.add_handler(CommandHandler("start", start))
    dp.add_handler(CallbackQueryHandler(callback_menu, pattern="^(earn|boost|profile|refer|help|main_menu)$"))
    dp.add_handler(CallbackQueryHandler(callback_menu, pattern="^page_next_|^page_prev_"))
    dp.add_handler(CallbackQueryHandler(open_page_cb, pattern="^open_"))
    dp.add_handler(CallbackQueryHandler(submit_proof_cb, pattern="^submit_"))
    dp.add_handler(CallbackQueryHandler(admin_callback, pattern="^admin_(approve|reject)_"))
    dp.add_handler(CommandHandler("adminlog", adminlog_cmd))
    dp.add_handler(CommandHandler("adminstats", adminstats_cmd))
    dp.add_handler(MessageHandler(Filters.photo, photo_message))
    dp.add_handler(MessageHandler(Filters.text & ~Filters.command, text_message))

    print("✅ Bot started! Polling for updates...")
    updater.start_polling(drop_pending_updates=True)
    print("🟢 Bot is now running 24/7!")
    updater.idle()

if __name__ == "__main__":
    main()
