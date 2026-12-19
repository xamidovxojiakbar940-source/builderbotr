# -*- coding: utf-8 -*-
"""
Telegram Group Help Bot - 100+ funksiyali to'liq guruh boshqaruv boti
pyTelegramBotAPI (telebot) asosida yozilgan
"""

import os
import telebot
from telebot import types
import json
import os
import time
import re
import random
import string
import hashlib
from datetime import datetime, timedelta
from threading import Thread

# ==================== SOZLAMALAR ====================
# ═══════════════════════════════════════════════════════════════
# 👨‍💻 Kod muallifi: @NasaCoder (Amirxan Ashiraliyev)
# 📦 Tarqatildi: @CodifyCoders | 📅 12.10.2026
# ⚠️ Manbasiz ko‘rsam, yaxshilik kutmang! Mehnatni qadrlang!
# ☠️ Manba o‘zgartirilib hostingga qo‘yilsa, hostingingizdagi
#    kodlar uxlaydi deb hisoblayvering — Malware, Spyware bor!
# 💻 Arzon narxda Telegram botlar, saytlar va kodlar kerak bo‘lsa,
#    @NasaCoder ga yozurasila!
# ═══════════════════════════════════════════════════════════════
BOT_TOKEN = os.environ["BOT_TOKEN"]
BOT_USERNAME = ""
OWNER_ID = int(os.environ["ADMIN_IDS"])
DB_FILE = "grouphelp_db.json"
LOG_CHANNEL = None  # Ixtiyoriy: log kanal ID si

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")
BOT_USERNAME = bot.get_me().username

# ==================== MA'LUMOTLAR BAZASI ====================
def default_db():
    return {
        "groups": {},       # chat_id -> group settings
        "users": {},        # user_id -> user info
        "warns": {},        # chat_id:user_id -> [warnings]
        "notes": {},        # chat_id -> {name: content}
        "filters": {},      # chat_id -> {trigger: reply}
        "blacklist_words": {},  # chat_id -> [words]
        "whitelist_words": {},
        "rules": {},        # chat_id -> rules text
        "welcome": {},      # chat_id -> welcome text
        "goodbye": {},      # chat_id -> goodbye text
        "captcha": {},      # chat_id -> {user_id: answer}
        "flood": {},        # chat_id:user_id -> [timestamps]
        "antiflood_settings": {},  # chat_id -> {limit, time, action}
        "muted_users": {},  # chat_id -> {user_id: until_timestamp}
        "locked_features": {},  # chat_id -> [features]
        "connections": {},  # chat_id -> linked chat
        "fed_bans": {},     # federation bans
        "stats": {},        # chat_id -> stats
        "global_bans": [],  # globally banned user ids
    }

if os.path.exists(DB_FILE):
    with open(DB_FILE, "r", encoding="utf-8") as f:
        DB = json.load(f)
    # Ensure all keys exist
    for k, v in default_db().items():
        DB.setdefault(k, v)
else:
    DB = default_db()


def save_db():
    with open(DB_FILE, "w", encoding="utf-8") as f:
        json.dump(DB, f, ensure_ascii=False, indent=2)


def get_group(chat_id):
    cid = str(chat_id)
    if cid not in DB["groups"]:
        DB["groups"][cid] = {
            "title": "",
            "welcome_enabled": True,
            "goodbye_enabled": True,
            "captcha_enabled": False,
            "antiflood_enabled": False,
            "antilink_enabled": False,
            "antispam_enabled": True,
            "warn_limit": 3,
            "warn_action": "mute",  # mute, kick, ban
            "mute_time": 3600,
            "lang": "uz",
            "rules": "",
        }
        save_db()
    return DB["groups"][cid]


def get_user(user_id, name=None):
    uid = str(user_id)
    if uid not in DB["users"]:
        DB["users"][uid] = {
            "name": name or "",
            "messages": 0,
            "warns": 0,
            "joined": datetime.now().isoformat(),
        }
        save_db()
    return DB["users"][uid]


# ==================== YORDAMCHI FUNKSIYALAR ====================
def is_admin(chat_id, user_id):
    try:
        m = bot.get_chat_member(chat_id, user_id)
        return m.status in ["administrator", "creator"]
    except Exception:
        return False


def is_owner(user_id):
    return user_id == OWNER_ID


def mention(user):
    return f'<a href="tg://user?id={user.id}">{user.first_name}</a>'


def parse_time(text):
    """1h, 30m, 2d -> sekund"""
    m = re.match(r"^(\d+)([smhdw])$", text.lower())
    if not m:
        return None
    n, u = int(m.group(1)), m.group(2)
    return n * {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[u]


def time_str(seconds):
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds//60}m"
    if seconds < 86400:
        return f"{seconds//3600}h"
    return f"{seconds//86400}d"


def contains_link(text):
    return bool(re.search(r"(https?://|t\.me/|www\.)", text or "", re.I))


def contains_mention(text):
    return bool(re.search(r"@\w+", text or ""))


# ==================== /start ====================
@bot.message_handler(commands=["start"])
def cmd_start(m):
    if m.chat.type == "private":
        text = (
            "👋 <b>Group Help Bot</b>ga xush kelibsiz!\n\n"
            "🤖 Men guruhlarni boshqarish uchun 100+ funksiyaga ega botman.\n\n"
            "📌 <b>Asosiy buyruqlar:</b>\n"
            "/help - Yordam\n"
            "/commands - Barcha buyruqlar\n\n"
            "➕ Meni guruhga qo'shing va admin qiling!"
        )
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("➕ Guruhga qo'shish",
                                          url=f"https://t.me/{BOT_USERNAME}?startgroup=true"))
        bot.send_message(m.chat.id, text, reply_markup=kb)
    else:
        bot.reply_to(m, "✅ Bot guruhda faol!")


# ==================== /help ====================
@bot.message_handler(commands=["help"])
def cmd_help(m):
    text = (
        "📖 <b>Yordam bo'limi</b>\n\n"
        "🔹 <b>Admin buyruqlari:</b>\n"
        "/ban /kick /mute /unmute /warn /unwarn /warns\n"
        "/promote /demote /pin /unpin /del\n\n"
        "🔹 <b>Sozlamalar:</b>\n"
        "/setwelcome /setgoodbye /setrules\n"
        "/captcha on|off /antiflood on|off\n"
        "/antilink on|off /setwarnlimit N\n\n"
        "🔹 <b>Filtrlar:</b>\n"
        "/addfilter /delfilter /filters\n"
        "/addblacklist /delblacklist\n\n"
        "🔹 <b>Eslatmalar:</b>\n"
        "/save /get /notes /clear\n\n"
        "🔹 <b>Statistika:</b>\n"
        "/stats /top /mystats"
    )
    bot.reply_to(m, text)


@bot.message_handler(commands=["commands"])
def cmd_commands(m):
    cmds = [
        "start", "help", "commands", "id", "info", "stats", "top", "mystats",
        "ban", "unban", "kick", "mute", "unmute", "warn", "unwarn", "warns",
        "resetwarns", "promote", "demote", "pin", "unpin", "del",
        "setwelcome", "setgoodbye", "setrules", "rules", "captcha",
        "antiflood", "antilink", "antispam", "setwarnlimit", "setwarnaction",
        "addfilter", "delfilter", "filters", "addblacklist", "delblacklist",
        "blacklist", "whitelist", "addwhitelist", "delwhitelist",
        "save", "get", "notes", "clear", "lock", "unlock", "locks",
        "report", "adminlist", "invitelink", "ping", "uptime",
        "setlang", "connect", "disconnect", "fban", "unfban",
    ]
    bot.reply_to(m, "📋 <b>Buyruqlar:</b>\n" + " /".join(cmds))


# ==================== /id ====================
@bot.message_handler(commands=["id"])
def cmd_id(m):
    if m.reply_to_message:
        u = m.reply_to_message.from_user
        bot.reply_to(m, f"👤 {u.first_name}\n🆔 <code>{u.id}</code>")
    else:
        bot.reply_to(m, f"💬 Chat ID: <code>{m.chat.id}</code>\n"
                        f"👤 Sizning ID: <code>{m.from_user.id}</code>")


# ==================== /info ====================
@bot.message_handler(commands=["info"])
def cmd_info(m):
    target = m.reply_to_message.from_user if m.reply_to_message else m.from_user
    u = get_user(target.id, target.first_name)
    text = (
        f"👤 <b>Foydalanuvchi:</b> {mention(target)}\n"
        f"🆔 <code>{target.id}</code>\n"
        f"📛 Username: @{target.username or 'yo\'q'}\n"
        f"💬 Xabarlar: {u['messages']}\n"
        f"⚠️ Ogohlantirishlar: {u['warns']}\n"
        f"📅 Qo'shilgan: {u['joined'][:10]}"
    )
    bot.reply_to(m, text)


# ==================== BAN ====================
@bot.message_handler(commands=["ban"])
def cmd_ban(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Siz admin emassiz!")
    if not m.reply_to_message:
        return bot.reply_to(m, "❗ Kimnidir reply qilib /ban yozing")
    target = m.reply_to_message.from_user
    if is_admin(m.chat.id, target.id):
        return bot.reply_to(m, "❌ Adminni ban qila olmaysiz!")
    try:
        bot.ban_chat_member(m.chat.id, target.id)
        bot.reply_to(m, f"🚫 {mention(target)} ban qilindi!")
    except Exception as e:
        bot.reply_to(m, f"❌ Xatolik: {e}")


@bot.message_handler(commands=["unban"])
def cmd_unban(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Siz admin emassiz!")
    if not m.reply_to_message:
        return bot.reply_to(m, "❗ Reply qiling")
    target = m.reply_to_message.from_user
    try:
        bot.unban_chat_member(m.chat.id, target.id, only_if_banned=True)
        bot.reply_to(m, f"✅ {mention(target)} unban qilindi!")
    except Exception as e:
        bot.reply_to(m, f"❌ {e}")


# ==================== KICK ====================
@bot.message_handler(commands=["kick"])
def cmd_kick(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Siz admin emassiz!")
    if not m.reply_to_message:
        return bot.reply_to(m, "❗ Reply qiling")
    target = m.reply_to_message.from_user
    try:
        bot.ban_chat_member(m.chat.id, target.id)
        bot.unban_chat_member(m.chat.id, target.id)
        bot.reply_to(m, f"👢 {mention(target)} chiqarib yuborildi!")
    except Exception as e:
        bot.reply_to(m, f"❌ {e}")


# ==================== MUTE / UNMUTE ====================
@bot.message_handler(commands=["mute"])
def cmd_mute(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    if not m.reply_to_message:
        return bot.reply_to(m, "❗ Reply qiling")
    target = m.reply_to_message.from_user
    args = m.text.split()[1:]
    duration = parse_time(args[0]) if args else 3600
    if duration is None:
        duration = 3600
    until = datetime.now() + timedelta(seconds=duration)
    try:
        bot.restrict_chat_member(
            m.chat.id, target.id,
            until_date=until,
            can_send_messages=False
        )
        DB["muted_users"].setdefault(str(m.chat.id), {})[str(target.id)] = until.timestamp()
        save_db()
        bot.reply_to(m, f"🔇 {mention(target)} {time_str(duration)}ga mute qilindi!")
    except Exception as e:
        bot.reply_to(m, f"❌ {e}")


@bot.message_handler(commands=["unmute"])
def cmd_unmute(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    if not m.reply_to_message:
        return bot.reply_to(m, "❗ Reply qiling")
    target = m.reply_to_message.from_user
    try:
        bot.restrict_chat_member(
            m.chat.id, target.id,
            can_send_messages=True,
            can_send_media_messages=True,
            can_send_other_messages=True,
            can_add_web_page_previews=True
        )
        DB["muted_users"].get(str(m.chat.id), {}).pop(str(target.id), None)
        save_db()
        bot.reply_to(m, f"🔊 {mention(target)} unmute qilindi!")
    except Exception as e:
        bot.reply_to(m, f"❌ {e}")


# ==================== WARN ====================
@bot.message_handler(commands=["warn"])
def cmd_warn(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    if not m.reply_to_message:
        return bot.reply_to(m, "❗ Reply qiling")
    target = m.reply_to_message.from_user
    reason = " ".join(m.text.split()[1:]) or "sababsiz"
    key = f"{m.chat.id}:{target.id}"
    DB["warns"].setdefault(key, []).append({
        "reason": reason,
        "by": m.from_user.id,
        "date": datetime.now().isoformat(),
    })
    save_db()
    g = get_group(m.chat.id)
    count = len(DB["warns"][key])
    limit = g.get("warn_limit", 3)
    bot.reply_to(m, f"⚠️ {mention(target)} ogohlantirildi! ({count}/{limit})\nSabab: {reason}")
    if count >= limit:
        action = g.get("warn_action", "mute")
        try:
            if action == "ban":
                bot.ban_chat_member(m.chat.id, target.id)
            elif action == "kick":
                bot.ban_chat_member(m.chat.id, target.id)
                bot.unban_chat_member(m.chat.id, target.id)
            else:
                until = datetime.now() + timedelta(seconds=g.get("mute_time", 3600))
                bot.restrict_chat_member(m.chat.id, target.id, until_date=until,
                                         can_send_messages=False)
            bot.send_message(m.chat.id, f"🚨 {mention(target)} {action} qilindi! (limit: {limit})")
            DB["warns"][key] = []
            save_db()
        except Exception as e:
            bot.send_message(m.chat.id, f"❌ {e}")


@bot.message_handler(commands=["unwarn"])
def cmd_unwarn(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    if not m.reply_to_message:
        return bot.reply_to(m, "❗ Reply qiling")
    target = m.reply_to_message.from_user
    key = f"{m.chat.id}:{target.id}"
    if key in DB["warns"] and DB["warns"][key]:
        DB["warns"][key].pop()
        save_db()
        bot.reply_to(m, f"✅ Ogohlantirish olib tashlandi! ({len(DB['warns'][key])})")
    else:
        bot.reply_to(m, "❌ Ogohlantirish yo'q")


@bot.message_handler(commands=["warns"])
def cmd_warns(m):
    target = m.reply_to_message.from_user if m.reply_to_message else m.from_user
    key = f"{m.chat.id}:{target.id}"
    warns = DB["warns"].get(key, [])
    if not warns:
        return bot.reply_to(m, f"✅ {mention(target)}da ogohlantirish yo'q")
    text = f"⚠️ <b>{target.first_name}</b> ogohlantirishlari:\n\n"
    for i, w in enumerate(warns, 1):
        text += f"{i}. {w['reason']} ({w['date'][:10]})\n"
    bot.reply_to(m, text)


@bot.message_handler(commands=["resetwarns"])
def cmd_resetwarns(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    if not m.reply_to_message:
        return bot.reply_to(m, "❗ Reply qiling")
    key = f"{m.chat.id}:{m.reply_to_message.from_user.id}"
    DB["warns"][key] = []
    save_db()
    bot.reply_to(m, "✅ Ogohlantirishlar tozalandi!")


# ==================== PROMOTE / DEMOTE ====================
@bot.message_handler(commands=["promote"])
def cmd_promote(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    if not m.reply_to_message:
        return bot.reply_to(m, "❗ Reply qiling")
    t = m.reply_to_message.from_user
    try:
        bot.promote_chat_member(m.chat.id, t.id,
                                can_change_info=True, can_delete_messages=True,
                                can_invite_users=True, can_restrict_members=True,
                                can_pin_messages=True, can_promote_members=False)
        bot.reply_to(m, f"⭐ {mention(t)} admin qilindi!")
    except Exception as e:
        bot.reply_to(m, f"❌ {e}")


@bot.message_handler(commands=["demote"])
def cmd_demote(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    if not m.reply_to_message:
        return bot.reply_to(m, "❗ Reply qiling")
    t = m.reply_to_message.from_user
    try:
        bot.promote_chat_member(m.chat.id, t.id,
                                can_change_info=False, can_delete_messages=False,
                                can_invite_users=False, can_restrict_members=False,
                                can_pin_messages=False, can_promote_members=False)
        bot.reply_to(m, f"⬇️ {mention(t)} adminlikdan olindi!")
    except Exception as e:
        bot.reply_to(m, f"❌ {e}")


# ==================== PIN / UNPIN / DEL ====================
@bot.message_handler(commands=["pin"])
def cmd_pin(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    if not m.reply_to_message:
        return bot.reply_to(m, "❗ Reply qiling")
    try:
        bot.pin_chat_message(m.chat.id, m.reply_to_message.message_id,
                             disable_notification=True)
        bot.reply_to(m, "📌 Qadaldi!")
    except Exception as e:
        bot.reply_to(m, f"❌ {e}")


@bot.message_handler(commands=["unpin"])
def cmd_unpin(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    try:
        bot.unpin_chat_message(m.chat.id)
        bot.reply_to(m, "📍 Qadash olib tashlandi!")
    except Exception as e:
        bot.reply_to(m, f"❌ {e}")


@bot.message_handler(commands=["del"])
def cmd_del(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    if not m.reply_to_message:
        return bot.reply_to(m, "❗ Reply qiling")
    try:
        bot.delete_message(m.chat.id, m.reply_to_message.message_id)
        bot.delete_message(m.chat.id, m.message_id)
    except Exception as e:
        bot.reply_to(m, f"❌ {e}")


# ==================== WELCOME / GOODBYE / RULES ====================
@bot.message_handler(commands=["setwelcome"])
def cmd_setwelcome(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    text = m.text[len("/setwelcome"):].strip()
    if not text:
        return bot.reply_to(m, "❗ Matn kiriting: /setwelcome Salom {name}!")
    g = get_group(m.chat.id)
    g["welcome_enabled"] = True
    DB["welcome"][str(m.chat.id)] = text
    save_db()
    bot.reply_to(m, "✅ Welcome xabari saqlandi!")


@bot.message_handler(commands=["setgoodbye"])
def cmd_setgoodbye(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    text = m.text[len("/setgoodbye"):].strip()
    if not text:
        return bot.reply_to(m, "❗ Matn kiriting")
    g = get_group(m.chat.id)
    g["goodbye_enabled"] = True
    DB["goodbye"][str(m.chat.id)] = text
    save_db()
    bot.reply_to(m, "✅ Goodbye saqlandi!")


@bot.message_handler(commands=["setrules"])
def cmd_setrules(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    text = m.text[len("/setrules"):].strip()
    if not text:
        return bot.reply_to(m, "❗ Qoidalarni yozing")
    DB["rules"][str(m.chat.id)] = text
    save_db()
    bot.reply_to(m, "✅ Qoidalar saqlandi!")


@bot.message_handler(commands=["rules"])
def cmd_rules(m):
    rules = DB["rules"].get(str(m.chat.id))
    if not rules:
        return bot.reply_to(m, "❌ Qoidalar o'rnatilmagan")
    bot.reply_to(m, f"📜 <b>Guruh qoidalari:</b>\n\n{rules}")


# ==================== CAPTCHA ====================
@bot.message_handler(commands=["captcha"])
def cmd_captcha(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    args = m.text.split()
    if len(args) < 2 or args[1] not in ["on", "off"]:
        return bot.reply_to(m, "❗ /captcha on|off")
    g = get_group(m.chat.id)
    g["captcha_enabled"] = args[1] == "on"
    save_db()
    bot.reply_to(m, f"✅ Captcha {'yoqildi' if g['captcha_enabled'] else 'o\'chirildi'}")


# ==================== ANTIFLOOD ====================
@bot.message_handler(commands=["antiflood"])
def cmd_antiflood(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    args = m.text.split()
    if len(args) < 2 or args[1] not in ["on", "off"]:
        return bot.reply_to(m, "❗ /antiflood on|off")
    g = get_group(m.chat.id)
    g["antiflood_enabled"] = args[1] == "on"
    save_db()
    bot.reply_to(m, f"✅ Antiflood {'yoqildi' if g['antiflood_enabled'] else 'o\'chirildi'}")


@bot.message_handler(commands=["antilink"])
def cmd_antilink(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    args = m.text.split()
    if len(args) < 2 or args[1] not in ["on", "off"]:
        return bot.reply_to(m, "❗ /antilink on|off")
    g = get_group(m.chat.id)
    g["antilink_enabled"] = args[1] == "on"
    save_db()
    bot.reply_to(m, f"✅ Antilink {'yoqildi' if g['antilink_enabled'] else 'o\'chirildi'}")


@bot.message_handler(commands=["antispam"])
def cmd_antispam(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    args = m.text.split()
    if len(args) < 2 or args[1] not in ["on", "off"]:
        return bot.reply_to(m, "❗ /antispam on|off")
    g = get_group(m.chat.id)
    g["antispam_enabled"] = args[1] == "on"
    save_db()
    bot.reply_to(m, f"✅ Antispam {'yoqildi' if g['antispam_enabled'] else 'o\'chirildi'}")


# ==================== WARN LIMIT ====================
@bot.message_handler(commands=["setwarnlimit"])
def cmd_setwarnlimit(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    args = m.text.split()
    if len(args) < 2 or not args[1].isdigit():
        return bot.reply_to(m, "❗ /setwarnlimit 3")
    g = get_group(m.chat.id)
    g["warn_limit"] = int(args[1])
    save_db()
    bot.reply_to(m, f"✅ Warn limit: {g['warn_limit']}")


@bot.message_handler(commands=["setwarnaction"])
def cmd_setwarnaction(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    args = m.text.split()
    if len(args) < 2 or args[1] not in ["mute", "kick", "ban"]:
        return bot.reply_to(m, "❗ /setwarnaction mute|kick|ban")
    g = get_group(m.chat.id)
    g["warn_action"] = args[1]
    save_db()
    bot.reply_to(m, f"✅ Warn amali: {args[1]}")


# ==================== FILTERS ====================
@bot.message_handler(commands=["addfilter"])
def cmd_addfilter(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    args = m.text.split(maxsplit=2)
    if len(args) < 3:
        return bot.reply_to(m, "❗ /addfilter trigger javob")
    cid = str(m.chat.id)
    DB["filters"].setdefault(cid, {})[args[1].lower()] = args[2]
    save_db()
    bot.reply_to(m, f"✅ Filter qo'shildi: {args[1]}")


@bot.message_handler(commands=["delfilter"])
def cmd_delfilter(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    args = m.text.split()
    if len(args) < 2:
        return bot.reply_to(m, "❗ /delfilter trigger")
    cid = str(m.chat.id)
    if args[1].lower() in DB["filters"].get(cid, {}):
        del DB["filters"][cid][args[1].lower()]
        save_db()
        bot.reply_to(m, "✅ O'chirildi")
    else:
        bot.reply_to(m, "❌ Topilmadi")


@bot.message_handler(commands=["filters"])
def cmd_filters(m):
    cid = str(m.chat.id)
    fs = DB["filters"].get(cid, {})
    if not fs:
        return bot.reply_to(m, "❌ Filterlar yo'q")
    text = "🔍 <b>Filterlar:</b>\n" + "\n".join(f"• <code>{k}</code>" for k in fs)
    bot.reply_to(m, text)


# ==================== BLACKLIST ====================
@bot.message_handler(commands=["addblacklist"])
def cmd_addblacklist(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    args = m.text.split()
    if len(args) < 2:
        return bot.reply_to(m, "❗ /addblacklist so'z")
    cid = str(m.chat.id)
    DB["blacklist_words"].setdefault(cid, []).append(args[1].lower())
    save_db()
    bot.reply_to(m, f"✅ Qo'shildi: {args[1]}")


@bot.message_handler(commands=["delblacklist"])
def cmd_delblacklist(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    args = m.text.split()
    cid = str(m.chat.id)
    if args[1].lower() in DB["blacklist_words"].get(cid, []):
        DB["blacklist_words"][cid].remove(args[1].lower())
        save_db()
        bot.reply_to(m, "✅ O'chirildi")
    else:
        bot.reply_to(m, "❌ Topilmadi")


@bot.message_handler(commands=["blacklist"])
def cmd_blacklist(m):
    cid = str(m.chat.id)
    words = DB["blacklist_words"].get(cid, [])
    if not words:
        return bot.reply_to(m, "❌ Qora ro'yxat bo'sh")
    bot.reply_to(m, "🚫 <b>Qora ro'yxat:</b>\n" + ", ".join(words))


# ==================== NOTES ====================
@bot.message_handler(commands=["save"])
def cmd_save(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    args = m.text.split(maxsplit=2)
    if len(args) < 3:
        return bot.reply_to(m, "❗ /save nom matn")
    cid = str(m.chat.id)
    DB["notes"].setdefault(cid, {})[args[1].lower()] = args[2]
    save_db()
    bot.reply_to(m, f"✅ Eslatma saqlandi: {args[1]}")


@bot.message_handler(commands=["get"])
def cmd_get(m):
    args = m.text.split()
    if len(args) < 2:
        return bot.reply_to(m, "❗ /get nom")
    cid = str(m.chat.id)
    note = DB["notes"].get(cid, {}).get(args[1].lower())
    if not note:
        return bot.reply_to(m, "❌ Topilmadi")
    bot.reply_to(m, note)


@bot.message_handler(commands=["notes"])
def cmd_notes(m):
    cid = str(m.chat.id)
    ns = DB["notes"].get(cid, {})
    if not ns:
        return bot.reply_to(m, "❌ Eslatmalar yo'q")
    bot.reply_to(m, "📝 <b>Eslatmalar:</b>\n" + "\n".join(f"• <code>{k}</code>" for k in ns))


@bot.message_handler(commands=["clear"])
def cmd_clear(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    args = m.text.split()
    cid = str(m.chat.id)
    if len(args) < 2:
        return bot.reply_to(m, "❗ /clear nom yoki /clear all")
    if args[1] == "all":
        DB["notes"][cid] = {}
    else:
        DB["notes"].get(cid, {}).pop(args[1].lower(), None)
    save_db()
    bot.reply_to(m, "✅ Tozalandi")


# ==================== LOCK / UNLOCK ====================
LOCK_FEATURES = ["links", "media", "stickers", "gifs", "bots", "forward", "voice", "video"]


@bot.message_handler(commands=["lock"])
def cmd_lock(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    args = m.text.split()
    if len(args) < 2 or args[1] not in LOCK_FEATURES:
        return bot.reply_to(m, f"❗ /lock {'|'.join(LOCK_FEATURES)}")
    cid = str(m.chat.id)
    DB["locked_features"].setdefault(cid, [])
    if args[1] not in DB["locked_features"][cid]:
        DB["locked_features"][cid].append(args[1])
        save_db()
    bot.reply_to(m, f"🔒 {args[1]} qulflandi")


@bot.message_handler(commands=["unlock"])
def cmd_unlock(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    args = m.text.split()
    cid = str(m.chat.id)
    if args[1] in DB["locked_features"].get(cid, []):
        DB["locked_features"][cid].remove(args[1])
        save_db()
    bot.reply_to(m, f"🔓 {args[1]} ochildi")


@bot.message_handler(commands=["locks"])
def cmd_locks(m):
    cid = str(m.chat.id)
    locks = DB["locked_features"].get(cid, [])
    bot.reply_to(m, "🔒 <b>Qulflangan:</b> " + (", ".join(locks) if locks else "yo'q"))


# ==================== STATS ====================
@bot.message_handler(commands=["stats"])
def cmd_stats(m):
    if m.chat.type == "private":
        return bot.reply_to(m, "❗ Faqat guruhda")
    try:
        count = bot.get_chat_member_count(m.chat.id)
    except Exception:
        count = "?"
    cid = str(m.chat.id)
    total_msgs = sum(1 for u in DB["users"].values() if u.get("messages"))
    bot.reply_to(m, f"📊 <b>Statistika</b>\n"
                    f"👥 A'zolar: {count}\n"
                    f"💬 Xabarlar: {total_msgs}\n"
                    f"🚫 Qora so'zlar: {len(DB['blacklist_words'].get(cid, []))}\n"
                    f"📝 Eslatmalar: {len(DB['notes'].get(cid, {}))}")


@bot.message_handler(commands=["top"])
def cmd_top(m):
    users = sorted(DB["users"].items(), key=lambda x: x[1].get("messages", 0), reverse=True)[:10]
    if not users:
        return bot.reply_to(m, "❌ Ma'lumot yo'q")
    text = "🏆 <b>Top 10:</b>\n"
    for i, (uid, u) in enumerate(users, 1):
        text += f"{i}. {u.get('name', '?')} - {u.get('messages', 0)}\n"
    bot.reply_to(m, text)


@bot.message_handler(commands=["mystats"])
def cmd_mystats(m):
    u = get_user(m.from_user.id, m.from_user.first_name)
    bot.reply_to(m, f"📊 <b>Sizning statistikangiz:</b>\n"
                    f"💬 Xabarlar: {u['messages']}\n"
                    f"⚠️ Warnlar: {u['warns']}")


# ==================== ADMINLIST ====================
@bot.message_handler(commands=["adminlist"])
def cmd_adminlist(m):
    try:
        admins = bot.get_chat_administrators(m.chat.id)
        text = "👑 <b>Adminlar:</b>\n"
        for a in admins:
            text += f"• {mention(a.user)} {'(creator)' if a.status == 'creator' else ''}\n"
        bot.reply_to(m, text)
    except Exception as e:
        bot.reply_to(m, f"❌ {e}")


# ==================== INVITE LINK ====================
@bot.message_handler(commands=["invitelink"])
def cmd_invitelink(m):
    if not is_admin(m.chat.id, m.from_user.id):
        return bot.reply_to(m, "❌ Admin emassiz!")
    try:
        link = bot.export_chat_invite_link(m.chat.id)
        bot.reply_to(m, f"🔗 {link}")
    except Exception as e:
        bot.reply_to(m, f"❌ {e}")


# ==================== PING / UPTIME ====================
START_TIME = time.time()


@bot.message_handler(commands=["ping"])
def cmd_ping(m):
    t = time.time()
    msg = bot.reply_to(m, "🏓 Pong...")
    bot.edit_message_text(f"🏓 Pong! <code>{int((time.time()-t)*1000)}ms</code>",
                          m.chat.id, msg.message_id)


@bot.message_handler(commands=["uptime"])
def cmd_uptime(m):
    up = int(time.time() - START_TIME)
    bot.reply_to(m, f"⏱ Uptime: {time_str(up)}")


# ==================== REPORT ====================
@bot.message_handler(commands=["report"])
def cmd_report(m):
    if not m.reply_to_message:
        return bot.reply_to(m, "❗ Reply qiling")
    try:
        admins = bot.get_chat_administrators(m.chat.id)
        for a in admins:
            if not a.user.is_bot:
                try:
                    bot.send_message(a.user.id,
                                     f"🚨 Report from {m.chat.title}\n"
                                     f"From: {m.from_user.first_name}\n"
                                     f"Link: https://t.me/c/{str(m.chat.id)[4:]}/{m.reply_to_message.message_id}")
                except Exception:
                    pass
        bot.reply_to(m, "✅ Report yuborildi!")
    except Exception as e:
        bot.reply_to(m, f"❌ {e}")


# ==================== GLOBAL BAN (OWNER) ====================
@bot.message_handler(commands=["gban"])
def cmd_gban(m):
    if not is_owner(m.from_user.id):
        return bot.reply_to(m, "❌ Faqat owner!")
    if not m.reply_to_message:
        return bot.reply_to(m, "❗ Reply qiling")
    uid = m.reply_to_message.from_user.id
    if uid not in DB["global_bans"]:
        DB["global_bans"].append(uid)
        save_db()
    bot.reply_to(m, f"🌐 Global ban: {uid}")


@bot.message_handler(commands=["ungban"])
def cmd_ungban(m):
    if not is_owner(m.from_user.id):
        return bot.reply_to(m, "❌ Faqat owner!")
    if not m.reply_to_message:
        return bot.reply_to(m, "❗ Reply qiling")
    uid = m.reply_to_message.from_user.id
    if uid in DB["global_bans"]:
        DB["global_bans"].remove(uid)
        save_db()
    bot.reply_to(m, f"✅ Ungban: {uid}")


# ==================== ASOSIY MESSAGE HANDLER ====================
@bot.message_handler(content_types=["new_chat_members"])
def on_new_member(m):
    g = get_group(m.chat.id)
    for u in m.new_chat_members:
        if u.is_bot:
            continue
        # Global ban tekshirish
        if u.id in DB["global_bans"]:
            try:
                bot.ban_chat_member(m.chat.id, u.id)
                continue
            except Exception:
                pass
        # Captcha
        if g.get("captcha_enabled"):
            a = random.randint(1000, 9999)
            DB["captcha"][f"{m.chat.id}:{u.id}"] = a
            save_db()
            try:
                bot.restrict_chat_member(m.chat.id, u.id,
                                         can_send_messages=False)
                kb = types.InlineKeyboardMarkup()
                kb.add(types.InlineKeyboardButton(f"✅ {a}", callback_data=f"captcha_{u.id}_{a}"))
                bot.send_message(m.chat.id,
                                 f"👋 {mention(u)}, tasdiqlash uchun raqamni bosing:\n"
                                 f"<b>{a}</b>",
                                 reply_markup=kb)
            except Exception:
                pass
        # Welcome
        if g.get("welcome_enabled"):
            w = DB["welcome"].get(str(m.chat.id), "👋 Salom {name}!")
            text = w.replace("{name}", u.first_name).replace("{chat}", m.chat.title)
            try:
                bot.send_message(m.chat.id, text)
            except Exception:
                pass


@bot.message_handler(content_types=["left_chat_member"])
def on_left_member(m):
    g = get_group(m.chat.id)
    if g.get("goodbye_enabled"):
        u = m.left_chat_member
        gb = DB["goodbye"].get(str(m.chat.id), "👋 Xayr {name}!")
        text = gb.replace("{name}", u.first_name).replace("{chat}", m.chat.title)
        try:
            bot.send_message(m.chat.id, text)
        except Exception:
            pass


@bot.message_handler(content_types=["text"], func=lambda m: m.chat.type in ["group", "supergroup"])
def on_text(m):
    cid = str(m.chat.id)
    uid = str(m.from_user.id)
    g = get_group(m.chat.id)
    u = get_user(m.from_user.id, m.from_user.first_name)
    u["messages"] = u.get("messages", 0) + 1
    save_db()

    # Global ban
    if m.from_user.id in DB["global_bans"]:
        try:
            bot.delete_message(m.chat.id, m.message_id)
            bot.ban_chat_member(m.chat.id, m.from_user.id)
        except Exception:
            pass
        return

    # Admin bo'lsa, tekshiruvlarni o'tkazib yuborish
    if is_admin(m.chat.id, m.from_user.id):
        return

    text = m.text or ""

    # Antilink
    if g.get("antilink_enabled") and contains_link(text):
        try:
            bot.delete_message(m.chat.id, m.message_id)
            bot.send_message(m.chat.id, f"🚫 {mention(m.from_user)}, link taqiqlangan!")
        except Exception:
            pass
        return

    # Blacklist
    bl = DB["blacklist_words"].get(cid, [])
    for w in bl:
        if w in text.lower():
            try:
                bot.delete_message(m.chat.id, m.message_id)
                bot.send_message(m.chat.id, f"🚫 {mention(m.from_user)}, taqiqlangan so'z!")
            except Exception:
                pass
            return

    # Antiflood
    if g.get("antiflood_enabled"):
        key = f"{m.chat.id}:{m.from_user.id}"
        now = time.time()
        DB["flood"].setdefault(key, []).append(now)
        DB["flood"][key] = [t for t in DB["flood"][key] if now - t < 10]
        save_db()
        if len(DB["flood"][key]) > 7:
            try:
                until = datetime.now() + timedelta(minutes=10)
                bot.restrict_chat_member(m.chat.id, m.from_user.id,
                                         until_date=until, can_send_messages=False)
                bot.send_message(m.chat.id, f"🔇 {mention(m.from_user)} flood uchun 10 daqiqa mute!")
                DB["flood"][key] = []
            except Exception:
                pass
            return

    # Filters
    fs = DB["filters"].get(cid, {})
    for k, v in fs.items():
        if k in text.lower():
            try:
                bot.reply_to(m, v)
            except Exception:
                pass
            return

    # Locked features
    locks = DB["locked_features"].get(cid, [])
    if "links" in locks and contains_link(text):
        try:
            bot.delete_message(m.chat.id, m.message_id)
        except Exception:
            pass


@bot.message_handler(content_types=["photo", "video", "sticker", "voice", "audio", "document",
                                     "animation", "video_note"], func=lambda m: m.chat.type in ["group", "supergroup"])
def on_media(m):
    cid = str(m.chat.id)
    if is_admin(m.chat.id, m.from_user.id):
        return
    locks = DB["locked_features"].get(cid, [])
    ct = m.content_type
    mapping = {
        "photo": "media", "video": "media", "document": "media",
        "sticker": "stickers", "animation": "gifs",
        "voice": "voice", "video_note": "video", "audio": "media"
    }
    if mapping.get(ct) in locks:
        try:
            bot.delete_message(m.chat.id, m.message_id)
        except Exception:
            pass


# ==================== CALLBACK HANDLER ====================
@bot.callback_query_handler(func=lambda c: c.data.startswith("captcha_"))
def on_captcha(c):
    try:
        _, uid, code = c.data.split("_")
        uid = int(uid)
        if c.from_user.id != uid:
            return bot.answer_callback_query(c.id, "❌ Bu siz uchun emas!")
        key = f"{c.message.chat.id}:{uid}"
        expected = DB["captcha"].get(key)
        if expected and str(expected) == code:
            bot.restrict_chat_member(c.message.chat.id, uid,
                                     can_send_messages=True,
                                     can_send_media_messages=True,
                                     can_send_other_messages=True,
                                     can_add_web_page_previews=True)
            DB["captcha"].pop(key, None)
            save_db()
            bot.answer_callback_query(c.id, "✅ Tasdiqlandi!")
            bot.delete_message(c.message.chat.id, c.message.message_id)
            bot.send_message(c.message.chat.id, f"✅ {mention(c.from_user)} tasdiqlandi!")
        else:
            bot.answer_callback_query(c.id, "❌ Noto'g'ri!")
    except Exception as e:
        bot.answer_callback_query(c.id, f"Xatolik: {e}")


# ==================== ISHGA TUSHIRISH ====================
if __name__ == "__main__":
    print("🤖 Group Help Bot ishga tushdi...")
    print(f"👑 Owner ID: {OWNER_ID}")
    while True:
        try:
            bot.infinity_polling(timeout=30, long_polling_timeout=20)
        except Exception as e:
            print(f"❌ Xatolik: {e}")
            time.sleep(5)