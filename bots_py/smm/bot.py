import asyncio
import csv
import io
import json
import os
import random
import re
import sqlite3
import time
import unicodedata
from datetime import datetime, timedelta
from html import escape, unescape
from urllib.parse import urlparse

import aiohttp
from aiogram import Bot, Dispatcher, types, F, BaseMiddleware
from aiogram.filters import CommandStart, StateFilter, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    ReplyKeyboardMarkup,
    KeyboardButton,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    BufferedInputFile,
)

# ============================================================================
# ESLATMA: Token va OWNER_ID endi kodda YO'Q — ular muhit o'zgaruvchilaridan (environment
# variables) o'qiladi. Serverda ishga tushirishdan oldin BOT_TOKEN va OWNER_ID ni albatta
# o'rnating (masalan .env fayl yoki hosting panelidagi "Environment Variables" bo'limi orqali).
# Eslatma: oldingi token ochiq holda GitHub/fayl orqali tarqagan bo'lishi mumkin — uni
# @BotFather orqali darhol bekor qiling (revoke) va yangi token oling.
# ============================================================================
BOT_TOKEN = os.getenv("BOT_TOKEN")
OWNER_ID_RAW = os.getenv("OWNER_ID")

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN muhit o'zgaruvchisi topilmadi! Uni o'rnating va botni qayta ishga tushiring.")
if not OWNER_ID_RAW:
    raise RuntimeError("OWNER_ID muhit o'zgaruvchisi topilmadi! Uni o'rnating va botni qayta ishga tushiring.")

OWNER_ID = int(OWNER_ID_RAW)
DB_FILE = "data.db"
LEGACY_DATA_FILE = "data.json"

# Provayder valyutasi UZS bo'lmasa, shu kurs bilan so'mga o'giriladi
USD_TO_UZS = 12800
# Provayder narxiga ustama (1.0 = ustamasiz, 1.3 = +30%)
PRICE_MARKUP = 1.0


# ---------------------------------------------------------------- DATA (SQLite, atomik saqlash)
def _db_connect():
    conn = sqlite3.connect(DB_FILE)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS store (id INTEGER PRIMARY KEY CHECK (id = 1), payload TEXT NOT NULL)")
    return conn


def load_data():
    """Ma'lumotni data.db (SQLite) dan o'qiydi. Agar SQLite bo'sh bo'lsa-yu, eski data.json topilsa —
    undan bir martalik ko'chirib olinadi va SQLite'ga yoziladi (data.json o'chirilmaydi, zaxira sifatida qoladi)."""
    conn = _db_connect()
    try:
        row = conn.execute("SELECT payload FROM store WHERE id = 1").fetchone()
        if row:
            try:
                return json.loads(row[0])
            except Exception:
                pass
        if os.path.exists(LEGACY_DATA_FILE):
            with open(LEGACY_DATA_FILE, "r", encoding="utf-8") as f:
                try:
                    legacy = json.load(f)
                except Exception:
                    legacy = None
            if legacy:
                conn.execute(
                    "INSERT INTO store (id, payload) VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET payload = excluded.payload",
                    (json.dumps(legacy, ensure_ascii=False),),
                )
                conn.commit()
                return legacy
    finally:
        conn.close()
    return {}


def ensure_service_ids(data):
    """Botga ulangan har bir xizmatga o'zining ketma-ket ID sini beradi: 1, 2, 3, ...
    ID yo'q xizmatlar (yangi yoki eski) qo'shilish tartibida raqam oladi. Hamma xizmat o'chirib yuborilsa, ID lar qaytadan 1 dan boshlanadi."""
    items = data.get("items")
    st = data.setdefault("settings", {})
    all_items = [it for lst in (items or {}).values() for it in lst]
    if not all_items:
        # botdagi barcha xizmatlar o'chirilgan bo'lsa — yangi qo'shiladiganlar yana 1 dan boshlanadi
        st["last_service_id"] = 0
        return
    last = max([st.get("last_service_id", 0) or 0] + [it.get("bid", 0) or 0 for it in all_items])
    for it in all_items:
        if not it.get("bid"):
            last += 1
            it["bid"] = last
    st["last_service_id"] = last


def _plain(text):
    """Matnni kichik harfli, belgisiz ko'rinishga keltiradi (𝗕𝗢𝗟𝗗 harflar ham oddiyga aylanadi)."""
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", str(text or "")).lower())


def markup_exempt(net, cat, it):
    """Ustama qo'shilmaydigan xizmatlar:
    - 🎁 ARZON XIZMATLAR 🎁 tarmog'idagi hamma xizmat (o'z narxida qoladi);
    - tarmoq, bo'lim yoki xizmat nomida 'tekin' / 'bepul' so'zi bor bo'lsa;
    - qo'lda narx qo'yilgan xizmat."""
    if it.get("manual_price"):
        return True
    if "arzonxizmatlar" in _plain(net):
        return True
    for text in (net, cat, it.get("name")):
        p = _plain(text)
        if "tekin" in p or "bepul" in p:
            return True
    return False


def apply_markup(data):
    """Sotuv narxi = saytdagi (asl) narx * (1 + foiz/100) + qo'shimcha summa (1000 ta uchun, so'm).
    Asl narx xizmatda 'base_rate' sifatida saqlanadi. Ustama qo'shilmaydigan xizmatlar
    (markup_exempt) asl narxida qoladi (avval ustama tushgan bo'lsa, asl narxga qaytariladi).
    Narxi 0 xizmatlarga tegilmaydi. Qaytaradi: narxi o'zgargan xizmatlar soni."""
    st = data.get("settings", {}) or {}
    try:
        pct = float(st.get("markup_percent", 0) or 0)
        fixed = float(st.get("markup_fixed", 0) or 0)
    except (TypeError, ValueError):
        pct = fixed = 0.0
    changed = 0
    for net, cats in (data.get("services") or {}).items():
        for cat in cats:
            for it in (data.get("items") or {}).get(f"{net}|{cat}", []):
                try:
                    rate = float(it.get("rate", 0) or 0)
                except (TypeError, ValueError):
                    continue
                if rate <= 0:
                    continue
                if markup_exempt(net, cat, it):
                    if not it.get("manual_price") and it.get("base_rate") is not None and it["base_rate"] != it["rate"]:
                        it["rate"] = it["base_rate"]     # ustama tushib qolgan bo'lsa — qaytaramiz
                        changed += 1
                    continue
                if "base_rate" not in it:
                    it["base_rate"] = rate
                new_rate = round(float(it["base_rate"]) * (1 + pct / 100) + fixed, 2)
                if new_rate != it["rate"]:
                    it["rate"] = new_rate
                    changed += 1
    return changed


def save_data(data):
    """Ma'lumotni SQLite'ga bitta transaction ichida yozadi — yozish davomida elektr/xato bo'lsa ham
    fayl yarim yozilgan holatda qolib ketmaydi (JSON fayl bilan bo'lgani kabi)."""
    ensure_service_ids(data)
    apply_markup(data)
    payload = json.dumps(data, ensure_ascii=False)
    conn = _db_connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO store (id, payload) VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET payload = excluded.payload",
            (payload,),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


db_data = load_data()
for k, v in (("services", {}), ("apis", []), ("items", {}), ("users", {}), ("orders", []), ("ui", {}), ("settings", {}), ("payment_systems", []), ("deposits", []), ("removed_services", []), ("actions", []), ("referral_log", []), ("faq", [])):
    db_data.setdefault(k, v)
db_data["ui"].setdefault("buttons", {})
db_data["ui"].setdefault("net_styles", {})
db_data["ui"].setdefault("cat_styles", {})
db_data["ui"].setdefault("def_cat_style", "primary")   # bo'limlar umumiy rangi (ko'k)
db_data["ui"].setdefault("def_srv_style", "primary")   # xizmatlar umumiy rangi (ko'k)
db_data["ui"].setdefault("texts", {})
db_data["ui"].setdefault("admin_buttons", {})
db_data.setdefault("admins", [])  # yordamchi adminlar: [{"id": int, "name": str, "perms": {key: bool}}]
for _a in db_data["admins"]:
    _a.setdefault("perms", {})
db_data["settings"].setdefault("referral_bonus", 0)
db_data["settings"].setdefault("daily_bonus", 0)
db_data["settings"].setdefault("min_deposit", 0)
db_data["settings"].setdefault("deposit_desc", "")
db_data["settings"].setdefault("backup_hour", 4)          # avtomatik zaxira har kuni shu soatda (server vaqti, 0-23)
db_data["settings"].setdefault("backup_enabled", True)
db_data["settings"].setdefault("last_backup_date", None)  # oxirgi avtomatik zaxira yuborilgan kun (YYYY-MM-DD)
db_data["settings"].setdefault("antispam_enabled", True)
db_data["settings"].setdefault("antispam_price_limit", 1000)
db_data["settings"].setdefault("antispam_count_limit", 10)
db_data["settings"].setdefault("antispam_window_min", 5)
db_data["settings"].setdefault("antispam_cooldown_min", 10)
for _p in db_data["payment_systems"]:
    _p.setdefault("active", True)
    _p.setdefault("desc", "")
for _u in db_data["users"].values():
    _u.setdefault("blocked", False)
    _u.setdefault("referrals", 0)
    _u.setdefault("last_bonus_date", None)
    if "deposited" not in _u:
        _u["deposited"] = _u.get("balance", 0) if _u.get("balance", 0) > 0 else 0
db_data["settings"].setdefault("last_order_id", 0)
_last_id = max([o.get("id", 0) or 0 for o in db_data["orders"]] + [db_data["settings"]["last_order_id"]])
for _o in db_data["orders"]:
    if not _o.get("id"):
        _last_id += 1
        _o["id"] = _last_id
db_data["settings"]["last_order_id"] = _last_id
save_data(db_data)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())
_newly_registered = set()  # /start orqali endigina ro'yxatdan o'tgan foydalanuvchilar (referal uchun)
_support_questions = {}  # uid(str) -> foydalanuvchining oxirgi qo'llab-quvvatlash savoli
_bot_username = None


async def get_bot_username():
    global _bot_username
    if _bot_username is None:
        me = await bot.get_me()
        _bot_username = me.username
    return _bot_username


def _has_icons(markup):
    return isinstance(markup, InlineKeyboardMarkup) and any(
        getattr(b, "icon_custom_emoji_id", None)
        for row in markup.inline_keyboard for b in row
    )


def _strip_icons(markup):
    return InlineKeyboardMarkup(inline_keyboard=[
        [b.model_copy(update={"icon_custom_emoji_id": None}) for b in row]
        for row in markup.inline_keyboard
    ])


try:
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.client.session.middlewares.base import BaseRequestMiddleware

    class IconFallbackMiddleware(BaseRequestMiddleware):
        # Premium emoji ikonkasi qabul qilinmasa, tugmalarni ikonkasiz qayta yuboradi
        async def __call__(self, make_request, bot, method):
            try:
                return await make_request(bot, method)
            except TelegramBadRequest as e:
                markup = getattr(method, "reply_markup", None)
                if "not modified" in str(e).lower() or not _has_icons(markup):
                    raise
                fixed = method.model_copy(update={"reply_markup": _strip_icons(markup)})
                return await make_request(bot, fixed)

    bot.session.middleware(IconFallbackMiddleware())
except ImportError:
    pass


class AdminState(StatesGroup):
    waiting_for_network_name = State()
    waiting_for_category_name = State()
    waiting_for_api_url = State()
    waiting_for_api_key = State()
    waiting_for_edit_url = State()
    waiting_for_edit_key = State()
    waiting_for_service_id = State()
    waiting_for_edit_service_id = State()
    waiting_for_edit_net_name = State()
    waiting_for_edit_cat_name = State()
    waiting_for_srv_value = State()
    waiting_for_edit_api_name = State()
    waiting_for_user_query = State()
    waiting_for_balance_amount = State()
    waiting_for_btn_name = State()
    waiting_for_admin_btn_name = State()
    waiting_for_info_text = State()
    waiting_for_referral_amount = State()
    waiting_for_daily_bonus_amount = State()
    waiting_for_pay_name = State()
    waiting_for_pay_card = State()
    waiting_for_pay_owner = State()
    waiting_for_edit_pay_name = State()
    waiting_for_edit_pay_card = State()
    waiting_for_edit_pay_owner = State()
    waiting_for_edit_pay_desc = State()
    waiting_for_min_deposit = State()
    waiting_for_deposit_desc = State()
    waiting_for_force_channel = State()
    waiting_for_order_channel = State()
    waiting_for_cheap_rate = State()
    waiting_for_markup_percent = State()
    waiting_for_markup_fixed = State()
    waiting_for_new_admin_id = State()
    waiting_for_backup_hour = State()
    waiting_for_api_threshold = State()
    waiting_for_antispam_price = State()
    waiting_for_antispam_count = State()
    waiting_for_antispam_window = State()
    waiting_for_antispam_cooldown = State()
    waiting_for_faq_question = State()
    waiting_for_faq_answer = State()
    waiting_for_edit_faq_question = State()
    waiting_for_edit_faq_answer = State()


class OrderState(StatesGroup):
    waiting_for_link = State()
    waiting_for_quantity = State()


class DepositState(StatesGroup):
    waiting_for_amount = State()
    waiting_for_receipt = State()


class OrderInfoState(StatesGroup):
    waiting_for_id = State()


class SupportState(StatesGroup):
    waiting_for_question = State()
    waiting_for_answer = State()


class ServiceSearchState(StatesGroup):
    waiting_for_query = State()


# ---------------------------------------------------------------- HELPERS
def nets():
    return list(db_data["services"].keys())


def get_net(ni):
    n = nets()
    return n[ni] if 0 <= ni < len(n) else None


def get_cat(net, ci):
    cats = db_data["services"].get(net, [])
    return cats[ci] if 0 <= ci < len(cats) else None


def item_key(net, cat):
    return f"{net}|{cat}"


def get_items(net, cat):
    return db_data["items"].get(item_key(net, cat), [])


def api_title(api):
    if api.get("name"):
        return api["name"]
    url = api.get("url", "")
    return urlparse(url).netloc or url


def find_api_by_url(url):
    for a in db_data["apis"]:
        if a.get("url") == url:
            return a
    return None


def get_user(uid):
    u = db_data["users"].setdefault(str(uid), {"balance": 0, "deposited": 0, "blocked": False})
    return u


def next_order_id():
    """Botning o'z buyurtma ID si: 1, 2, 3, ..."""
    s = db_data["settings"]
    n = max([s.get("last_order_id", 0)] + [o.get("id", 0) or 0 for o in db_data["orders"]]) + 1
    s["last_order_id"] = n
    return n


def dedup_submit_link(link):
    """Provayderga yuboriladigan nusxasiga takrorlanmas random raqam (1-100) qo'shadi: havolada "?"
    bo'lmasa — har buyurtmada (har doim); "?" bo'lsa — faqat u avvalroq boshqa buyurtmada ishlatilgan
    bo'lsa. Foydalanuvchiga ko'rsatilmaydi, bir link uchun bir xil raqam hech qachon qayta ishlatilmaydi."""
    has_q = "?" in link
    if has_q:
        used_before = any(o.get("link") == link for o in db_data["orders"])
        if not used_before:
            return link
    store = db_data["settings"].setdefault("link_dedup", {})
    taken = set(store.setdefault(link, []))
    choices = [n for n in range(1, 101) if n not in taken]
    if not choices:
        store[link] = []
        choices = list(range(1, 101))
    n = random.choice(choices)
    store[link].append(n)
    if has_q:
        head, tail = link.split("?", 1)
        return f"{head}?{n}{tail}"
    return f"{link}?{n}"


def bold_sans(text):
    """Lotin harflarni qalin 𝗦𝗮𝗻𝘀 shriftiga o'giradi (Telegram'da chiroyli ko'rinadi)."""
    out = []
    for ch in str(text):
        if "A" <= ch <= "Z":
            out.append(chr(0x1D5D4 + ord(ch) - 65))
        elif "a" <= ch <= "z":
            out.append(chr(0x1D5EE + ord(ch) - 97))
        else:
            out.append(ch)
    return "".join(out)


def order_accepted_text(order_id, name, qty, price, balance):
    b = bold_sans
    return (
        f"✅ {b('Qabul qilindi.')}\n"
        f"🆔 {b('Buyurtma idisi:')} {order_id}\n"
        f"📦 {b('Xizmat:')} {name}\n"
        f"🔢 {b('Miqdor:')} {qty} ta\n"
        f"💰 {b('Narx:')} {fmt_money(price)} so'm\n"
        f"👛 {b('Qolgan balans:')} {fmt_money(balance)} so'm\n"
        f"📯 {b('Buyurtma holati:')} ⏳ Bajarilmoqda\n\n"
        + "❗" + b("Buyurtma to'liq bajarilganda sizga xabar beriladi!")
    )


def shown_id(o):
    return o.get("id") or o.get("provider_order_id")


def is_blocked(uid):
    if uid == OWNER_ID:
        return False
    return bool(db_data["users"].get(str(uid), {}).get("blocked"))


def fmt_money(v):
    return f"{v:,.0f}"


def price_line(rate_uzs):
    return f"{fmt_money(rate_uzs)} so'm ({round(rate_uzs, 2)} UZS)"


def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


def grid(buttons, per_row=2):
    return [buttons[i:i + per_row] for i in range(0, len(buttons), per_row)]


def rename_network(old, new):
    db_data["services"] = {(new if k == old else k): v for k, v in db_data["services"].items()}
    for k in [k for k in db_data["items"] if k.startswith(f"{old}|")]:
        db_data["items"][f"{new}|{k[len(old) + 1:]}"] = db_data["items"].pop(k)
    ns = db_data["ui"]["net_styles"]
    if old in ns:
        ns[new] = ns.pop(old)
    cs = db_data["ui"]["cat_styles"]
    for k in [k for k in cs if k.startswith(f"{old}|")]:
        cs[f"{new}|{k[len(old) + 1:]}"] = cs.pop(k)
    qs_sort_networks()   # yangi nom TEKIN/BEPUL bo'lsa — eng pastga tushadi


def rename_category(net, ci, new):
    cats = db_data["services"][net]
    old = cats[ci]
    cats[ci] = new
    old_k, new_k = item_key(net, old), item_key(net, new)
    if old_k in db_data["items"]:
        db_data["items"][new_k] = db_data["items"].pop(old_k)
    cs = db_data["ui"]["cat_styles"]
    if old_k in cs:
        cs[new_k] = cs.pop(old_k)


def back_btn(cb):
    return [ibtn("back", cb)]


async def safe_edit(message, text, reply_markup=None, parse_mode=None, **kw):
    try:
        await message.edit_text(text, reply_markup=reply_markup, parse_mode=parse_mode, **kw)
    except Exception:
        pass


# ---------------------------------------------------------------- API CALLS
async def api_post(url, payload):
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, data=payload) as resp:
            if resp.status != 200:
                return False, f"HTTP Error: {resp.status}"
            try:
                return True, await resp.json(content_type=None)
            except Exception:
                return False, "Provayder noto'g'ri javob qaytardi"


async def fetch_api_balance(url: str, key: str):
    try:
        ok, data = await api_post(url, {"key": key, "action": "balance"})
        if not ok:
            return False, data, None
        if isinstance(data, dict):
            if "balance" in data:
                return True, data.get("balance"), data.get("currency", "USD")
            if "error" in data:
                return False, data.get("error"), None
        return False, "Noma'lum javob", None
    except Exception as e:
        return False, str(e), None


async def fetch_api_services(url: str, key: str):
    try:
        ok, data = await api_post(url, {"key": key, "action": "services"})
        if not ok:
            return False, data
        if isinstance(data, list):
            return True, data
        if isinstance(data, dict) and "error" in data:
            return False, data["error"]
        return False, "Noma'lum javob"
    except Exception as e:
        return False, str(e)


# ---------------------------------------------------------------- XIZMAT TAVSIFI (provayder saytidan)
_svc_cache = {}  # api_url -> (vaqt, {sid: xizmat})
SVC_CACHE_TTL = 600  # sekund: provayder xizmatlar ro'yxati 10 daqiqa eslab qolinadi
DESC_KEYS = ("description", "desc", "Description", "Desc", "info", "details", "note", "notes")


def clean_desc(text):
    text = re.sub(r"(?i)<\s*br\s*/?\s*>|</\s*(p|div|li)\s*>", "\n", str(text))
    text = re.sub(r"<[^>]+>", "", text)
    text = unescape(text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


async def provider_service_info(it):
    api = find_api_by_url(it.get("api_url"))
    if not api:
        return None
    now = time.time()
    c = _svc_cache.get(api["url"])
    if not c or now - c[0] > SVC_CACHE_TTL:
        ok, services = await fetch_api_services(api["url"], api["key"])
        if ok:
            c = (now, {str(x.get("service")): x for x in services if isinstance(x, dict)})
            _svc_cache[api["url"]] = c
        elif not c:
            return None
    return c[1].get(str(it.get("sid")))


async def service_description(it):
    """Avval admin qo'lda yozgan tavsif, bo'lmasa provayder saytidagi tavsif. Yo'q bo'lsa bo'sh qaytadi."""
    manual = str(it.get("desc") or "").strip()
    if manual:
        return manual[:1500]
    try:
        info = await asyncio.wait_for(provider_service_info(it), timeout=8)
    except Exception:
        return ""
    if not info:
        return ""
    for k in DESC_KEYS:
        v = info.get(k)
        if isinstance(v, str) and clean_desc(v):
            return clean_desc(v)[:1500]
    return ""


def to_uzs(rate, currency):
    rate = float(rate)
    if str(currency).upper() != "UZS":
        rate *= USD_TO_UZS
    return round(rate * PRICE_MARKUP, 2)


# ---------------------------------------------------------------- KEYBOARDS
MAIN_KEYS = ["services", "orders", "account", "deposit", "earn", "hamkorlik", "guide", "support"]
INNER_KEYS = ["buy", "confirm", "cancel", "back"]
EXTRA_KEYS = ["search"]
BTN_KEYS = MAIN_KEYS + INNER_KEYS + EXTRA_KEYS
INFO_KEYS = ["guide", "support", "hamkorlik"]
BTN_DEFAULTS = {
    "services": "🌐  Xizmatlar  🌐",
    "orders": "📦 Buyurtmalarim",
    "account": "💳 Hisobim",
    "deposit": "💰 Pul kiritish",
    "earn": "🔗 Pul yeg'ish",
    "hamkorlik": "🤝 Hamkorlik dasturi",
    "guide": "📖 Qo'llanma",
    "support": "🆘 Qo'llab-quvvatlash",
    "buy": "🛒 Buyurtma berish",
    "confirm": "✅ Tasdiqlash",
    "cancel": "❌ Bekor qilish",
    "back": "⏪ Orqaga",
    "search": "🔍 Qidiruv",
}
BTN_DEFAULT_STYLE = {"buy": "success", "confirm": "success", "cancel": "danger", "search": "primary"}
INFO_DEFAULTS = {
    "guide": (
        "📖 Qo'llanma\n\n"
        "1️⃣ 🌐 Xizmatlar bo'limidan kerakli xizmatni tanlang.\n"
        "2️⃣ Havola va miqdorni yuboring.\n"
        "3️⃣ Buyurtmani tasdiqlang.\n\n"
        "Buyurtma bajarilgach sizga xabar keladi."
    ),
    "support": (
        "🆘 Qo'llab-quvvatlash\n\n"
        "Savol va muammolar bo'yicha admin bilan bog'laning."
    ),
    "hamkorlik": (
        "🤝 Hamkorlik dasturi\n\n"
        "Bu bo'lim tez orada ishga tushadi. Yangiliklardan xabardor bo'lish uchun "
        "kuzatib boring!"
    ),
}
COLOR_LABELS = {None: "⚪ Oddiy", "primary": "🔵 Ko'k", "success": "🟢 Yashil", "danger": "🔴 Qizil"}
COLOR_CB = {"none": None, "primary": "primary", "success": "success", "danger": "danger"}
RESERVED_TEXTS = {
    "Boshqaruv 🗄️", "🚀 Xizmat ulash", "🛍 Xizmatlar", "🔑 API boshqaruvi",
    "👤 Foydalanuvchilar", "🔘 Bot tugmalari", "💸 Referal/Bonus", "💳 To'lov tizimlar", "🛒 Buyurtmalar", "📨 Xabar yuborish", "📊 Statistika", "📢 Majburiy a'zolik", "📡 Buyurtma kanali", "💹 Narx ustamasi", "➕ Tekin Xizmatlar Qo'shish", "Xizmat O'chirish 🗑", "🔙 Orqaga",
}


def sk(style):
    return {"style": style} if style else {}


def btn_cfg(key):
    return db_data["ui"]["buttons"].get(key, {})


def btn_text(key):
    return btn_cfg(key).get("text") or BTN_DEFAULTS[key]


def btn_style(key):
    cfg = btn_cfg(key)
    if "style" in cfg:
        return cfg["style"]
    return BTN_DEFAULT_STYLE.get(key)


def is_btn(text, key):
    return text == btn_text(key) or text == BTN_DEFAULTS[key] or text in btn_cfg(key).get("aliases", [])


def main_button(key):
    return KeyboardButton(text=btn_text(key), **sk(btn_style(key)))


def ibtn(key, cb):
    # ichki (inline) tugma: nom, rang va (bo'lsa) premium emoji ikonkasi
    cfg = btn_cfg(key)
    kw = sk(btn_style(key))
    label = cfg.get("label") or btn_text(key)
    if cfg.get("label") and cfg.get("emoji_id"):
        kw["icon_custom_emoji_id"] = cfg["emoji_id"]
    return InlineKeyboardButton(text=label, callback_data=cb, **kw)


def resolve_style(ck, default):
    if ck is None:
        return default
    return COLOR_CB.get(ck, default)


def net_style(net):
    return resolve_style(db_data["ui"]["net_styles"].get(net), "success")


def ui_default_style(name):
    """Admin panelda tanlangan umumiy rang (bo'lim / xizmat). Standart: ko'k."""
    return COLOR_CB.get(db_data["ui"].get(name, "primary"), "primary")   # "none" -> None (oddiy)


def cat_style(net, cat):
    return resolve_style(db_data["ui"]["cat_styles"].get(f"{net}|{cat}"), ui_default_style("def_cat_style"))


def srv_style(it):
    return resolve_style(it.get("style"), ui_default_style("def_srv_style"))


def get_admin_rec(uid):
    for a in db_data.get("admins", []):
        if a.get("id") == uid:
            return a
    return None


ACTION_LOG_LIMIT = 500  # data.json shishib ketmasligi uchun faqat oxirgi shuncha harakat saqlanadi


def admin_display_name(uid):
    if uid == OWNER_ID:
        return "👑 Asosiy admin"
    a = get_admin_rec(uid)
    return a["name"] if a else str(uid)


def log_action(admin_id, action, details=""):
    """Admin harakatini jurnalga yozadi (👮 Adminlar → 📜 Harakatlar jurnali'da ko'rinadi)."""
    st = db_data["settings"]
    st["last_action_id"] = (st.get("last_action_id", 0) or 0) + 1
    db_data["actions"].append({
        "id": st["last_action_id"],
        "admin_id": admin_id,
        "admin_name": admin_display_name(admin_id),
        "action": action,
        "details": details,
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    })
    if len(db_data["actions"]) > ACTION_LOG_LIMIT:
        db_data["actions"] = db_data["actions"][-ACTION_LOG_LIMIT:]


def is_admin(uid):
    """Asosiy admin (OWNER_ID) yoki qo'shilgan yordamchi adminlardan biri."""
    return uid == OWNER_ID or get_admin_rec(uid) is not None


def has_perm(uid, key):
    """Berilgan admin panel bo'limiga (key) shu foydalanuvchining kirish huquqi bormi."""
    if uid == OWNER_ID:
        return True
    a = get_admin_rec(uid)
    return bool(a and a.get("perms", {}).get(key))


def build_kb(uid):
    rest_keys = [k for k in MAIN_KEYS if k != "services"]
    rest_btns = [main_button(k) for k in rest_keys]
    rows = [[main_button("services")]]
    rows += [rest_btns[i:i + 2] for i in range(0, len(rest_btns), 2)]
    if is_admin(uid):
        rows.append([KeyboardButton(text="Boshqaruv 🗄️", **sk("primary"))])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


admin_panel_keyboard = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🛍 Xizmatlar"), KeyboardButton(text="🔑 API boshqaruvi")],
        [KeyboardButton(text="👤 Foydalanuvchilar"), KeyboardButton(text="🔘 Bot tugmalari")],
        [KeyboardButton(text="💸 Referal/Bonus"), KeyboardButton(text="💳 To'lov tizimlar")],
        [KeyboardButton(text="🛒 Buyurtmalar"), KeyboardButton(text="📨 Xabar yuborish")],
        [KeyboardButton(text="📊 Statistika"), KeyboardButton(text="📢 Majburiy a'zolik")],
        [KeyboardButton(text="📡 Buyurtma kanali"), KeyboardButton(text="💹 Narx ustamasi")],
        [KeyboardButton(text="🛡 Anti-spam"), KeyboardButton(text="📚 Ichki FAQ")],
        [KeyboardButton(text="➕ Tekin Xizmatlar Qo'shish"), KeyboardButton(text="Xizmat O'chirish 🗑")],
        [KeyboardButton(text="🔙 Orqaga", **sk("danger"))],
    ],
    resize_keyboard=True,
)


# ---------------------------------------------------------------- ADMIN PANEL TUGMALARI (sozlanadigan)
ADMIN_KEYS = [
    "adm_quick_setup",
    "adm_services", "adm_api", "adm_users", "adm_bot_btns", "adm_admin_btns",
    "adm_referral", "adm_payment", "adm_orders", "adm_broadcast", "adm_stats",
    "adm_forced", "adm_channel", "adm_markup", "adm_antispam", "adm_faq", "adm_free_add", "adm_free_del",
    "adm_admins", "adm_backup", "adm_back",
]
# Yordamchi adminlarga BERISH MUMKIN bo'lgan bo'limlar (Adminlar bo'limi va Zaxira nusxa —
# ular faqat asosiy admin (OWNER_ID) boshqaradi, chunki data.json'da barcha maxfiy ma'lumot bor).
ADMIN_ASSIGNABLE_KEYS = [k for k in ADMIN_KEYS if k not in ("adm_back", "adm_admins", "adm_backup")]
ADMIN_BTN_DEFAULTS = {
    "adm_quick_setup": "🚀 Xizmat ulash",
    "adm_services": "🛍 Xizmatlar",
    "adm_api": "🔑 API boshqaruvi",
    "adm_users": "👤 Foydalanuvchilar",
    "adm_bot_btns": "🔘 Bot tugmalari",
    "adm_admin_btns": "🔘 Admin tugmalari",
    "adm_referral": "💸 Referal/Bonus",
    "adm_payment": "💳 To'lov tizimlar",
    "adm_orders": "🛒 Buyurtmalar",
    "adm_broadcast": "📨 Xabar yuborish",
    "adm_stats": "📊 Statistika",
    "adm_forced": "📢 Majburiy a'zolik",
    "adm_channel": "📡 Buyurtma kanali",
    "adm_markup": "💹 Narx ustamasi",
    "adm_antispam": "🛡 Anti-spam",
    "adm_faq": "📚 Ichki FAQ",
    "adm_free_add": "➕ Tekin Xizmatlar Qo'shish",
    "adm_free_del": "Xizmat O'chirish 🗑",
    "adm_admins": "👮 Adminlar",
    "adm_backup": "💾 Zaxira",
    "adm_back": "🔙 Orqaga",
}
ADMIN_BTN_DEFAULT_STYLE = {k: "primary" for k in ADMIN_KEYS if k != "adm_back"}
ADMIN_BTN_DEFAULT_STYLE["adm_back"] = "danger"
ADMIN_BTN_DEFAULT_STYLE["adm_quick_setup"] = "success"
ADMIN_RESERVED_TEXTS = {"Boshqaruv 🗄️"}


def admin_btn_cfg(key):
    return db_data["ui"]["admin_buttons"].get(key, {})


def admin_btn_text(key):
    return admin_btn_cfg(key).get("text") or ADMIN_BTN_DEFAULTS[key]


def admin_btn_style(key):
    cfg = admin_btn_cfg(key)
    if "style" in cfg:
        return cfg["style"]
    return ADMIN_BTN_DEFAULT_STYLE.get(key)


def is_admin_btn(text, key):
    return text == admin_btn_text(key) or text == ADMIN_BTN_DEFAULTS[key] or text in admin_btn_cfg(key).get("aliases", [])


def admin_main_button(key):
    return KeyboardButton(text=admin_btn_text(key), **sk(admin_btn_style(key)))


def has_connected_services():
    """Botga hech bo'lmasa 1 ta xizmat ulanganmi (haqiqiy xizmat, faqat tarmoq/bo'lim emas)."""
    return any(db_data.get("items", {}).values())


def build_admin_kb(uid):
    """Asosiy admin uchun — barcha bo'limlar. Yordamchi admin uchun — faqat ruxsat berilganlari."""
    owner = (uid == OWNER_ID)

    def ok(key):
        return owner or has_perm(uid, key)

    rows = []
    if ok("adm_quick_setup"):
        rows.append([admin_main_button("adm_quick_setup")])
    pair_list = [
        ("adm_services", "adm_api"),
        ("adm_users", "adm_bot_btns"),
        ("adm_admin_btns", "adm_referral"),
        ("adm_payment", "adm_orders"),
        ("adm_broadcast", "adm_stats"),
        ("adm_forced", "adm_channel"),
    ]
    for a, b in pair_list:
        row = [admin_main_button(k) for k in (a, b) if ok(k)]
        if row:
            rows.append(row)
    row = [admin_main_button(k) for k in ("adm_markup", "adm_antispam") if ok(k)]
    if row:
        rows.append(row)
    row = [admin_main_button(k) for k in ("adm_faq",) if ok(k)]
    if row:
        rows.append(row)
    row = [admin_main_button(k) for k in ("adm_free_add", "adm_free_del") if ok(k)]
    if row:
        rows.append(row)
    if owner:   # "👮 Adminlar" va "💾 Zaxira" bo'limlarini faqat asosiy admin ko'radi va boshqaradi
        rows.append([admin_main_button("adm_admins")])
        rows.append([admin_main_button("adm_backup")])
    rows.append([admin_main_button("adm_back")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def _admin_label(key):
    return " ".join(admin_btn_text(key).split())


def admin_buttons_home_text():
    return (
        "🔘 <b>Admin tugmalari</b> — boshqaruv panelingizning yuzi shu yerda yasaladi!\n\n"
        "<blockquote>✨ Har bir admin panel tugmasi nomini o'zgartiring, rangini tanlang.\n\n"
        "💎 Premium emoji yuborsangiz — tugmada aynan o'sha chiqadi.</blockquote>"
    )


def admin_buttons_home_markup():
    rows = grid([
        InlineKeyboardButton(text=f"✏️ {_admin_label(k)}", callback_data=f"abt_{k}", **sk(admin_btn_style(k)))
        for k in ADMIN_KEYS
    ])
    rows.append([InlineKeyboardButton(text="•---•---•---•---•---•---•---•---•---•---•", callback_data="noop", **sk("primary"))])
    rows.append([InlineKeyboardButton(text="🔸 BEKOR QILISH 🔸", callback_data="abt_delete_msg", style="danger")])
    return kb(rows)


def admin_button_edit_view(key):
    cur = admin_btn_style(key)
    text = (
        "🔘 <b>Tugma</b> ✏️\n\n"
        f"<b>Nomi:</b> {escape(admin_btn_text(key))}\n"
        f"<b>Rangi:</b> {COLOR_LABELS[cur]}\n\n"
        "🎨 Rangni quyidan tanlang:"
    )

    def color_btn(ck):
        st = COLOR_CB[ck]
        label = COLOR_LABELS[st]
        if st == cur:
            label = "✅ " + label
        return InlineKeyboardButton(text=label, callback_data=f"abt_col_{key}_{ck}", **sk(st))

    rows = [
        [InlineKeyboardButton(text="✏️ Nomini o'zgartirish", callback_data=f"abt_ren_{key}")],
        [color_btn("none"), color_btn("primary")],
        [color_btn("success"), color_btn("danger")],
        [InlineKeyboardButton(text="↩️ Asliga qaytarish", callback_data=f"abt_rst_{key}")],
        back_btn("abt_home"),
    ]
    return text, kb(rows)


def set_admin_button_name(key, text, emoji_id, label):
    cfg = db_data["ui"]["admin_buttons"].setdefault(key, {})
    aliases = set(cfg.get("aliases", []))
    old = admin_btn_text(key)
    if old != text:
        aliases.add(old)
    aliases.discard(text)
    cfg["aliases"] = sorted(aliases)
    cfg["text"] = text
    cfg["emoji_id"] = emoji_id
    cfg["label"] = label


def reset_admin_button(key):
    cfg = admin_btn_cfg(key)
    aliases = set(cfg.get("aliases", []))
    if cfg.get("text"):
        aliases.add(cfg["text"])
    aliases.discard(ADMIN_BTN_DEFAULTS[key])
    db_data["ui"]["admin_buttons"][key] = {"aliases": sorted(aliases)}


@dp.message(lambda m: bool(m.text) and is_admin_btn(m.text, "adm_admin_btns"))
async def admin_buttons_menu_handler(message: types.Message, state: FSMContext):
    await state.clear()
    if has_perm(message.from_user.id, "adm_admin_btns"):
        await message.answer(admin_buttons_home_text(), reply_markup=admin_buttons_home_markup(), parse_mode="HTML")


@dp.callback_query(F.data == "abt_home")
async def admin_buttons_home_cb(call: types.CallbackQuery, state: FSMContext):
    if is_admin(call.from_user.id):
        await state.clear()
        await safe_edit(call.message, admin_buttons_home_text(), admin_buttons_home_markup(), parse_mode="HTML")
        await call.answer()


@dp.callback_query(F.data.in_({f"abt_{k}" for k in ADMIN_KEYS}))
async def admin_button_view_cb(call: types.CallbackQuery, state: FSMContext):
    if is_admin(call.from_user.id):
        await state.clear()
        key = call.data[len("abt_"):]
        text, markup = admin_button_edit_view(key)
        await safe_edit(call.message, text, markup, parse_mode="HTML")
        await call.answer()


@dp.callback_query(F.data.startswith("abt_col_"))
async def admin_button_color_cb(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    rest = call.data[len("abt_col_"):]
    key, ck = rest.rsplit("_", 1)
    if key not in ADMIN_KEYS or ck not in COLOR_CB:
        await call.answer("Noma'lum tugma", show_alert=True)
        return
    db_data["ui"]["admin_buttons"].setdefault(key, {})["style"] = COLOR_CB[ck]
    save_data(db_data)
    text, markup = admin_button_edit_view(key)
    await safe_edit(call.message, text, markup, parse_mode="HTML")
    await call.answer("🎨 Rang o'zgartirildi")


@dp.callback_query(F.data.startswith("abt_ren_"))
async def admin_button_rename_start(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    key = call.data[len("abt_ren_"):]
    if key not in ADMIN_KEYS:
        await call.answer("Noma'lum tugma", show_alert=True)
        return
    await state.set_state(AdminState.waiting_for_admin_btn_name)
    await state.update_data(key=key)
    await safe_edit(
        call.message,
        f"✏️ [{admin_btn_text(key)}] tugmasi uchun yangi nom yuboring:\n\nPremium emoji bilan yuborsangiz, uning ID si saqlanadi.",
        kb([back_btn(f"abt_{key}")]),
    )
    await call.answer()


@dp.callback_query(F.data.startswith("abt_rst_"))
async def admin_button_reset_cb(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    key = call.data[len("abt_rst_"):]
    if key not in ADMIN_KEYS:
        await call.answer("Noma'lum tugma", show_alert=True)
        return
    reset_admin_button(key)
    save_data(db_data)
    text, markup = admin_button_edit_view(key)
    await safe_edit(call.message, text, markup, parse_mode="HTML")
    await call.answer("↩️ Asliga qaytarildi")


@dp.message(StateFilter(AdminState.waiting_for_admin_btn_name))
async def process_admin_button_name(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    d = await state.get_data()
    key = d.get("key")
    if key not in ADMIN_KEYS:
        await state.clear()
        return
    back = kb([back_btn(f"abt_{key}")])
    orig = message.text or ""
    new = orig.strip()
    if not new:
        await message.answer("❌ Nom bo'sh bo'lmasin:", reply_markup=back)
        return
    if len(new) > 40:
        await message.answer("❌ Nom juda uzun (40 belgigacha):", reply_markup=back)
        return
    others = [k for k in ADMIN_KEYS if k != key]
    taken = {admin_btn_text(k) for k in others} | {ADMIN_BTN_DEFAULTS[k] for k in others} | ADMIN_RESERVED_TEXTS
    if new in taken:
        await message.answer("❌ Bu nom band. Boshqa nom yuboring:", reply_markup=back)
        return

    emoji_id = None
    label = None
    for e in (message.entities or []):
        if e.type == "custom_emoji":
            emoji_id = e.custom_emoji_id
            if e.offset == 0:
                rest = orig.encode("utf-16-le")[e.length * 2:].decode("utf-16-le").strip()
                if rest:
                    label = rest
            break

    set_admin_button_name(key, new, emoji_id, label)
    save_data(db_data)
    await state.clear()
    text, markup = admin_button_edit_view(key)
    await message.answer("✅ Tugma nomi yangilandi!\n\n" + text, reply_markup=markup, parse_mode="HTML")


def main_kb(uid):
    return build_kb(uid)


def get_user_services_inline():
    n = nets()
    if not n:
        return None
    rows = grid([InlineKeyboardButton(text=name, callback_data=f"u_net_{i}", **sk(net_style(name))) for i, name in enumerate(n)])
    rows.append([ibtn("search", "u_search_start")])
    return kb(rows)


def get_admin_services_inline():
    rows = grid([InlineKeyboardButton(text=name, callback_data=f"a_net_{i}", **sk(net_style(name))) for i, name in enumerate(nets())])
    rows.append([
        InlineKeyboardButton(text="➕ Qo'shish", callback_data="add_social_network"),
        InlineKeyboardButton(text="➖ Ayirish", callback_data="delete_social_network"),
    ])
    return kb(rows)


# ---------------------------------------------------------------- START / MENU
async def register_user(tg_user):
    uid = str(tg_user.id)
    if uid in db_data["users"]:
        return
    _newly_registered.add(tg_user.id)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    db_data["users"][uid] = {
        "balance": 0,
        "deposited": 0,
        "blocked": False,
        "referrals": 0,
        "last_bonus_date": None,
        "info": {
            "first_name": tg_user.first_name,
            "last_name": tg_user.last_name,
            "username": tg_user.username,
            "language_code": tg_user.language_code,
            "is_premium": bool(getattr(tg_user, "is_premium", False)),
            "joined": now,
        },
    }
    save_data(db_data)
    if tg_user.id == OWNER_ID:
        return

    bio = None
    try:
        chat = await bot.get_chat(tg_user.id)
        bio = getattr(chat, "bio", None)
    except Exception:
        pass

    text = (
        "🆕 Yangi foydalanuvchi qo'shildi!\n\n"
        f"👤 Ism: {tg_user.first_name or '—'}\n"
        f"👥 Familiya: {tg_user.last_name or '—'}\n"
        f"🔗 Username: {('@' + tg_user.username) if tg_user.username else '—'}\n"
        f"🆔 ID: {tg_user.id}\n"
        f"🌐 Til: {tg_user.language_code or '—'}\n"
        f"💎 Premium: {'Ha' if getattr(tg_user, 'is_premium', False) else 'Yoq'}\n"
        f"📝 Bio: {bio or '—'}\n"
        f"📅 Sana: {now}\n\n"
        f"👥 Jami foydalanuvchilar: {len(db_data['users'])} ta"
    )
    markup = kb([[InlineKeyboardButton(text="👤 Profilga o'tish", url=f"tg://user?id={tg_user.id}")]])

    sent = False
    try:
        photos = await bot.get_user_profile_photos(tg_user.id, limit=1)
        if photos.total_count > 0:
            await bot.send_photo(OWNER_ID, photos.photos[0][-1].file_id, caption=text, reply_markup=markup)
            sent = True
    except Exception:
        pass
    if not sent:
        try:
            await bot.send_message(OWNER_ID, text, reply_markup=markup)
        except Exception:
            try:
                await bot.send_message(OWNER_ID, text)
            except Exception as e:
                print("Adminga xabar yuborilmadi:", e)


class RegisterMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user and is_blocked(user.id):
            # bloklangan foydalanuvchiga hech qanday javob berilmaydi
            if isinstance(event, types.CallbackQuery):
                try:
                    await event.answer()
                except Exception:
                    pass
            return None
        if user and not user.is_bot:
            try:
                await register_user(user)
            except Exception as e:
                print("Ro'yxatga olishda xato:", e)
            if await force_sub_gate(event, user):
                return None  # majburiy kanallarga a'zo bo'lmagan — botdan foydalana olmaydi
        return await handler(event, data)


dp.message.outer_middleware(RegisterMiddleware())
dp.callback_query.outer_middleware(RegisterMiddleware())


async def process_referral(message: types.Message):
    uid = message.from_user.id
    if uid not in _newly_registered:
        return
    _newly_registered.discard(uid)
    parts = (message.text or "").split(maxsplit=1)
    payload = parts[1].strip() if len(parts) > 1 else ""
    if not payload.isdigit():
        return
    ref_id = int(payload)
    ref_uid = str(ref_id)
    if ref_id == uid or ref_uid not in db_data["users"]:
        return
    ref_u = db_data["users"][ref_uid]
    bonus = db_data["settings"].get("referral_bonus", 0)
    ref_u["referrals"] = ref_u.get("referrals", 0) + 1
    if bonus > 0:
        ref_u["balance"] = ref_u.get("balance", 0) + bonus
    new_uid = str(uid)
    if new_uid in db_data["users"]:
        db_data["users"][new_uid]["referred_by"] = ref_uid   # kim kimni taklif qilganini bilish uchun
    db_data.setdefault("referral_log", []).append({
        "referrer": ref_uid,
        "referred": new_uid,
        "bonus": bonus,
        "date": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    })
    save_data(db_data)
    note = "🎉 Sizning referal havolangiz orqali yangi foydalanuvchi qo'shildi!"
    if bonus > 0:
        note += f"\n💰 Balansingizga {fmt_money(bonus)} so'm qo'shildi.\n👛 Jami: {fmt_money(ref_u['balance'])} so'm"
    await notify_user(ref_id, note)


@dp.message(CommandStart())
async def start_handler(message: types.Message, state: FSMContext):
    await state.clear()
    get_user(message.from_user.id)
    save_data(db_data)
    await process_referral(message)
    await message.reply("🖥️ Asosiy menyudasiz", reply_markup=main_kb(message.from_user.id))


@dp.message(lambda m: bool(m.text) and is_admin_btn(m.text, "adm_back"))
async def back_handler(message: types.Message, state: FSMContext):
    await state.clear()
    await message.reply("🖥️ Asosiy menyudasiz", reply_markup=main_kb(message.from_user.id))


# ---------------------------------------------------------------- ADMIN: ADMINLAR BOSHQARUVI (YORDAMCHI ADMINLAR)
def admins_home_text():
    n = len(db_data["admins"])
    return (
        "🛡️ Adminlar boshqaruvi\n\n"
        f"👮 Jami adminlar: {n} ta\n\n"
        "> Bu bo'limni faqat siz (asosiy admin) boshqarasiz.\n"
        "> Admin qo'shing, ruxsatlarini belgilang — har admin faqat siz ruxsat bergan bo'limlarni ishlata oladi."
    )


def admins_home_markup():
    return kb([
        [InlineKeyboardButton(text="➕ Admin qo'shish", callback_data="adm_admins_add")],
        [InlineKeyboardButton(text="📋 Adminlar ro'yxati", callback_data="adm_admins_list")],
        [InlineKeyboardButton(text="🗑 Adminni o'chirish", callback_data="adm_admins_del")],
        [InlineKeyboardButton(text="📜 Harakatlar jurnali", callback_data="adm_log_1")],
    ])


ADM_LOG_PER_PAGE = 8


def admin_log_view(page):
    actions = list(reversed(db_data["actions"]))  # yangilari birinchi
    pages = max(1, (len(actions) + ADM_LOG_PER_PAGE - 1) // ADM_LOG_PER_PAGE)
    page = min(max(page, 1), pages)
    chunk = actions[(page - 1) * ADM_LOG_PER_PAGE: page * ADM_LOG_PER_PAGE]

    blocks = [f"📜 <b>Harakatlar jurnali</b> — jami {len(actions)} ta"]
    if not chunk:
        blocks.append("⚠️ Hali hech qanday harakat qayd etilmagan.")
    for a in chunk:
        try:
            dt = datetime.strptime(a["time"], "%Y-%m-%d %H:%M:%S").strftime("%d.%m.%Y %H:%M")
        except Exception:
            dt = a.get("time", "—")
        line = f"🕒 {dt} — <b>{escape(a.get('admin_name', ''))}</b>\n{escape(a.get('action', ''))}"
        if a.get("details"):
            line += f"\n<i>{escape(a['details'])}</i>"
        blocks.append(line)
    text = "\n\n".join(blocks)

    nav = []
    if page > 1:
        nav.append(InlineKeyboardButton(text="⬅️ Oldingi", callback_data=f"adm_log_{page - 1}"))
    if pages > 1:
        nav.append(InlineKeyboardButton(text=f"{page}/{pages}", callback_data="adm_log_noop"))
    if page < pages:
        nav.append(InlineKeyboardButton(text="Keyingi ➡️", callback_data=f"adm_log_{page + 1}"))
    rows = [nav] if nav else []
    rows.append([ibtn("back", "adm_admins_home")])
    return text, kb(rows)


@dp.callback_query(F.data.regexp(r"^adm_log_\d+$"))
async def admin_log_cb(call: types.CallbackQuery, state: FSMContext):
    if call.from_user.id != OWNER_ID:
        await call.answer()
        return
    await state.clear()
    page = int(call.data.rsplit("_", 1)[1])
    text, markup = admin_log_view(page)
    await safe_edit(call.message, text, markup, parse_mode="HTML")
    await call.answer()


@dp.callback_query(F.data == "adm_log_noop")
async def admin_log_noop_cb(call: types.CallbackQuery):
    await call.answer()


@dp.message(lambda m: bool(m.text) and is_admin_btn(m.text, "adm_admins"))
async def admins_menu_handler(message: types.Message, state: FSMContext):
    await state.clear()
    if message.from_user.id == OWNER_ID:
        await message.answer(admins_home_text(), reply_markup=admins_home_markup())


@dp.callback_query(F.data == "adm_admins_home")
async def admins_home_cb(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    if call.from_user.id != OWNER_ID:
        return
    await safe_edit(call.message, admins_home_text(), admins_home_markup())
    await call.answer()


@dp.callback_query(F.data == "adm_admins_add")
async def admins_add_start(call: types.CallbackQuery, state: FSMContext):
    if call.from_user.id != OWNER_ID:
        return
    await state.set_state(AdminState.waiting_for_new_admin_id)
    await safe_edit(
        call.message,
        "🆔 Yangi admin Telegram ID sini kiriting:\n\n"
        "Foydalanuvchi avval botdan foydalangan bo'lishi shart.",
        kb([[ibtn("cancel", "adm_admins_home")]]),
    )
    await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_new_admin_id))
async def process_new_admin_id(message: types.Message, state: FSMContext):
    if message.from_user.id != OWNER_ID:
        return
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer(
            "❌ Faqat raqamlardan iborat Telegram ID kiriting:",
            reply_markup=kb([[ibtn("cancel", "adm_admins_home")]]),
        )
        return
    new_id = int(raw)
    if new_id == OWNER_ID:
        await message.answer(
            "❌ Bu ID allaqachon asosiy admin (sizniki).",
            reply_markup=kb([[ibtn("cancel", "adm_admins_home")]]),
        )
        return
    if get_admin_rec(new_id):
        await message.answer(
            "❌ Bu foydalanuvchi allaqachon admin.",
            reply_markup=kb([[ibtn("cancel", "adm_admins_home")]]),
        )
        return
    user_rec = db_data["users"].get(str(new_id))
    if not user_rec:
        await message.answer(
            "❌ Bu foydalanuvchi hali botdan foydalanmagan.\n\n"
            "Foydalanuvchi avval botga /start bosishi kerak, so'ng qaytadan urinib ko'ring:",
            reply_markup=kb([[ibtn("cancel", "adm_admins_home")]]),
        )
        return
    info = user_rec.get("info", {})
    name = " ".join(x for x in (info.get("first_name"), info.get("last_name")) if x) or f"ID {new_id}"
    db_data["admins"].append({"id": new_id, "name": name, "perms": {}})
    log_action(message.from_user.id, "➕ Admin qo'shdi", f"{name} ({new_id})")
    save_data(db_data)
    await state.clear()
    await message.answer(
        f"✅ {escape(name)} admin qo'shildi!\n"
        f"🆔 {new_id}\n\n"
        "Endi ruxsatlarini belgilang — aks holda hech qaysi bo'limni ocholmaydi.",
        reply_markup=kb([[InlineKeyboardButton(text="⚙️ Ruxsatlarni belgilash", callback_data=f"adm_perm_{new_id}")]]),
    )


@dp.callback_query(F.data == "adm_admins_list")
async def admins_list_cb(call: types.CallbackQuery, state: FSMContext):
    if call.from_user.id != OWNER_ID:
        return
    admins = db_data["admins"]
    if not admins:
        await safe_edit(call.message, "👮 Hali admin qo'shilmagan.", kb([[ibtn("back", "adm_admins_home")]]))
        await call.answer()
        return
    rows = [[InlineKeyboardButton(text=f"👮 {a['name']} — {a['id']}", callback_data=f"adm_admins_view_{a['id']}")] for a in admins]
    rows.append([ibtn("back", "adm_admins_home")])
    await safe_edit(call.message, f"📋 Adminlar ro'yxati ({len(admins)} ta):", kb(rows))
    await call.answer()


def admin_view_text(a):
    perms = a.get("perms", {})
    granted = [ADMIN_BTN_DEFAULTS[k] for k in ADMIN_ASSIGNABLE_KEYS if perms.get(k)]
    perms_line = ("\n".join(f"✅ {p}" for p in granted)) if granted else "— Hozircha hech qaysi bo'limga ruxsat yo'q —"
    return (
        f"👮 {escape(a['name'])}\n"
        f"🆔 {a['id']}\n\n"
        f"<b>Ruxsat berilgan bo'limlar:</b>\n{perms_line}"
    )


def admin_view_markup(uid):
    return kb([
        [InlineKeyboardButton(text="⚙️ Ruxsatlarni belgilash", callback_data=f"adm_perm_{uid}")],
        [InlineKeyboardButton(text="🗑 Adminni o'chirish", callback_data=f"adm_admins_rm_{uid}")],
        [ibtn("back", "adm_admins_list")],
    ])


@dp.callback_query(F.data.startswith("adm_admins_view_"))
async def admins_view_cb(call: types.CallbackQuery, state: FSMContext):
    if call.from_user.id != OWNER_ID:
        return
    uid = int(call.data.replace("adm_admins_view_", ""))
    a = get_admin_rec(uid)
    if not a:
        await call.answer("Topilmadi", show_alert=True)
        return
    await safe_edit(call.message, admin_view_text(a), admin_view_markup(uid), parse_mode="HTML")
    await call.answer()


@dp.callback_query(F.data == "adm_admins_del")
async def admins_del_cb(call: types.CallbackQuery, state: FSMContext):
    if call.from_user.id != OWNER_ID:
        return
    admins = db_data["admins"]
    if not admins:
        await safe_edit(call.message, "👮 Hali admin qo'shilmagan.", kb([[ibtn("back", "adm_admins_home")]]))
        await call.answer()
        return
    rows = [[InlineKeyboardButton(text=f"🗑 {a['name']} — {a['id']}", callback_data=f"adm_admins_rm_{a['id']}")] for a in admins]
    rows.append([ibtn("back", "adm_admins_home")])
    await safe_edit(call.message, "🗑 O'chirish uchun adminni tanlang:", kb(rows))
    await call.answer()


@dp.callback_query(F.data.startswith("adm_admins_rm_"))
async def admins_rm_confirm_cb(call: types.CallbackQuery, state: FSMContext):
    if call.from_user.id != OWNER_ID:
        return
    uid = int(call.data.replace("adm_admins_rm_", ""))
    a = get_admin_rec(uid)
    if not a:
        await call.answer("Topilmadi", show_alert=True)
        return
    await safe_edit(
        call.message,
        f"⚠️ {escape(a['name'])} ({uid}) ni adminlikdan olib tashlamoqchimisiz?",
        kb([
            [InlineKeyboardButton(text="✅ Ha, o'chirish", callback_data=f"adm_admins_rm_do_{uid}", style="danger")],
            [ibtn("back", "adm_admins_list")],
        ]),
    )
    await call.answer()


@dp.callback_query(F.data.startswith("adm_admins_rm_do_"))
async def admins_rm_do_cb(call: types.CallbackQuery, state: FSMContext):
    if call.from_user.id != OWNER_ID:
        return
    uid = int(call.data.replace("adm_admins_rm_do_", ""))
    rm = get_admin_rec(uid)
    db_data["admins"] = [a for a in db_data["admins"] if a["id"] != uid]
    log_action(call.from_user.id, "🗑 Adminni o'chirdi", f"{rm['name']} ({uid})" if rm else str(uid))
    save_data(db_data)
    await safe_edit(call.message, "✅ Admin o'chirildi.", kb([[ibtn("back", "adm_admins_home")]]))
    await call.answer()


def admin_perm_markup(uid):
    a = get_admin_rec(uid)
    perms = a.get("perms", {}) if a else {}
    rows = []
    for key in ADMIN_ASSIGNABLE_KEYS:
        mark = "✅ " if perms.get(key) else "▫️ "
        rows.append([InlineKeyboardButton(text=f"{mark}{ADMIN_BTN_DEFAULTS[key]}", callback_data=f"adm_perm_toggle_{uid}_{key}")])
    rows.append([ibtn("back", f"adm_admins_view_{uid}")])
    return kb(rows)


@dp.callback_query(F.data.startswith("adm_perm_toggle_"))
async def admin_perm_toggle_cb(call: types.CallbackQuery, state: FSMContext):
    if call.from_user.id != OWNER_ID:
        return
    rest = call.data.replace("adm_perm_toggle_", "")
    uid_str, key = rest.split("_", 1)
    uid = int(uid_str)
    a = get_admin_rec(uid)
    if not a or key not in ADMIN_ASSIGNABLE_KEYS:
        await call.answer("Topilmadi", show_alert=True)
        return
    a.setdefault("perms", {})
    a["perms"][key] = not a["perms"].get(key)
    onoff = "yoqdi" if a["perms"][key] else "o'chirdi"
    log_action(call.from_user.id, f"⚙️ Ruxsat {onoff}", f"{a['name']} ({uid}) — {ADMIN_BTN_DEFAULTS.get(key, key)}")
    save_data(db_data)
    await safe_edit(call.message, f"⚙️ {escape(a['name'])} uchun ruxsatlar:\n\nBo'limni bosib yoqing/o'chiring:", admin_perm_markup(uid))
    await call.answer()


@dp.callback_query(F.data.startswith("adm_perm_"))
async def admin_perm_home_cb(call: types.CallbackQuery, state: FSMContext):
    if call.from_user.id != OWNER_ID:
        return
    uid = int(call.data.replace("adm_perm_", ""))
    a = get_admin_rec(uid)
    if not a:
        await call.answer("Topilmadi", show_alert=True)
        return
    await safe_edit(call.message, f"⚙️ {escape(a['name'])} uchun ruxsatlar:\n\nBo'limni bosib yoqing/o'chiring:", admin_perm_markup(uid))
    await call.answer()


# ---------------------------------------------------------------- ADMIN: NARXNI 0 QILISH (BEPUL QILISH)
def zr_items(target):
    """Tanlangan nishon bo'yicha xizmatlar ro'yxati.
    target: 'a' (hammasi) | 'n2' (tarmoq) | 'c2_1' (bo'lim) | 's2_1_3' (bitta xizmat)"""
    kind, nums = target[0], [int(x) for x in target[1:].split("_") if x != ""]
    if kind == "a":
        return [it for lst in db_data["items"].values() for it in lst]
    net = get_net(nums[0]) if nums else None
    if net is None:
        return []
    if kind == "n":
        return [it for k, lst in db_data["items"].items() if k.startswith(f"{net}|") for it in lst]
    cat = get_cat(net, nums[1]) if len(nums) > 1 else None
    if cat is None:
        return []
    items = get_items(net, cat)
    if kind == "c":
        return list(items)
    if kind == "s" and len(nums) > 2 and nums[2] < len(items):
        return [items[nums[2]]]
    return []


def zr_title(target):
    kind, nums = target[0], [int(x) for x in target[1:].split("_") if x != ""]
    if kind == "a":
        return "🌐 Barcha xizmatlar"
    net = get_net(nums[0]) or "?"
    if kind == "n":
        return f"📱 {net} (butun tarmoq)"
    cat = get_cat(net, nums[1]) or "?"
    if kind == "c":
        return f"📂 {net} › {cat} (butun bo'lim)"
    items = get_items(net, cat)
    name = items[nums[2]]["name"] if nums[2] < len(items) else "?"
    return f"📦 {name}"


def zr_home_view():
    ns = nets()
    if not ns:
        return "⚠️ Hozircha xizmatlar yo'q.", None
    rows = grid([InlineKeyboardButton(text=n, callback_data=f"zr_n_{i}", **sk(net_style(n))) for i, n in enumerate(ns)])
    rows.append([InlineKeyboardButton(text="🌐 Hammasi", callback_data="zr_t_a")])
    return "🆓 Qaysinisini 0 qilmoqchisiz?\n\nIjtimoiy tarmoqni tanlang:", kb(rows)


@dp.message(lambda m: bool(m.text) and is_admin_btn(m.text, "adm_free_add"))
async def zr_handler(message: types.Message, state: FSMContext):
    await state.clear()
    if not has_perm(message.from_user.id, "adm_free_add"):
        return
    text, markup = zr_home_view()
    await message.answer(text, reply_markup=markup)


@dp.callback_query(F.data == "zr_home")
async def zr_home_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    text, markup = zr_home_view()
    await safe_edit(call.message, text, markup)
    await call.answer()


@dp.callback_query(F.data.regexp(r"^zr_n_\d+$"))
async def zr_net_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    ni = int(call.data.rsplit("_", 1)[1])
    net = get_net(ni)
    if net is None:
        await call.answer("Topilmadi", show_alert=True)
        return
    cats = db_data["services"].get(net, [])
    rows = [[InlineKeyboardButton(text="📱 Butun tarmoq", callback_data=f"zr_t_n{ni}")]]
    rows += grid([InlineKeyboardButton(text=c, callback_data=f"zr_c_{ni}_{ci}", **sk(cat_style(net, c))) for ci, c in enumerate(cats)])
    rows.append(back_btn("zr_home"))
    await safe_edit(call.message, f"📱 {net}\n\nQaysinisini 0 qilmoqchisiz?", kb(rows))
    await call.answer()


@dp.callback_query(F.data.regexp(r"^zr_c_\d+_\d+$"))
async def zr_cat_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    _, _, ni, ci = call.data.split("_")
    ni, ci = int(ni), int(ci)
    net = get_net(ni)
    cat = get_cat(net, ci) if net else None
    if cat is None:
        await call.answer("Topilmadi", show_alert=True)
        return
    rows = [[InlineKeyboardButton(text="📂 Butun bo'lim", callback_data=f"zr_t_c{ni}_{ci}")]]
    for si, it in enumerate(get_items(net, cat)):
        rows.append([InlineKeyboardButton(
            text=f"{it['name']} — {fmt_money(it['rate'])} so'm", callback_data=f"zr_t_s{ni}_{ci}_{si}",
            **sk(srv_style(it)))])
    rows.append(back_btn(f"zr_n_{ni}"))
    await safe_edit(call.message, f"📂 {net} › {cat}\n\nQaysinisini 0 qilmoqchisiz?", kb(rows))
    await call.answer()


def zr_back_target(target):
    kind, rest = target[0], target[1:]
    if kind == "s":
        ni, ci, _ = rest.split("_")
        return f"zr_c_{ni}_{ci}"
    if kind == "c":
        return f"zr_n_{rest.split('_')[0]}"
    return "zr_home"


@dp.callback_query(F.data.regexp(r"^zr_t_[ancs]"))
async def zr_confirm_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    target = call.data[len("zr_t_"):]
    items = zr_items(target)
    if not items:
        await call.answer("⚠️ Xizmat topilmadi", show_alert=True)
        return
    nonzero = [it for it in items if it.get("rate", 0) > 0]
    backups = [it for it in items if it.get("rate_backup") or it.get("limit_backup")]
    text = (
        f"{zr_title(target)}\n\n"
        f"📦 Xizmatlar: {len(items)} ta\n"
        f"💰 Narxi 0 dan katta: {len(nonzero)} ta\n\n"
        "⚠️ Tanlanganlarning narxi 0 so'm (bepul) bo'ladi.\n"
        "📏 Minimal va maksimal miqdor ikkalasi ham provayder saytidagi minimal miqdorga tenglanadi "
        "(masalan saytda min 100 bo'lsa, botda min 100 va max 100).\n\nDavom etasizmi?"
    )
    rows = [[
        InlineKeyboardButton(text="✅ Ha, 0 qilinsin", callback_data=f"zr_go_{target}", **sk("success")),
        InlineKeyboardButton(text="❌ Bekor", callback_data="zr_home", **sk("danger")),
    ]]
    if backups:
        rows.append([InlineKeyboardButton(
            text=f"↩️ Avvalgi narxga qaytarish ({len(backups)} ta)", callback_data=f"zr_rs_{target}")])
    rows.append(back_btn(zr_back_target(target)))
    await safe_edit(call.message, text, kb(rows))
    await call.answer()


async def zr_provider_min(it):
    """Provayder saytidagi minimal buyurtma miqdori (aniqlanmasa None)."""
    try:
        info = await asyncio.wait_for(provider_service_info(it), timeout=30)
        v = int(float(info.get("min"))) if info else 0
    except Exception:
        return None
    return v if v >= 1 else None


@dp.callback_query(F.data.startswith("zr_go_"))
async def zr_go_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    target = call.data[len("zr_go_"):]
    items = zr_items(target)
    await call.answer()
    await safe_edit(call.message, "⏳ Provayder saytidan minimal miqdor olinmoqda...")
    for it in items:  # eng yangi ma'lumot olinishi uchun keshni tozalaymiz
        _svc_cache.pop(it.get("api_url"), None)
    price_changed = limited = unknown = 0
    for it in items:
        if it.get("rate", 0) > 0:
            it["rate_backup"] = it["rate"]  # keyin qaytarish mumkin bo'lishi uchun
            it["rate"] = 0
            price_changed += 1
        pmin = await zr_provider_min(it)
        if pmin is None:
            unknown += 1
            continue
        if "limit_backup" not in it:
            it["limit_backup"] = [it["min"], it["max"]]
        it["min"] = it["max"] = pmin
        limited += 1
    save_data(db_data)
    text = (
        f"✅ Tayyor!\n\n{zr_title(target)}\n"
        f"💸 Narxi 0 so'm qilindi: {price_changed} ta\n"
        f"📏 Min = Max (saytdagi minimal miqdor): {limited} ta"
    )
    if unknown:
        text += f"\n⚠️ Saytdan minimal miqdor topilmadi: {unknown} ta (ularning miqdori o'zgarmadi)"
    await safe_edit(call.message, text, kb([back_btn("zr_home")]))


@dp.callback_query(F.data.startswith("zr_rs_"))
async def zr_restore_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    target = call.data[len("zr_rs_"):]
    restored = 0
    for it in zr_items(target):
        did = False
        if it.get("rate_backup"):
            it["rate"] = it.pop("rate_backup")
            did = True
        if it.get("limit_backup"):
            it["min"], it["max"] = it.pop("limit_backup")
            did = True
        restored += did
    save_data(db_data)
    await safe_edit(
        call.message,
        f"↩️ Tayyor!\n\n{zr_title(target)}\n💰 {restored} ta xizmat avvalgi narx va miqdoriga qaytarildi.",
        kb([back_btn("zr_home")]),
    )
    await call.answer()


# ---------------------------------------------------------------- ADMIN: XIZMAT / BO'LIM / TARMOQNI O'CHIRISH
def dl_resolve(target):
    """Nishonni tekshiradi: (kind, net, cat, si) yoki None (eskirgan tugma bo'lsa)."""
    kind = target[0]
    nums = [int(x) for x in target[1:].split("_") if x != ""]
    net = get_net(nums[0]) if nums else None
    if net is None:
        return None
    if kind == "n":
        return kind, net, None, None
    cat = get_cat(net, nums[1]) if len(nums) > 1 else None
    if cat is None:
        return None
    if kind == "c":
        return kind, net, cat, None
    if kind == "s" and len(nums) > 2 and nums[2] < len(get_items(net, cat)):
        return kind, net, cat, nums[2]
    return None


def dl_apply(target):
    """O'chirishni bajaradi va o'chirilgan xizmatlar sonini qaytaradi."""
    res = dl_resolve(target)
    if not res:
        return 0
    kind, net, cat, si = res
    ui = db_data["ui"]
    if kind == "n":
        cnt = len(zr_items(target))
        db_data["services"].pop(net, None)
        for k in [k for k in db_data["items"] if k.startswith(f"{net}|")]:
            del db_data["items"][k]
        ui["net_styles"].pop(net, None)
        for k in [k for k in ui["cat_styles"] if k.startswith(f"{net}|")]:
            ui["cat_styles"].pop(k)
    elif kind == "c":
        cnt = len(get_items(net, cat))
        db_data["services"][net].remove(cat)
        db_data["items"].pop(item_key(net, cat), None)
        ui["cat_styles"].pop(f"{net}|{cat}", None)
    else:
        get_items(net, cat).pop(si)
        cnt = 1
    save_data(db_data)
    return cnt


def dl_home_view():
    ns = nets()
    if not ns:
        return "⚠️ Hozircha o'chirish uchun hech narsa yo'q.", None
    rows = grid([InlineKeyboardButton(text=n, callback_data=f"dl_n_{i}", **sk(net_style(n))) for i, n in enumerate(ns)])
    return "🗑 Qaysinisini o'chirmoqchisiz?\n\nIjtimoiy tarmoqni tanlang:", kb(rows)


@dp.message(lambda m: bool(m.text) and is_admin_btn(m.text, "adm_free_del"))
async def dl_handler(message: types.Message, state: FSMContext):
    await state.clear()
    if not has_perm(message.from_user.id, "adm_free_del"):
        return
    text, markup = dl_home_view()
    await message.answer(text, reply_markup=markup)


@dp.callback_query(F.data == "dl_home")
async def dl_home_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    text, markup = dl_home_view()
    await safe_edit(call.message, text, markup)
    await call.answer()


@dp.callback_query(F.data.regexp(r"^dl_n_\d+$"))
async def dl_net_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    ni = int(call.data.rsplit("_", 1)[1])
    net = get_net(ni)
    if net is None:
        await call.answer("Topilmadi", show_alert=True)
        return
    cats = db_data["services"].get(net, [])
    rows = [[InlineKeyboardButton(text="🗑 Butun tarmoq", callback_data=f"dl_t_n{ni}", **sk("danger"))]]
    rows += grid([InlineKeyboardButton(text=c, callback_data=f"dl_c_{ni}_{ci}", **sk(cat_style(net, c))) for ci, c in enumerate(cats)])
    rows.append(back_btn("dl_home"))
    await safe_edit(call.message, f"📱 {net}\n\nQaysinisini o'chirmoqchisiz?", kb(rows))
    await call.answer()


@dp.callback_query(F.data.regexp(r"^dl_c_\d+_\d+$"))
async def dl_cat_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    _, _, ni, ci = call.data.split("_")
    ni, ci = int(ni), int(ci)
    net = get_net(ni)
    cat = get_cat(net, ci) if net else None
    if cat is None:
        await call.answer("Topilmadi", show_alert=True)
        return
    rows = [[InlineKeyboardButton(text="🗑 Butun bo'lim", callback_data=f"dl_t_c{ni}_{ci}", **sk("danger"))]]
    for si, it in enumerate(get_items(net, cat)):
        rows.append([InlineKeyboardButton(
            text=f"{it['name']} — {fmt_money(it['rate'])} so'm", callback_data=f"dl_t_s{ni}_{ci}_{si}",
            **sk(srv_style(it)))])
    rows.append(back_btn(f"dl_n_{ni}"))
    await safe_edit(call.message, f"📂 {net} › {cat}\n\nQaysinisini o'chirmoqchisiz?", kb(rows))
    await call.answer()


def dl_back_target(target):
    kind, rest = target[0], target[1:]
    if kind == "s":
        ni, ci, _ = rest.split("_")
        return f"dl_c_{ni}_{ci}"
    if kind == "c":
        return f"dl_n_{rest.split('_')[0]}"
    return "dl_home"


@dp.callback_query(F.data.regexp(r"^dl_t_[ncs]"))
async def dl_confirm_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    target = call.data[len("dl_t_"):]
    res = dl_resolve(target)
    if not res:
        await call.answer("⚠️ Topilmadi (ro'yxat o'zgargan)", show_alert=True)
        return
    kind, net, _, _ = res
    lines = [zr_title(target), ""]
    if kind == "n":
        lines.append(f"📂 Bo'limlar: {len(db_data['services'].get(net, []))} ta")
    if kind in ("n", "c"):
        lines.append(f"📦 Xizmatlar: {len(zr_items(target))} ta")
    lines += ["", "⚠️ O'chirilgach QAYTARIB BO'LMAYDI!", "Davom etasizmi?"]
    rows = [[
        InlineKeyboardButton(text="✅ Ha, o'chirilsin", callback_data=f"dl_go_{target}", **sk("danger")),
        InlineKeyboardButton(text="◀ Yo'q", callback_data="dl_home"),
    ]]
    rows.append(back_btn(dl_back_target(target)))
    await safe_edit(call.message, "\n".join(lines), kb(rows))
    await call.answer()


@dp.callback_query(F.data.startswith("dl_go_"))
async def dl_go_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    target = call.data[len("dl_go_"):]
    if not dl_resolve(target):
        await call.answer("⚠️ Topilmadi (allaqachon o'chirilgan bo'lishi mumkin)", show_alert=True)
        return
    title = zr_title(target)
    cnt = dl_apply(target)
    await safe_edit(
        call.message,
        f"🗑 O'chirildi!\n\n{title}\n📦 O'chirilgan xizmatlar: {cnt} ta",
        kb([back_btn("dl_home")]),
    )
    await call.answer()


@dp.message(lambda m: bool(m.text) and (is_btn(m.text, "account") or m.text == "💰 Balans"))
async def account_handler(message: types.Message, state: FSMContext):
    await state.clear()
    uid = message.from_user.id
    u = get_user(uid)
    save_data(db_data)
    orders_count = sum(1 for o in db_data["orders"] if o.get("user_id") == uid)
    lines = [
        f"🆔 ID raqamingiz: <code>{uid}</code>",
        f"💵 Balansingiz: {fmt_money(u.get('balance', 0))} so'm",
        f"🌐 Buyurtmalaringiz: {orders_count} ta",
        f"👤 Takliflaringiz soni: {u.get('referrals', 0)} ta",
        f"🎁 Chegirmangiz foizi: {u.get('discount', 0)}%",
        f"💳 Kiritgan pullaringiz: {fmt_money(u.get('deposited', 0))} so'm",
        f"🎉 Siz shu kungacha {fmt_money(u.get('cashback', 0))} so'm keshbek olgansiz",
    ]
    text = "\n\n".join(f"<blockquote>{line}</blockquote>" for line in lines)
    await message.answer(text, parse_mode="HTML")


ORDER_STATUS_UZ = {
    "pending": "⏳ Kutilmoqda",
    "processing": "🔄 Jarayonda",
    "in progress": "🔄 Jarayonda",
    "completed": "✅ Bajarildi",
    "partial": "⚠️ Qisman",
    "canceled": "🚫 Bekor qilindi",
    "cancelled": "🚫 Bekor qilindi",
    "fail": "🚫 Bekor qilindi",
    "failed": "🚫 Bekor qilindi",
    "refunded": "↩️ Qaytarildi",
}


def info_text(key, uid):
    txt = db_data["ui"].get("texts", {}).get(key) or INFO_DEFAULTS[key]
    return txt.replace("{id}", str(uid))


# ---------------------------------------------------------------- BUYURTMALARIM (SAHIFALAB)
ORDERS_PER_PAGE = 5

try:
    from aiogram.types import LinkPreviewOptions
    NO_PREVIEW = {"link_preview_options": LinkPreviewOptions(is_disabled=True)}
except ImportError:
    NO_PREVIEW = {"disable_web_page_preview": True}


def order_status_text(o, raw_status=None):
    st = str(raw_status or o.get("status") or "Pending")
    return ORDER_STATUS_UZ.get(st.lower().strip(), escape(st))


ORDER_PROGRESS_STAGES = ["Boshlangan", "Jarayonda", "Tugallangan"]
ORDER_CANCEL_STATUSES = {"canceled", "cancelled", "fail", "failed", "refunded"}


def order_progress_stage(o, raw_status=None):
    """Buyurtma qaysi bosqichda ekanini qaytaradi: 0=Boshlangan, 1=Jarayonda, 2=Tugallangan, -1=Bekor qilingan."""
    st = str(raw_status or o.get("status") or "pending").lower().strip()
    if st in ORDER_CANCEL_STATUSES:
        return -1
    if st in ("processing", "in progress"):
        return 1
    if st in ("completed", "partial"):
        return 2
    return 0


def order_progress_text(o, raw_status=None):
    stage = order_progress_stage(o, raw_status)
    if stage == -1:
        return "🚫 Boshlangan ➜ 🚫 Jarayonda ➜ ❌ Bekor qilingan"
    parts = []
    for i, name in enumerate(ORDER_PROGRESS_STAGES):
        if i < stage:
            icon = "✅"
        elif i == stage:
            icon = "✅" if name == "Tugallangan" else "🔄"
        else:
            icon = "⬜"
        parts.append(f"{icon} {name}")
    return " ➜ ".join(parts)


def orders_page(uid, page):
    mine = [o for o in db_data["orders"] if o.get("user_id") == uid][::-1]  # yangilari birinchi
    if not mine:
        return None
    total = (len(mine) + ORDERS_PER_PAGE - 1) // ORDERS_PER_PAGE
    page = min(max(page, 1), total)
    chunk = mine[(page - 1) * ORDERS_PER_PAGE: page * ORDERS_PER_PAGE]
    lines = ["📦 <b>Buyurtma idsi — 📋 Holat</b>\n"]
    for o in chunk:
        lines.append(f"<code>{shown_id(o)}</code> - {order_status_text(o)}")

    nav = []
    if page > 1:
        nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"ord_p_{page - 1}"))
    nav.append(InlineKeyboardButton(text=f"{page}/{total}", callback_data="ord_noop"))
    if page < total:
        nav.append(InlineKeyboardButton(text="➡️", callback_data=f"ord_p_{page + 1}"))
    rows = [
        nav,
        [InlineKeyboardButton(text="🔄 Qayta tiklash", callback_data=f"ord_act_refill_{page}"),
         InlineKeyboardButton(text="⛔ Bekor qilish", callback_data=f"ord_act_cancel_{page}")],
        [InlineKeyboardButton(text="🔎 Buyurtma ma'lumoti", callback_data=f"ord_act_info_{page}")],
    ]
    return "\n".join(lines), kb(rows)


def order_detail_text(o, live=None):
    try:
        dt = datetime.strptime(o["time"], "%Y-%m-%d %H:%M:%S").strftime("%d.%m.%Y %H:%M")
    except Exception:
        dt = "—"
    try:
        price = f"{float(o.get('price', 0)):.2f}"
    except (TypeError, ValueError):
        price = "0.00"
    return (
        f"📦 Buyurtma ID: <b>{shown_id(o)}</b>\n"
        f"📅 Buyurtma sanasi: {dt}\n"
        f"📋 Xizmat nomi: {escape(str(o.get('service', '—')))}\n"
        f"🔗 Havola: {escape(str(o.get('link', '—')))}\n"
        f"👤 Buyurtma miqdori: {o.get('quantity')} ta\n"
        f"💰 Sarflangan pul: {price} so'm\n\n"
        f"📊 Buyurtma progressi:\n{order_progress_text(o, (live or {}).get('status'))}\n\n"
        f"📋 Holat: {order_status_text(o, (live or {}).get('status'))}"
    )


def find_order(raw_id):
    for o in reversed(db_data["orders"]):
        if str(shown_id(o)) == raw_id:
            return o
    return None


@dp.message(lambda m: bool(m.text) and is_btn(m.text, "orders"))
async def my_orders_handler(message: types.Message, state: FSMContext):
    await state.clear()
    res = orders_page(message.from_user.id, 1)
    if not res:
        await message.answer("⚠️ Sizda hali buyurtmalar yo'q.")
        return
    text, markup = res
    await message.answer(text, reply_markup=markup, parse_mode="HTML")


@dp.callback_query(F.data.regexp(r"^ord_p_\d+$"))
async def orders_page_cb(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    res = orders_page(call.from_user.id, int(call.data.rsplit("_", 1)[1]))
    if not res:
        await safe_edit(call.message, "⚠️ Sizda hali buyurtmalar yo'q.")
    else:
        text, markup = res
        await safe_edit(call.message, text, markup, parse_mode="HTML")
    await call.answer()


@dp.callback_query(F.data == "ord_noop")
async def orders_noop_cb(call: types.CallbackQuery):
    await call.answer()


ORDER_ACTION_PROMPTS = {
    "info": (
        "<b>Bu bo'limda buyurtmangiz haqida ma'lumot olishingiz mumkin!</b>\n\n"
        "Buning uchun buyurtmaning 🆔 raqamini botga yuboring 👇"
    ),
    "refill": (
        "<b>🔄 Buyurtmani qayta tiklash uchun</b>\n\n"
        "buyurtmaning 🆔 raqamini botga yuboring 👇"
    ),
    "cancel": (
        "<b>⛔ Buyurtmani bekor qilish uchun</b>\n\n"
        "buyurtmaning 🆔 raqamini botga yuboring 👇"
    ),
}


@dp.callback_query(F.data.regexp(r"^ord_act_(info|refill|cancel)_\d+$"))
async def order_action_start(call: types.CallbackQuery, state: FSMContext):
    _, _, mode, page = call.data.split("_")
    await state.set_state(OrderInfoState.waiting_for_id)
    await state.update_data(mode=mode, page=int(page))
    await safe_edit(call.message, ORDER_ACTION_PROMPTS[mode], kb([back_btn(f"ord_p_{page}")]), parse_mode="HTML")
    await call.answer()


def _api_error(resp):
    if isinstance(resp, dict):
        return resp.get("error") or resp
    return resp


@dp.message(StateFilter(OrderInfoState.waiting_for_id))
async def order_id_received(message: types.Message, state: FSMContext):
    d = await state.get_data()
    mode, page = d.get("mode", "info"), d.get("page", 1)
    back = kb([back_btn(f"ord_p_{page}")])
    raw = (message.text or "").strip().lstrip("#")
    if not raw.isdigit():
        await message.answer("❌ Faqat buyurtma ID raqamini yuboring. Masalan: 20490", reply_markup=back)
        return
    o = find_order(raw)
    if not o:
        await message.answer("❌ Bunday buyurtma topilmadi. ID raqamini tekshirib, qayta yuboring:", reply_markup=back)
        return
    if o.get("user_id") != message.from_user.id:
        await message.answer("❗ Buyurtma sizga tegishli emas", reply_markup=back)
        return

    api = find_api_by_url(o.get("api_url", ""))

    if mode == "info":
        wait = await message.answer("⏳ Ma'lumot olinmoqda...")
        live = None
        if api:
            try:
                ok, resp = await api_post(api["url"], {
                    "key": api["key"], "action": "status", "order": o["provider_order_id"],
                })
                if ok and isinstance(resp, dict) and "status" in resp:
                    live = resp
            except Exception as e:
                print("Buyurtma holatini olishda xato:", e)
        text = order_detail_text(o, live)
        if live is None:
            text += "\n\n⚠️ Provayderdan yangi holat olinmadi, oxirgi saqlangan holat ko'rsatilmoqda."
        try:
            await wait.edit_text(text, parse_mode="HTML", **NO_PREVIEW)
        except Exception:
            await message.answer(text, parse_mode="HTML", **NO_PREVIEW)
        return

    if not api:
        await state.clear()
        await message.answer("⚠️ Bu buyurtmaning provayderi topilmadi. Admin bilan bog'laning.")
        return

    if mode == "refill":
        if str(o.get("status", "")).lower().strip() != "completed":
            await message.answer("❌ Qayta tiklash faqat bajarilgan buyurtmalar uchun mumkin.", reply_markup=back)
            return
        try:
            ok, resp = await api_post(api["url"], {"key": api["key"], "action": "refill", "order": o["provider_order_id"]})
        except Exception as e:
            ok, resp = False, str(e)
        await state.clear()
        if ok and isinstance(resp, dict) and resp.get("refill") not in (None, "", 0, "0") and "error" not in resp:
            await message.answer(f"✅ {shown_id(o)} raqamli buyurtma uchun qayta tiklash so'rovi yuborildi.")
        else:
            await message.answer(f"❌ Qayta tiklash so'rovi qabul qilinmadi.\nSabab: {_api_error(resp)}")
        return

    # mode == "cancel"
    if o.get("final"):
        await message.answer("❌ Bu buyurtma allaqachon yakunlangan, uni bekor qilib bo'lmaydi.", reply_markup=back)
        return
    try:
        ok, resp = await api_post(api["url"], {"key": api["key"], "action": "cancel", "orders": str(o["provider_order_id"])})
    except Exception as e:
        ok, resp = False, str(e)
    await state.clear()
    result = None
    if ok:
        item = resp[0] if isinstance(resp, list) and resp and isinstance(resp[0], dict) else resp
        if isinstance(item, dict):
            result = item.get("cancel", item.get("error"))
    if result in (1, "1", True):
        await message.answer(
            f"✅ {shown_id(o)} raqamli buyurtmani bekor qilish so'rovi yuborildi.\n\n"
            "Provayder tasdiqlagach, mablag' balansingizga avtomatik qaytariladi."
        )
    else:
        err = result.get("error") if isinstance(result, dict) else (result or resp)
        await message.answer(f"❌ Buyurtmani bekor qilib bo'lmadi.\nSabab: {err}")


# ---------------------------------------------------------------- PUL KIRITISH (CHEK + ADMIN TASDIQI)
def user_active_payments():
    return [p for p in db_data["payment_systems"] if p.get("active", True)]


def min_deposit():
    try:
        return max(float(db_data["settings"].get("min_deposit", 0) or 0), 1)
    except (TypeError, ValueError):
        return 1


def user_payment_list_text():
    text = "💳 <b>To'lov tizimini tanlang:</b>\n\n"
    desc = db_data["settings"].get("deposit_desc")
    if desc:
        text += escape(desc) + "\n\n"
    for p in user_active_payments():
        text += (
            f"{escape(p['name'])} (Manual)\n"
            "— Kartaga to'lov qiling va <b>chekni yuboring</b>. "
            "Admin tasdiqlaganidan keyin mablag'ingiz tushadi\n\n"
        )
    return text.strip()


def user_payment_list_markup():
    rows = []
    for i, p in enumerate(db_data["payment_systems"]):
        if p.get("active", True):
            rows.append([InlineKeyboardButton(text=p["name"], callback_data=f"udep_{i}")])
    return kb(rows)


def user_payment_card_text(p):
    text = f"💳 <b>To'lov tizimi:</b>  {escape(p['name'])}\n\n"
    text += f"💳 <b>Karta raqami:</b>  <code>{escape(str(p['card']))}</code>\n"
    if p.get("owner"):
        text += f"👤 <b>Karta egasi:</b>  {escape(str(p['owner']))}\n"
    if p.get("desc"):
        text += f"\n📋 {escape(p['desc'])}\n"
    text += (
        "\n📄 <b>Hisobingizni to'ldirish uchun quyidagi amallarni bajaring!</b>\n\n"
        "1️⃣ Istalgan pul miqdorini tepadagi Kartaga tashlang,\n"
        "2️⃣ ✅ «To'lov qildim» tugmasini bosing,\n"
        "3️⃣ Kartaga tashlagan pul miqdorini kiriting;\n"
        "4️⃣ To'lov chekini (rasm) yuboring;\n"
        "5️⃣ Admin to'lovingizni tasdiqlashini kuting;\n\n"
        "⚠️ <b>To'lovingiz 5 daqiqadan 24 soatgacha bo'lgan vaqt ichida amalga oshiriladi!</b>"
    )
    return text


def deposit_back_kb():
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=btn_text("back"))]], resize_keyboard=True)


@dp.message(lambda m: bool(m.text) and is_btn(m.text, "deposit"))
async def deposit_handler(message: types.Message, state: FSMContext):
    await state.clear()
    if not user_active_payments():
        await message.answer("❌ Hozircha to'lov usullari yo'q.")
        return
    await message.answer(user_payment_list_text(), reply_markup=user_payment_list_markup(), parse_mode="HTML")


@dp.callback_query(F.data.regexp(r"^udep_\d+$"))
async def user_deposit_view_cb(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    idx = int(call.data.replace("udep_", ""))
    items = db_data["payment_systems"]
    if idx >= len(items) or not items[idx].get("active", True):
        await call.answer("⚠️ Bu to'lov usuli topilmadi", show_alert=True)
        return
    p = items[idx]
    markup = kb([
        [InlineKeyboardButton(text="✅ To'lov qildim", callback_data=f"udep_paid_{idx}", style="success")],
        back_btn("udep_back"),
    ])
    await safe_edit(call.message, user_payment_card_text(p), markup, parse_mode="HTML")
    await call.answer()


@dp.callback_query(F.data == "udep_back")
async def user_deposit_back_cb(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    if not user_active_payments():
        await safe_edit(call.message, "❌ Hozircha to'lov usullari yo'q.", None)
        await call.answer()
        return
    await safe_edit(call.message, user_payment_list_text(), user_payment_list_markup(), parse_mode="HTML")
    await call.answer()


@dp.callback_query(F.data.regexp(r"^udep_paid_\d+$"))
async def user_deposit_paid_cb(call: types.CallbackQuery, state: FSMContext):
    idx = int(call.data.rsplit("_", 1)[1])
    items = db_data["payment_systems"]
    if idx >= len(items) or not items[idx].get("active", True):
        await call.answer("⚠️ Bu to'lov usuli topilmadi", show_alert=True)
        return
    await state.clear()
    await state.set_state(DepositState.waiting_for_amount)
    await state.update_data(pay_name=items[idx]["name"])
    await call.message.answer(
        f"💵 <b>To'lov miqdorini kiriting:</b>\n\n<i>Minimal: {fmt_money(min_deposit())} so'm</i>",
        parse_mode="HTML",
        reply_markup=deposit_back_kb(),
    )
    await call.answer()


@dp.message(
    lambda m: bool(m.text) and is_btn(m.text, "back"),
    StateFilter(DepositState.waiting_for_amount, DepositState.waiting_for_receipt),
)
async def deposit_cancel(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("🖥️ Asosiy menyudasiz", reply_markup=main_kb(message.from_user.id))


@dp.message(StateFilter(DepositState.waiting_for_amount))
async def deposit_amount(message: types.Message, state: FSMContext):
    raw = (message.text or "").strip().replace(" ", "").replace(",", "")
    if not raw.isdigit() or len(raw) > 12:
        await message.answer("❌ Faqat son kiriting. Masalan: 10000", reply_markup=deposit_back_kb())
        return
    amount = int(raw)
    mn = min_deposit()
    if amount < mn:
        await message.answer(f"❌ Minimal to'lov miqdori: {fmt_money(mn)} so'm", reply_markup=deposit_back_kb())
        return
    await state.update_data(amount=amount)
    await state.set_state(DepositState.waiting_for_receipt)
    await message.answer("📝 To'lov chekini rasmga olib yuboring", reply_markup=deposit_back_kb())


def deposit_admin_text(d):
    return (
        f"💳 <b>Yangi to'lov so'rovi #{d['id']}</b>\n\n"
        f"👤 Foydalanuvchi: {escape(d.get('name') or '—')}\n"
        f"📱 Username: {escape(d['username']) if d.get('username') else '—'}\n"
        f"🆔 Telegram ID: <code>{d['user_id']}</code>\n"
        f"💳 To'lov tizimi: {escape(d.get('payment') or '—')}\n"
        f"💰 Miqdor: {fmt_money(d['amount'])} so'm\n"
        f"📅 Sana: {d['date']}"
    )


def deposit_admin_markup(dep_id):
    return kb([[
        InlineKeyboardButton(text="✅ Tasdiqlash", callback_data=f"dep_ok_{dep_id}", style="success"),
        InlineKeyboardButton(text="❌ Rad etish", callback_data=f"dep_no_{dep_id}", style="danger"),
    ]])


@dp.message(StateFilter(DepositState.waiting_for_receipt))
async def deposit_receipt(message: types.Message, state: FSMContext):
    file_id, file_type = None, None
    if message.photo:
        file_id, file_type = message.photo[-1].file_id, "photo"
    elif message.document and (message.document.mime_type or "").startswith("image/"):
        file_id, file_type = message.document.file_id, "document"
    if not file_id:
        await message.answer("❌ Iltimos, to'lov chekini rasm (screenshot) ko'rinishida yuboring.", reply_markup=deposit_back_kb())
        return

    data = await state.get_data()
    if "amount" not in data:
        await state.clear()
        await message.answer("⚠️ So'rov topilmadi, qaytadan boshlang.", reply_markup=main_kb(message.from_user.id))
        return

    tg = message.from_user
    dep_id = max([d["id"] for d in db_data["deposits"]] or [0]) + 1
    rec = {
        "id": dep_id,
        "user_id": tg.id,
        "name": " ".join(x for x in (tg.first_name, tg.last_name) if x),
        "username": f"@{tg.username}" if tg.username else "",
        "payment": data.get("pay_name", ""),
        "amount": data["amount"],
        "date": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "status": "pending",
        "file_id": file_id,
        "file_type": file_type,
    }
    try:
        if file_type == "photo":
            await bot.send_photo(OWNER_ID, file_id, caption=deposit_admin_text(rec),
                                 parse_mode="HTML", reply_markup=deposit_admin_markup(dep_id))
        else:
            await bot.send_document(OWNER_ID, file_id, caption=deposit_admin_text(rec),
                                    parse_mode="HTML", reply_markup=deposit_admin_markup(dep_id))
    except Exception as e:
        print("To'lov so'rovi adminga yuborilmadi:", e)
        await message.answer("❌ So'rovni yuborishda xatolik yuz berdi. Birozdan keyin qayta urinib ko'ring.",
                             reply_markup=main_kb(tg.id))
        await state.clear()
        return

    db_data["deposits"].append(rec)
    save_data(db_data)
    await state.clear()
    await message.answer(
        "⏳ <b>Qabul qilindi!</b>\n\n<i>To'lovingiz 5 daqiqadan 24 soatgacha bo'lgan vaqt ichida amalga oshiriladi!</i>",
        parse_mode="HTML",
        reply_markup=main_kb(tg.id),
    )


@dp.callback_query(F.data.regexp(r"^dep_(ok|no)_\d+$"))
async def deposit_decision(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    _, act, sid = call.data.split("_")
    d = next((x for x in db_data["deposits"] if x["id"] == int(sid)), None)
    if not d:
        await call.answer("⚠️ So'rov topilmadi", show_alert=True)
        return
    if d["status"] != "pending":
        await call.answer("ℹ️ Bu so'rov allaqachon ko'rib chiqilgan", show_alert=True)
        try:
            await call.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        return

    amount = d["amount"]
    uid = d["user_id"]
    d["handled"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if act == "ok":
        u = get_user(uid)
        u["balance"] = u.get("balance", 0) + amount
        u["deposited"] = u.get("deposited", 0) + amount
        d["status"] = "approved"
        note = f"✅ Hisobingizga {fmt_money(amount)} so'm qo'shildi.\n👛 Jami: {fmt_money(u['balance'])} so'm"
        result = f"\n\n✅ <b>TASDIQLANDI</b> — {fmt_money(amount)} so'm qo'shildi"
        toast = f"✅ {fmt_money(amount)} so'm tasdiqlandi!"
        log_action(call.from_user.id, "✅ Depozitni tasdiqladi", f"#{d['id']} — foydalanuvchi {uid}, {fmt_money(amount)} so'm")
    else:
        d["status"] = "rejected"
        note = (
            f"❌ To'lov so'rovingiz #{d['id']} rad etildi.\n💵 Miqdor: {fmt_money(amount)} so'm\n\n"
            "Savollaringiz bo'lsa, admin bilan bog'laning."
        )
        result = "\n\n❌ <b>RAD ETILDI</b>"
        toast = "❌ So'rov rad etildi"
        log_action(call.from_user.id, "❌ Depozitni rad etdi", f"#{d['id']} — foydalanuvchi {uid}, {fmt_money(amount)} so'm")
    save_data(db_data)

    try:
        await call.message.edit_caption(caption=deposit_admin_text(d) + result, parse_mode="HTML", reply_markup=None)
    except Exception as e:
        print("Admin xabarini tahrirlashda xato:", e)
    await call.answer(toast)
    await notify_user(uid, note)


# ---------------------------------------------------------------- PUL YEG'ISH (REFERAL / KUNLIK BONUS)
def earn_home_markup():
    return kb([
        [InlineKeyboardButton(text="🔗 Takliflar", callback_data="earn_ref")],
        [InlineKeyboardButton(text="🎁 Kunlik bonus", callback_data="earn_bonus")],
    ])


@dp.message(lambda m: bool(m.text) and is_btn(m.text, "earn"))
async def earn_handler(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("⬇️ Quyidagilardan birini tanlang:", reply_markup=earn_home_markup())


@dp.callback_query(F.data == "earn_home")
async def earn_home_cb(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit(call.message, "⬇️ Quyidagilardan birini tanlang:", earn_home_markup())
    await call.answer()


@dp.callback_query(F.data == "earn_ref")
async def earn_ref_cb(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    uid = call.from_user.id
    u = get_user(uid)
    username = await get_bot_username()
    link = f"https://t.me/{username}?start={uid}"
    bonus = db_data["settings"].get("referral_bonus", 0)
    text = (
        "🔗 Sizning referal havolangiz:\n\n"
        f"{link}\n\n"
        f"1 ta referal uchun {fmt_money(bonus)} so'm beriladi\n\n"
        f"🗣 Referallaringiz: {u.get('referrals', 0)} ta"
    )
    rows = [
        [InlineKeyboardButton(text="Ulashish", url=f"https://t.me/share/url?url={link}")],
        [InlineKeyboardButton(text="Orqaga", callback_data="earn_home")],
    ]
    await safe_edit(call.message, text, kb(rows))
    await call.answer()


@dp.callback_query(F.data == "earn_bonus")
async def earn_bonus_cb(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    uid = call.from_user.id
    u = get_user(uid)
    today = datetime.now().strftime("%Y-%m-%d")
    back_row = [InlineKeyboardButton(text="Orqaga", callback_data="earn_home")]
    if u.get("last_bonus_date") == today:
        text = "❌ Siz bugun bonus olgansiz!\n\n🎁 Keyingi bonus 00:00 dan so'ng."
    else:
        bonus = db_data["settings"].get("daily_bonus", 0)
        u["balance"] = u.get("balance", 0) + bonus
        u["last_bonus_date"] = today
        save_data(db_data)
        text = f"🎁 Kunlik bonus berildi!\n\n✅ Bonus: {fmt_money(bonus)} so'm"
    await safe_edit(call.message, text, kb([back_row]))
    await call.answer()


# ---------------------------------------------------------------- HAMKORLIK DASTURI
@dp.message(lambda m: bool(m.text) and is_btn(m.text, "hamkorlik"))
async def hamkorlik_handler(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer(info_text("hamkorlik", message.from_user.id))


# ---------------------------------------------------------------- QO'LLANMA / FOYDALANISH QOIDALARI
# Rasmiy kanal (masalan "@kanalim"). Bo'sh qoldirsangiz, kanal qatori chiqmaydi.
BOT_CHANNEL = ""

GUIDE_PROMPT = "👇 Kerakli tugmani bosing"
BAR = "━━━━━━━━━━━━━━━━━━"


_bot_name = None


async def get_bot_name():
    global _bot_name
    if _bot_name is None:
        me = await bot.get_me()
        _bot_name = me.first_name or me.username or "Bot"
    return _bot_name


async def rules_text():
    uname = escape(await get_bot_username())
    name = escape(await get_bot_name())
    official = f"\n📢 Rasmiy kanal: {escape(BOT_CHANNEL)}" if BOT_CHANNEL else ""
    text = (
        f"⚖️ {name} — Foydalanish Qoidalari\n"
        "👋 Hurmatli foydalanuvchi!\n"
        "Botdan foydalanishni davom ettirish orqali siz quyidagi qoidalarning barchasiga rozilik bildirgan hisoblanasiz.\n"
        "⚠️ Keyinchalik \"bilmagan edim\", \"o'qimagan edim\", \"menga aytilmagan edi\" yoki shunga o'xshash murojaatlar asos bo'la olmaydi.\n"
        f"{BAR}\n"
        "💳 Balansni to'ldirish qoidalari\n"
        "• 💰 Balansni to'ldirishdan oldin summa va to'lov ma'lumotlarini diqqat bilan tekshiring.\n"
        "• 🚫 Bot balansiga muvaffaqiyatli tushirilgan mablag' hech qanday holatda qaytarib berilmaydi.\n"
        "• 👤 To'lovni amalga oshirish jarayonida uchinchi shaxslar (do'st, qarindosh, tanish va boshqalar) aralashgan holatlar bo'yicha murojaatlar ko'rib chiqilmaydi. To'lov faqat hisob egasining shaxsiy javobgarligi ostida amalga oshirilishi kerak.\n"
        "• ⏰ To'lov balansga tushmagan bo'lsa, 24 soat ichida adminga murojaat qilishingiz shart. Ushbu muddatdan keyingi murojaatlar ko'rib chiqilmaydi.\n"
        f"{BAR}\n"
        "🛍 Buyurtma berish qoidalari\n"
        "• 📖 Har qanday xizmatni xarid qilishdan oldin uning tavsifi va ishlash tartibini to'liq o'qib chiqing.\n"
        "• 🔗 Buyurtma berishda havola, username yoki boshqa ma'lumotlarni to'g'ri kiritganingizga ishonch hosil qiling.\n"
        "• ❌ Noto'g'ri kiritilgan havolalar bo'yicha buyurtmalar bajarilgan hisoblanadi va mablag' qaytarilmaydi.\n"
        "• 💸 Xizmat tavsifida bekor qilish imkoniyati ko'rsatilmagan bo'lsa, buyurtmani bekor qilish yoki pulni qaytarishning imkoni mavjud emas.\n"
        f"{BAR}\n"
        "📱 Virtual raqamlar\n"
        "• 📲 Virtual raqamlar kafolatsiz xizmat hisoblanadi.\n"
        "• ⚠️ Telegram yoki boshqa platformalar tomonidan qo'yilgan spam, blok, cheklov yoki boshqa muammolar uchun bot ma'muriyati javobgar emas.\n"
        "• ✅ Virtual raqam xarid qilishingiz orqali ushbu shartlarga rozilik bildirgan hisoblanasiz.\n"
        f"{BAR}\n"
        "⭐ Kafolatsiz va boshqa xizmatlar\n"
        "• ‼️ Kafolatsiz va tavsifida kafolat ko'rsatilmagan xizmatlar uchun hech qanday kafolat berilmaydi.\n"
        f"• 🌐 Telegram, Instagram, YouTube yoki boshqa platformalar siyosati va texnik o'zgarishlari sabab yuzaga kelgan muammolar uchun {name} javobgar hisoblanmaydi.\n"
        f"{BAR}\n"
        "👥 Referal tizimi\n"
        "• 🚫 Soxta akkauntlar orqali referal yig'ish taqiqlanadi.\n"
        "• 🚫 Qalbaki reklama yoki aldamchi usullar bilan foydalanuvchilarni referal qilish mumkin emas.\n"
        "• ⛔ Referal tizimini aldashga uringan foydalanuvchilar ogohlantirishsiz bloklanadi.\n"
        f"{BAR}\n"
        "⚙️ Tizimdan foydalanish\n"
        "• 🤖 Botdagi texnik xatolar yoki kamchiliklardan shaxsiy manfaat uchun foydalanishga urinish qat'iyan taqiqlanadi.\n"
        "• 🔒 Bunday holat aniqlansa, hisob doimiy bloklanadi va balans qaytarilmaydi.\n"
        "• 🚷 Botni bloklash yoki chatni o'chirish tavsiya etilmaydi. Natijada ayrim xizmatlar ishlamasligi yoki hisobingiz bilan bog'liq muammolar yuzaga kelishi mumkin.\n"
        f"{BAR}\n"
        "👨‍💻 Admin bilan muloqot\n"
        "• 🤝 Adminga hurmat bilan murojaat qiling.\n"
        "• ❌ Haqorat, tahdid, yolg'on yoki chalg'ituvchi ma'lumot yuborgan foydalanuvchilar ogohlantirishsiz doimiy banlanadi.\n"
        "• 📋 Admin zarurat tug'ilganda buyurtma yoki to'lov bo'yicha qo'shimcha ma'lumot talab qilish huquqiga ega.\n"
        f"{BAR}\n"
        "🔄 Qoida va xizmatlar\n"
        "• 🛠 Texnik ishlar sabab ayrim xizmatlar vaqtinchalik ishlamasligi mumkin.\n"
        "• 📢 Muhim o'zgarishlar rasmiy kanal orqali e'lon qilinadi.\n"
        f"• 📝 {name} ma'muriyati xizmat narxlari, xizmat tavsiflari, kafolat shartlari va ushbu qoidalarni istalgan vaqtda o'zgartirish yoki yangilash huquqiga ega.\n"
        f"{BAR}\n"
        "📌 Yakuniy eslatma\n"
        f"⚖️ @{uname} da barcha foydalanuvchilar uchun bir xil qoidalar amal qiladi.\n"
        "❗ Ushbu qoidalar bo'yicha hech qanday istisno qilinmaydi.\n"
        "💙 Bizning maqsadimiz — barcha foydalanuvchilarga sifatli, tezkor va adolatli xizmat ko'rsatish.\n"
        f"{BAR}\n"
        "🌐 Rasmiy sahifalarimiz\n"
        f"🤖 Bot: @{uname}"
        f"{official}\n"
        f"🙏 {name} xizmatlarini tanlaganingiz uchun rahmat! Sizga sifatli xizmat ko'rsatish biz uchun doimo ustuvor hisoblanadi."
    )
    return f"<blockquote>{text}</blockquote>"


GUIDE_HELP_TEXT = (
    "📘 Botdan foydalanish yo'riqnomasi\n\n"
    "🔄 Buyurtma bekor qilindimi?\n"
    "Xavotir olmang! Mablag‘ingiz avtomatik ravishda hisobingizga qaytariladi.\n\n"
    "🕒 To‘lovdan so‘ng kutish vaqti:\n"
    "Pullar hisobingizga 24 soat ichida tushadi, sabrli bo‘ling.\n\n"
    "🚫 Mablag‘lar qaytarilmaydi!\n"
    "Botga joylashtirilgan mablag‘lar qaytarib berilmaydi. To‘g‘ri va aniq harakat qiling.\n\n"
    "📩 Buyurtma haqida savol bormi?\n"
    "Muammo yoki savol tug‘ilsa, guruhdagi adminlarga murojaat qiling.\n\n"
    "⚠️ Bitta xizmat — bitta buyurtma:\n"
    "Bir vaqtda faqat bitta buyurtma berishingiz mumkin. Ko‘proq buyurtma uchun vaqt tanlashingiz kerak.\n\n"
    "🎯 Referal mukofoti:\n"
    "Agar referallingiz kanallarga qo‘shilmasa, mukofot puli berilmaydi.\n\n"
    "❗️ Xatolik yoki muammolar uchun: @offlien_boy_uzb"
)


def guide_markup():
    return kb([
        [InlineKeyboardButton(text="Foydalanish Qoidalari ❗", callback_data="guide_rules", **sk("primary"))],
        [InlineKeyboardButton(text="📘 Botdan foydalanish yo'riqnomasi", callback_data="guide_help", **sk("primary"))],
    ])


def guide_rules_markup():
    # qizil "ORQAGA" tugmasi
    return kb([[InlineKeyboardButton(text="🔸 ORQAGA 🔸", callback_data="guide_back", **sk("danger"))]])


@dp.message(lambda m: bool(m.text) and is_btn(m.text, "guide"))
async def guide_handler(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer(GUIDE_PROMPT, reply_markup=guide_markup())


@dp.callback_query(F.data == "guide_rules")
async def guide_rules_cb(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit(call.message, await rules_text(), guide_rules_markup(), parse_mode="HTML", **NO_PREVIEW)
    await call.answer()


@dp.callback_query(F.data == "guide_help")
async def guide_help_cb(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit(
        call.message,
        f"<blockquote>{escape(GUIDE_HELP_TEXT)}</blockquote>",
        guide_rules_markup(),
        parse_mode="HTML",
        **NO_PREVIEW,
    )
    await call.answer()


@dp.callback_query(F.data == "guide_back")
async def guide_back_cb(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit(call.message, GUIDE_PROMPT, guide_markup())
    await call.answer()


@dp.message(lambda m: bool(m.text) and is_btn(m.text, "support"))
async def support_handler(message: types.Message, state: FSMContext):
    await state.clear()
    await state.set_state(SupportState.waiting_for_question)
    await message.answer(
        "✍️ Savolingizni yozing:\n\n"
        "Biz avtomatik javob beramiz yoki mutaxassisga yuboramiz 📩",
        reply_markup=kb([[InlineKeyboardButton(text="❌ Bekor qilish", callback_data="sup_q_cancel", **sk("danger"))]]),
    )


@dp.callback_query(F.data == "sup_q_cancel")
async def support_question_cancel_cb(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit(call.message, "Bekor qilindi ❌")
    await call.answer()


@dp.message(StateFilter(SupportState.waiting_for_question))
async def support_question_received(message: types.Message, state: FSMContext):
    text = (message.text or message.caption or "").strip()
    if not text:
        await message.answer("❌ Iltimos, savolingizni matn ko'rinishida yozing:")
        return
    await state.clear()
    uid = message.from_user.id
    _support_questions[str(uid)] = text

    uname = f"@{message.from_user.username}" if message.from_user.username else message.from_user.full_name
    try:
        await bot.forward_message(OWNER_ID, message.chat.id, message.message_id)
    except Exception:
        pass
    await bot.send_message(
        OWNER_ID,
        f"🆘 Yangi savol!\n\n👤 {uname} (ID: <code>{uid}</code>)\n\n💬 {escape(text)}",
        reply_markup=kb([[InlineKeyboardButton(text="✍️ Javob berish", callback_data=f"sup_ans_{uid}", style="success")]]),
        parse_mode="HTML",
    )
    await message.answer("✅ Savolingiz qabul qilindi!\n\nBiz avtomatik javob beramiz yoki mutaxassisga yuboramiz 📩")


def support_faq_pick_markup(uid):
    """Savolga javob berishda ichki FAQ bazasidan tayyor javob tanlash tugmalari (bo'lsa)."""
    items = db_data.get("faq", [])
    if not items:
        return None
    rows = []
    for i, f in enumerate(items[:15]):
        label = f.get("q", "")[:40] or "—"
        rows.append([InlineKeyboardButton(text=f"📚 {label}", callback_data=f"sup_faq_{i}_{uid}")])
    return kb(rows)


def support_preview_text(uid, answer):
    question = _support_questions.get(str(uid), "")
    return (
        f"📩 <b>{uid}</b> foydalanuvchiga yuborilsinmi?\n\n"
        f"<b>Savol:</b>\n<blockquote>{escape(question)}</blockquote>\n\n"
        f"<b>Javobingiz:</b>\n<blockquote>{escape(answer)}</blockquote>"
    )


support_preview_markup = kb([[
    InlineKeyboardButton(text="✅ Yuborish", callback_data="sup_send"),
    InlineKeyboardButton(text="❌ Bekor qilish", callback_data="sup_cancel"),
]])


@dp.callback_query(F.data.startswith("sup_ans_"))
async def support_answer_start(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    uid = call.data.replace("sup_ans_", "")
    await state.clear()
    await state.set_state(SupportState.waiting_for_answer)
    await state.update_data(uid=uid)
    faq_markup = support_faq_pick_markup(uid)
    if faq_markup:
        await call.message.answer(
            f"✍️ <code>{uid}</code> foydalanuvchiga javobingizni yozing,\n"
            "yoki tayyor javoblardan birini tanlang 👇",
            reply_markup=faq_markup,
            parse_mode="HTML",
        )
    else:
        await call.message.answer(f"✍️ <code>{uid}</code> foydalanuvchiga javobingizni yozing:", parse_mode="HTML")
    await call.answer()


@dp.callback_query(F.data.startswith("sup_faq_"))
async def support_answer_from_faq(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    _, _, idx_s, uid = call.data.split("_", 3)
    items = db_data.get("faq", [])
    idx = int(idx_s)
    if idx >= len(items):
        await call.answer("Topilmadi", show_alert=True)
        return
    answer = items[idx].get("a", "")
    await state.set_state(SupportState.waiting_for_answer)
    await state.update_data(uid=uid, answer=answer)
    await safe_edit(call.message, support_preview_text(uid, answer), support_preview_markup, parse_mode="HTML")
    await call.answer("📚 FAQ javobi tanlandi")


@dp.message(StateFilter(SupportState.waiting_for_answer))
async def support_answer_received(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    answer = (message.text or "").strip()
    if not answer:
        await message.answer("❌ Javob matn ko'rinishida bo'lishi kerak:")
        return
    data = await state.get_data()
    uid = data.get("uid")
    await state.update_data(answer=answer)
    await message.answer(support_preview_text(uid, answer), reply_markup=support_preview_markup, parse_mode="HTML")


@dp.callback_query(F.data == "sup_cancel")
async def support_answer_cancel(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    await state.clear()
    await safe_edit(call.message, "❌ Bekor qilindi.")
    await call.answer()


@dp.callback_query(F.data == "sup_send")
async def support_answer_send(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    data = await state.get_data()
    uid, answer = data.get("uid"), data.get("answer")
    if not uid or not answer:
        await call.answer("⚠️ Ma'lumot topilmadi, qaytadan boshlang", show_alert=True)
        return
    question = _support_questions.get(str(uid), "")
    text = (
        "📩 <b>Administrator javob berdi!</b>\n\n"
        f"<b>Sizning savolingiz:</b>\n<blockquote>{escape(question)}</blockquote>\n\n"
        f"<b>Administrator javobi:</b>\n<blockquote>{escape(answer)}</blockquote>"
    )
    try:
        await bot.send_message(int(uid), text, parse_mode="HTML")
        ok = True
    except Exception:
        ok = False
    await state.clear()
    if ok:
        await safe_edit(call.message, "✅ Javob foydalanuvchiga muvaffaqiyatli yuborildi!")
    else:
        await safe_edit(call.message, "❌ Foydalanuvchiga yuborib bo'lmadi (botni bloklagan bo'lishi mumkin).")
    await call.answer()


# ---------------------------------------------------------------- ADMIN: ICHKI FAQ BAZASI
def faq_list_text():
    items = db_data.get("faq", [])
    if not items:
        return "📚 Ichki FAQ bazasi\n\n⚠️ Hozircha tayyor javoblar mavjud emas."
    lines = ["📚 Ichki FAQ bazasi — support savollariga tayyor javoblar:\n"]
    for i, f in enumerate(items):
        lines.append(f"{i+1}. {f.get('q', '')[:60]}")
    return "\n".join(lines)


def faq_list_markup():
    items = db_data.get("faq", [])
    rows = [[InlineKeyboardButton(text=f"{i+1}. {f.get('q', '')[:35]}", callback_data=f"faq_view_{i}")]
            for i, f in enumerate(items)]
    rows.append([InlineKeyboardButton(text="➕ Yangi savol-javob qo'shish", callback_data="faq_add", style="success")])
    rows.append(back_btn("adm_faq_close"))
    return kb(rows)


def faq_item_text(f):
    return f"📚 <b>Savol:</b>\n<blockquote>{escape(f.get('q', ''))}</blockquote>\n\n<b>Javob:</b>\n<blockquote>{escape(f.get('a', ''))}</blockquote>"


def faq_item_markup(idx):
    rows = [
        [InlineKeyboardButton(text="✏️ Savolni tahrirlash", callback_data=f"faq_edit_q_{idx}")],
        [InlineKeyboardButton(text="✏️ Javobni tahrirlash", callback_data=f"faq_edit_a_{idx}")],
        [InlineKeyboardButton(text="🗑 O'chirish", callback_data=f"faq_del_{idx}", style="danger")],
        back_btn("faq_list"),
    ]
    return kb(rows)


@dp.message(lambda m: bool(m.text) and is_admin_btn(m.text, "adm_faq"))
async def faq_home_handler(message: types.Message, state: FSMContext):
    await state.clear()
    if has_perm(message.from_user.id, "adm_faq"):
        await message.answer(faq_list_text(), reply_markup=faq_list_markup())


@dp.callback_query(F.data == "faq_list")
async def faq_list_cb(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    if is_admin(call.from_user.id):
        await safe_edit(call.message, faq_list_text(), faq_list_markup())
        await call.answer()


@dp.callback_query(F.data == "adm_faq_close")
async def faq_close_cb(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    if is_admin(call.from_user.id):
        try:
            await call.message.delete()
        except Exception:
            pass
    await call.answer()


@dp.callback_query(F.data.startswith("faq_view_"))
async def faq_view_cb(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    if not is_admin(call.from_user.id):
        return
    idx = int(call.data.replace("faq_view_", ""))
    items = db_data.get("faq", [])
    if idx >= len(items):
        await call.answer("Topilmadi", show_alert=True)
        return
    await safe_edit(call.message, faq_item_text(items[idx]), faq_item_markup(idx), parse_mode="HTML")
    await call.answer()


@dp.callback_query(F.data == "faq_add")
async def faq_add_start(call: types.CallbackQuery, state: FSMContext):
    if is_admin(call.from_user.id):
        await state.set_state(AdminState.waiting_for_faq_question)
        await safe_edit(call.message, "✏️ Savolni (yoki mavzuni) kiriting:", kb([back_btn("faq_list")]))
        await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_faq_question))
async def process_faq_question(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    q = (message.text or "").strip()
    if not q:
        await message.answer("❌ Savol bo'sh bo'lmasin:", reply_markup=kb([back_btn("faq_list")]))
        return
    await state.update_data(faq_q=q)
    await state.set_state(AdminState.waiting_for_faq_answer)
    await message.answer("✏️ Endi shu savolga tayyor javobni kiriting:", reply_markup=kb([back_btn("faq_list")]))


@dp.message(StateFilter(AdminState.waiting_for_faq_answer))
async def process_faq_answer(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    a = (message.text or "").strip()
    if not a:
        await message.answer("❌ Javob bo'sh bo'lmasin:", reply_markup=kb([back_btn("faq_list")]))
        return
    data = await state.get_data()
    q = data.get("faq_q", "")
    db_data.setdefault("faq", []).append({"q": q, "a": a})
    save_data(db_data)
    await state.clear()
    await message.answer("✅ FAQ bazasiga qo'shildi!", reply_markup=faq_list_markup())
    await message.answer(faq_list_text(), reply_markup=faq_list_markup())


@dp.callback_query(F.data.startswith("faq_edit_q_"))
async def faq_edit_q_start(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    idx = int(call.data.replace("faq_edit_q_", ""))
    await state.set_state(AdminState.waiting_for_edit_faq_question)
    await state.update_data(edit_idx=idx)
    await safe_edit(call.message, "✏️ Yangi savol matnini kiriting:", kb([back_btn(f"faq_view_{idx}")]))
    await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_edit_faq_question))
async def process_edit_faq_question(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    idx = data.get("edit_idx")
    q = (message.text or "").strip()
    items = db_data.get("faq", [])
    if idx is not None and idx < len(items) and q:
        items[idx]["q"] = q
        save_data(db_data)
    await state.clear()
    await message.answer("✅ Savol yangilandi!", reply_markup=kb([back_btn(f"faq_view_{idx}")]))


@dp.callback_query(F.data.startswith("faq_edit_a_"))
async def faq_edit_a_start(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    idx = int(call.data.replace("faq_edit_a_", ""))
    await state.set_state(AdminState.waiting_for_edit_faq_answer)
    await state.update_data(edit_idx=idx)
    await safe_edit(call.message, "✏️ Yangi javob matnini kiriting:", kb([back_btn(f"faq_view_{idx}")]))
    await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_edit_faq_answer))
async def process_edit_faq_answer(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    idx = data.get("edit_idx")
    a = (message.text or "").strip()
    items = db_data.get("faq", [])
    if idx is not None and idx < len(items) and a:
        items[idx]["a"] = a
        save_data(db_data)
    await state.clear()
    await message.answer("✅ Javob yangilandi!", reply_markup=kb([back_btn(f"faq_view_{idx}")]))


@dp.callback_query(F.data.startswith("faq_del_"))
async def faq_del_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.clear()
    idx = int(call.data.replace("faq_del_", ""))
    items = db_data.get("faq", [])
    if idx < len(items):
        items.pop(idx)
        save_data(db_data)
        await call.answer("🗑 O'chirildi!", show_alert=True)
    await safe_edit(call.message, faq_list_text(), faq_list_markup())


@dp.message(Command("addbalance"))
async def add_balance_cmd(message: types.Message):
    """Faqat owner: /addbalance USER_ID SUMMA"""
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 3:
        await message.answer("Foydalanish: /addbalance USER_ID SUMMA")
        return
    try:
        uid, amount = int(parts[1]), float(parts[2])
    except ValueError:
        await message.answer("❌ USER_ID va SUMMA raqam bo'lishi kerak.")
        return
    u = get_user(uid)
    u["balance"] += amount
    u["deposited"] = u.get("deposited", 0) + max(amount, 0)
    save_data(db_data)
    await message.answer(f"✅ {uid} balansi: {fmt_money(u['balance'])} so'm")
    try:
        await bot.send_message(uid, f"💰 Balansingiz {fmt_money(amount)} so'mga to'ldirildi.\nJami: {fmt_money(u['balance'])} so'm")
    except Exception:
        pass


def users_stats_text():
    owner = str(OWNER_ID)
    us = {k: v for k, v in db_data["users"].items() if k != owner}
    total = len(us)
    active = sum(1 for u in us.values() if u.get("deposited", 0) > 0)
    blocked = sum(1 for u in us.values() if u.get("blocked"))
    return (
        "👥 Foydalanuvchilar\n\n"
        f"📊 Jami: {total} ta\n"
        f"💰 Faol (to'lov qilgan): {active} ta\n"
        f"🚫 Bloklangan: {blocked} ta"
    )


def users_home_markup():
    return kb([
        [InlineKeyboardButton(text="🔍 Qidiruv", callback_data="usr_search", style="primary")],
        [InlineKeyboardButton(text="📋 Oxirgi 20 ta", callback_data="usr_last", style="primary")],
    ])


@dp.message(lambda m: bool(m.text) and is_admin_btn(m.text, "adm_users"))
async def users_menu_handler(message: types.Message, state: FSMContext):
    await state.clear()
    if has_perm(message.from_user.id, "adm_users"):
        await message.answer(users_stats_text(), reply_markup=users_home_markup())


def buttons_home_text():
    return (
        "🔘 <b>Bot tugmalari</b> — botingizning yuzi shu yerda yasaladi!\n\n"
        "<blockquote>✨ Tugma nomini o'zgartiring, rangini tanlang — mijozlaringiz birinchi ko'rishdayoq "
        "\"zo'r ekan\" desin.\n\n"
        "💎 Premium emoji yuborsangiz — inline tugmada aynan o'sha chiqadi.</blockquote>"
    )


def _label(key):
    return " ".join(btn_text(key).split())


def buttons_home_markup():
    rows = grid([
        InlineKeyboardButton(text=f"✏️ {_label(k)}", callback_data=f"bt_{k}", **sk(btn_style(k)))
        for k in MAIN_KEYS
    ])
    rows.append([InlineKeyboardButton(text="•---•---•---•---•---•---•---•---•---•---•", callback_data="noop", **sk("primary"))])
    rows += grid([
        InlineKeyboardButton(text=name, callback_data=f"cs_n_{i}", **sk(net_style(name)))
        for i, name in enumerate(nets())
    ])
    rows.append([InlineKeyboardButton(text=f"✏️ {_label('search')}", callback_data="bt_search", **sk(btn_style("search")))])
    rows.append([InlineKeyboardButton(text="🎨 Xizmat va bo'lim ranglari", callback_data="gc_home", style="primary")])
    rows.append([InlineKeyboardButton(text="🎲 Ichki tugmalar", callback_data="bt_inner")])
    return kb(rows)


def inner_text():
    return "🎲 Ichki tugmalar\n\nBotdagi ichki (inline) tugmalar nomi va rangini shu yerdan o'zgartirasiz."


def inner_markup():
    rows = grid([
        InlineKeyboardButton(text=f"✏️ {_label(k)}", callback_data=f"bt_{k}", **sk(btn_style(k)))
        for k in INNER_KEYS
    ])
    rows.append(back_btn("bt_home"))
    return kb(rows)


def button_edit_view(key):
    cur = btn_style(key)
    eid = btn_cfg(key).get("emoji_id") or "—"
    text = (
        "🔘 <b>Tugma</b> ✏️\n\n"
        f"<b>Nomi:</b> {escape(btn_text(key))}\n"
        f"<b>Premium emoji id:</b> <code>{eid}</code>\n"
        f"<b>Rangi:</b> {COLOR_LABELS[cur]}\n\n"
        "🎨 Rangni quyidan tanlang:"
    )

    def color_btn(ck):
        st = COLOR_CB[ck]
        label = COLOR_LABELS[st]
        if st == cur:
            label = "✅ " + label
        return InlineKeyboardButton(text=label, callback_data=f"bt_col_{key}_{ck}", **sk(st))

    rows = [
        [InlineKeyboardButton(text="✏️ Nomini o'zgartirish", callback_data=f"bt_ren_{key}")],
        [color_btn("none"), color_btn("primary")],
        [color_btn("success"), color_btn("danger")],
    ]
    if key in INFO_KEYS:
        rows.append([InlineKeyboardButton(text="📝 Matnni o'zgartirish", callback_data=f"bt_txt_{key}")])
    rows.append([InlineKeyboardButton(text="↩️ Asliga qaytarish", callback_data=f"bt_rst_{key}")])
    rows.append(back_btn("bt_inner" if key in INNER_KEYS else "bt_home"))
    return text, kb(rows)


def set_button_name(key, text, emoji_id, label):
    cfg = db_data["ui"]["buttons"].setdefault(key, {})
    aliases = set(cfg.get("aliases", []))
    old = btn_text(key)
    if old != text:
        aliases.add(old)
    aliases.discard(text)
    cfg["aliases"] = sorted(aliases)
    cfg["text"] = text
    cfg["emoji_id"] = emoji_id
    cfg["label"] = label


def reset_button(key):
    cfg = btn_cfg(key)
    aliases = set(cfg.get("aliases", []))
    if cfg.get("text"):
        aliases.add(cfg["text"])
    aliases.discard(BTN_DEFAULTS[key])
    db_data["ui"]["buttons"][key] = {"aliases": sorted(aliases)}


# --- xizmatlar (tarmoq / bo'lim / xizmat) tugmalari rangi
def style_target(kind, nums):
    ui = db_data["ui"]
    if kind == "n":
        net = get_net(nums[0])
        if net is None:
            return None
        return {"title": f"🌐 {net}", "store": ui["net_styles"], "key": net, "default": "success",
                "next": ("📂 Bo'limlar ranglari", f"cl_c_{nums[0]}"), "back": "bt_home"}
    net = get_net(nums[0])
    cat = get_cat(net, nums[1]) if net and len(nums) > 1 else None
    if cat is None:
        return None
    if kind == "c":
        return {"title": f"📂 {net} › {cat}", "store": ui["cat_styles"], "key": f"{net}|{cat}", "default": ui_default_style("def_cat_style"),
                "next": ("📦 Xizmatlar ranglari", f"cl_s_{nums[0]}_{nums[1]}"), "back": f"cl_c_{nums[0]}"}
    if kind == "s":
        items = get_items(net, cat)
        if len(nums) < 3 or nums[2] >= len(items):
            return None
        it = items[nums[2]]
        return {"title": f"📦 {it['name']}", "store": it, "key": "style", "default": ui_default_style("def_srv_style"),
                "next": None, "back": f"cl_s_{nums[0]}_{nums[1]}"}
    return None


def style_view(kind, nums):
    t = style_target(kind, nums)
    if not t:
        return None
    cur = resolve_style(t["store"].get(t["key"]), t["default"])
    base = f"{kind}_" + "_".join(str(n) for n in nums)
    text = (
        "🎨 <b>Tugma rangi</b>\n\n"
        f"<b>Tugma:</b> {escape(t['title'])}\n"
        f"<b>Rangi:</b> {COLOR_LABELS[cur]}\n\n"
        "🎨 Rangni quyidan tanlang:"
    )

    def color_btn(ck):
        st = COLOR_CB[ck]
        label = COLOR_LABELS[st]
        if st == cur:
            label = "✅ " + label
        return InlineKeyboardButton(text=label, callback_data=f"cc_{base}_{ck}", **sk(st))

    rows = [
        [color_btn("none"), color_btn("primary")],
        [color_btn("success"), color_btn("danger")],
        [InlineKeyboardButton(text="↩️ Asliga qaytarish", callback_data=f"cc_{base}_def")],
    ]
    if t["next"]:
        rows.append([InlineKeyboardButton(text=t["next"][0], callback_data=t["next"][1])])
    rows.append(back_btn(t["back"]))
    return text, kb(rows)


@dp.callback_query(F.data == "noop")
async def noop_callback(call: types.CallbackQuery):
    await call.answer()


@dp.callback_query(F.data == "abt_delete_msg")
async def admin_buttons_delete_cb(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    try:
        await call.message.delete()
    except Exception:
        pass
    await call.answer()


@dp.message(lambda m: bool(m.text) and is_admin_btn(m.text, "adm_bot_btns"))
async def bot_buttons_menu_handler(message: types.Message, state: FSMContext):
    await state.clear()
    if has_perm(message.from_user.id, "adm_bot_btns"):
        await message.answer(buttons_home_text(), reply_markup=buttons_home_markup(), parse_mode="HTML")


@dp.callback_query(F.data == "bt_home")
async def bot_buttons_home_cb(call: types.CallbackQuery, state: FSMContext):
    if is_admin(call.from_user.id):
        await state.clear()
        await safe_edit(call.message, buttons_home_text(), buttons_home_markup(), parse_mode="HTML")
        await call.answer()


@dp.callback_query(F.data == "bt_inner")
async def bot_buttons_inner_cb(call: types.CallbackQuery, state: FSMContext):
    if is_admin(call.from_user.id):
        await state.clear()
        await safe_edit(call.message, inner_text(), inner_markup())
        await call.answer()


@dp.callback_query(F.data.in_({f"bt_{k}" for k in BTN_KEYS}))
async def bot_button_view_cb(call: types.CallbackQuery, state: FSMContext):
    if is_admin(call.from_user.id):
        await state.clear()
        key = call.data.split("_")[1]
        text, markup = button_edit_view(key)
        await safe_edit(call.message, text, markup, parse_mode="HTML")
        await call.answer()


@dp.callback_query(F.data.startswith("bt_col_"))
async def bot_button_color_cb(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    _, _, key, ck = call.data.split("_")
    if key not in BTN_KEYS or ck not in COLOR_CB:
        await call.answer("Noma'lum tugma", show_alert=True)
        return
    db_data["ui"]["buttons"].setdefault(key, {})["style"] = COLOR_CB[ck]
    save_data(db_data)
    text, markup = button_edit_view(key)
    await safe_edit(call.message, text, markup, parse_mode="HTML")
    await call.answer("🎨 Rang o'zgartirildi")


@dp.callback_query(F.data.startswith("bt_ren_"))
async def bot_button_rename_start(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    key = call.data.split("_")[2]
    if key not in BTN_KEYS:
        await call.answer("Noma'lum tugma", show_alert=True)
        return
    await state.set_state(AdminState.waiting_for_btn_name)
    await state.update_data(key=key)
    await safe_edit(
        call.message,
        f"✏️ [{btn_text(key)}] tugmasi uchun yangi nom yuboring:\n\nPremium emoji bilan yuborsangiz, uning ID si saqlanadi.",
        kb([back_btn(f"bt_{key}")]),
    )
    await call.answer()


@dp.callback_query(F.data.startswith("bt_txt_"))
async def info_text_start(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    key = call.data.split("_")[2]
    if key not in INFO_KEYS:
        await call.answer("Noma'lum tugma", show_alert=True)
        return
    await state.set_state(AdminState.waiting_for_info_text)
    await state.update_data(key=key)
    await safe_edit(
        call.message,
        f"📝 [{btn_text(key)}] bo'limi uchun yangi matnni yuboring:\n\n"
        f"Hozirgi matn:\n{info_text(key, OWNER_ID)}\n\n"
        "Matnda {id} yozsangiz, o'rniga foydalanuvchining ID si chiqadi.",
        kb([back_btn(f"bt_{key}")]),
    )
    await call.answer()


@dp.callback_query(F.data.startswith("bt_rst_"))
async def bot_button_reset_cb(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    key = call.data.split("_")[2]
    if key not in BTN_KEYS:
        await call.answer("Noma'lum tugma", show_alert=True)
        return
    reset_button(key)
    save_data(db_data)
    text, markup = button_edit_view(key)
    await safe_edit(call.message, text, markup, parse_mode="HTML")
    await call.answer("↩️ Asliga qaytarildi")


# --- tarmoq / bo'lim / xizmat ranglari
@dp.callback_query(F.data.startswith("cs_"))
async def style_view_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.clear()
    parts = call.data.split("_")
    v = style_view(parts[1], [int(x) for x in parts[2:]])
    if not v:
        await call.answer("Topilmadi", show_alert=True)
        return
    await safe_edit(call.message, v[0], v[1], parse_mode="HTML")
    await call.answer()


@dp.callback_query(F.data.startswith("cc_"))
async def style_set_cb(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    parts = call.data.split("_")
    kind, ck = parts[1], parts[-1]
    nums = [int(x) for x in parts[2:-1]]
    t = style_target(kind, nums)
    if not t or (ck != "def" and ck not in COLOR_CB):
        await call.answer("Topilmadi", show_alert=True)
        return
    if ck == "def":
        t["store"].pop(t["key"], None)
    else:
        t["store"][t["key"]] = ck
    save_data(db_data)
    v = style_view(kind, nums)
    await safe_edit(call.message, v[0], v[1], parse_mode="HTML")
    await call.answer("🎨 Rang o'zgartirildi")


@dp.callback_query(F.data.startswith("cl_c_"))
async def style_cat_list_cb(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    ni = int(call.data.split("_")[2])
    net = get_net(ni)
    cats = db_data["services"].get(net, []) if net else []
    if not cats:
        await call.answer("⚠️ Bo'limlar mavjud emas!", show_alert=True)
        return
    rows = grid([
        InlineKeyboardButton(text=c, callback_data=f"cs_c_{ni}_{ci}", **sk(cat_style(net, c)))
        for ci, c in enumerate(cats)
    ])
    rows.append(back_btn(f"cs_n_{ni}"))
    await safe_edit(call.message, f"📂 {net} bo'limlari — rangini o'zgartirish uchun tanlang:", kb(rows))
    await call.answer()


@dp.callback_query(F.data.startswith("cl_s_"))
async def style_srv_list_cb(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    _, _, ni, ci = call.data.split("_")
    ni, ci = int(ni), int(ci)
    net = get_net(ni)
    cat = get_cat(net, ci) if net else None
    items = get_items(net, cat) if cat else []
    if not items:
        await call.answer("⚠️ Xizmatlar mavjud emas!", show_alert=True)
        return
    rows = [
        [InlineKeyboardButton(text=it["name"], callback_data=f"cs_s_{ni}_{ci}_{si}", **sk(srv_style(it)))]
        for si, it in enumerate(items)
    ]
    rows.append(back_btn(f"cs_c_{ni}_{ci}"))
    await safe_edit(call.message, f"📦 {cat} xizmatlari — rangini o'zgartirish uchun tanlang:", kb(rows))
    await call.answer()


# --- Barcha bo'lim / xizmat tugmalarining umumiy rangi (admin panel)
GC_KINDS = {
    "c": ("def_cat_style", "📂 Bo'limlar"),
    "s": ("def_srv_style", "📦 Xizmatlar"),
}


def gc_home_view():
    cc = ui_default_style("def_cat_style")
    sc = ui_default_style("def_srv_style")
    text = (
        "🎨 <b>Xizmat va bo'lim ranglari</b>\n\n"
        f"📂 Bo'limlar: {COLOR_LABELS[cc]}\n"
        f"📦 Xizmatlar: {COLOR_LABELS[sc]}\n\n"
        "<blockquote>Rang tanlasangiz — barcha bo'lim/xizmat tugmalari (🚀 Xizmat ulash orqali "
        "qo'shilganlari ham, keyin qo'shiladiganlari ham) shu rangda bo'ladi. "
        "Alohida tugma rangini keyin ham o'zgartirsangiz bo'ladi.</blockquote>"
    )
    rows = [
        [InlineKeyboardButton(text=f"📂 Bo'limlar: {COLOR_LABELS[cc]}", callback_data="gc_k_c", **sk(cc))],
        [InlineKeyboardButton(text=f"📦 Xizmatlar: {COLOR_LABELS[sc]}", callback_data="gc_k_s", **sk(sc))],
        [InlineKeyboardButton(text="🔵 Hammasini ko'k qilish", callback_data="gc_all_blue", style="primary")],
        back_btn("bt_home"),
    ]
    return text, kb(rows)


def gc_kind_view(kind):
    name, title = GC_KINDS[kind]
    cur = ui_default_style(name)
    text = (
        f"🎨 <b>{title} rangi</b>\n\n"
        f"<b>Hozirgi rang:</b> {COLOR_LABELS[cur]}\n\n"
        "Rangni tanlang — hamma shu turdagi tugmalarga qo'llanadi (alohida qo'yilgan ranglar ham almashadi):"
    )

    def color_btn(ck):
        st = COLOR_CB[ck]
        label = COLOR_LABELS[st]
        if st == cur:
            label = "✅ " + label
        return InlineKeyboardButton(text=label, callback_data=f"gc_set_{kind}_{ck}", **sk(st))

    rows = [
        [color_btn("none"), color_btn("primary")],
        [color_btn("success"), color_btn("danger")],
        back_btn("gc_home"),
    ]
    return text, kb(rows)


def gc_apply(kind, ck):
    """Umumiy rangni saqlaydi va shu turdagi barcha alohida ranglarni tozalaydi."""
    name, _ = GC_KINDS[kind]
    db_data["ui"][name] = ck
    if kind == "c":
        db_data["ui"]["cat_styles"].clear()
    else:
        for lst in db_data["items"].values():
            for it in lst:
                it.pop("style", None)


@dp.callback_query(F.data == "gc_home")
async def gc_home_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.clear()
    v = gc_home_view()
    await safe_edit(call.message, v[0], v[1], parse_mode="HTML")
    await call.answer()


@dp.callback_query(F.data.startswith("gc_k_"))
async def gc_kind_cb(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    kind = call.data.replace("gc_k_", "")
    if kind not in GC_KINDS:
        await call.answer("Topilmadi", show_alert=True)
        return
    v = gc_kind_view(kind)
    await safe_edit(call.message, v[0], v[1], parse_mode="HTML")
    await call.answer()


@dp.callback_query(F.data.startswith("gc_set_"))
async def gc_set_cb(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    _, _, kind, ck = call.data.split("_")
    if kind not in GC_KINDS or ck not in COLOR_CB:
        await call.answer("Topilmadi", show_alert=True)
        return
    gc_apply(kind, ck)
    save_data(db_data)
    v = gc_kind_view(kind)
    await safe_edit(call.message, v[0], v[1], parse_mode="HTML")
    await call.answer("🎨 Barcha tugmalar rangi o'zgartirildi")


@dp.callback_query(F.data == "gc_all_blue")
async def gc_all_blue_cb(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    gc_apply("c", "primary")
    gc_apply("s", "primary")
    save_data(db_data)
    v = gc_home_view()
    await safe_edit(call.message, v[0], v[1], parse_mode="HTML")
    await call.answer("🔵 Hammasi ko'k qilindi")


@dp.message(F.text == "Boshqaruv 🗄️")
async def admin_panel_handler(message: types.Message, state: FSMContext):
    await state.clear()
    uid = message.from_user.id
    if is_admin(uid):
        await message.reply("Admin Panel", reply_markup=build_admin_kb(uid))


# ---------------------------------------------------------------- ADMIN: REFERAL / KUNLIK BONUS SOZLAMALARI
def referral_settings_text():
    s = db_data["settings"]
    return (
        "💸 Referal va bonus sozlamalari\n\n"
        f"🔗 Referal narxi: {fmt_money(s.get('referral_bonus', 0))} so'm\n"
        f"🎁 Kunlik bonus: {fmt_money(s.get('daily_bonus', 0))} so'm"
    )


def referral_settings_markup():
    return kb([
        [InlineKeyboardButton(text="✏️ Referal narxini o'zgartirish", callback_data="set_ref_amt")],
        [InlineKeyboardButton(text="✏️ Kunlik bonusni o'zgartirish", callback_data="set_daily_amt")],
        [InlineKeyboardButton(text="📊 Referal hisobot (kim kimni taklif qilgan)", callback_data="ref_rep_0", style="primary")],
    ])


@dp.message(lambda m: bool(m.text) and is_admin_btn(m.text, "adm_referral"))
async def referral_settings_handler(message: types.Message, state: FSMContext):
    await state.clear()
    if has_perm(message.from_user.id, "adm_referral"):
        await message.answer(referral_settings_text(), reply_markup=referral_settings_markup())


@dp.callback_query(F.data == "set_ref_amt")
async def set_ref_amt_start(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.set_state(AdminState.waiting_for_referral_amount)
    await safe_edit(
        call.message,
        "🔗 Har bir taklif (referal) uchun beriladigan summani kiriting (so'mda):\n\nMasalan: 1000",
        None,
    )
    await call.answer()


@dp.callback_query(F.data == "set_daily_amt")
async def set_daily_amt_start(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.set_state(AdminState.waiting_for_daily_bonus_amount)
    await safe_edit(
        call.message,
        "🎁 Kunlik bonus summasini kiriting (so'mda):\n\nMasalan: 500",
        None,
    )
    await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_referral_amount))
async def process_referral_amount(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        amount = float((message.text or "").replace(",", ".").replace(" ", ""))
    except ValueError:
        await message.answer("❌ Faqat son kiriting. Masalan: 1000")
        return
    if amount < 0:
        await message.answer("❌ Summa manfiy bo'lmasin:")
        return
    db_data["settings"]["referral_bonus"] = amount
    save_data(db_data)
    await state.clear()
    await message.answer("✅ Referal narxi yangilandi!\n\n" + referral_settings_text(), reply_markup=referral_settings_markup())


@dp.message(StateFilter(AdminState.waiting_for_daily_bonus_amount))
async def process_daily_bonus_amount(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        amount = float((message.text or "").replace(",", ".").replace(" ", ""))
    except ValueError:
        await message.answer("❌ Faqat son kiriting. Masalan: 500")
        return
    if amount < 0:
        await message.answer("❌ Summa manfiy bo'lmasin:")
        return
    db_data["settings"]["daily_bonus"] = amount
    save_data(db_data)
    await state.clear()
    await message.answer("✅ Kunlik bonus yangilandi!\n\n" + referral_settings_text(), reply_markup=referral_settings_markup())


@dp.callback_query(F.data == "adm_referral_home")
async def referral_home_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.clear()
    await safe_edit(call.message, referral_settings_text(), referral_settings_markup())
    await call.answer()


# ---------------------------------------------------------------- ADMIN: REFERAL HISOBOTI (kim kimni taklif qilgan)
REF_PAGE_SIZE = 10


def referral_report_rows():
    """Har bir referal qilgan foydalanuvchi bo'yicha: nechta odam taklif qilgani va jami ishlagan bonusi.
    referral_log asosida hisoblanadi — bonus miqdori keyinchalik o'zgartirilgan bo'lsa ham, har bir
    taklif o'sha paytdagi bonus bilan saqlanadi, shuning uchun tarixiy summasi doim to'g'ri chiqadi."""
    totals = {}
    for ev in db_data.get("referral_log", []):
        ref = ev.get("referrer")
        if not ref:
            continue
        t = totals.setdefault(ref, {"count": 0, "bonus": 0})
        t["count"] += 1
        t["bonus"] += ev.get("bonus", 0) or 0
    rows = [(ref, t["count"], t["bonus"]) for ref, t in totals.items()]
    rows.sort(key=lambda r: (-r[2], -r[1]))
    return rows


def referral_report_text(page):
    rows = referral_report_rows()
    if not rows:
        return (
            "📊 Referal hisobot\n\n⚠️ Hozircha hech kim referal havolasi orqali odam taklif qilmagan.",
            kb([back_btn("adm_referral_home")]),
        )
    pages = max(1, (len(rows) + REF_PAGE_SIZE - 1) // REF_PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    chunk = rows[page * REF_PAGE_SIZE:(page + 1) * REF_PAGE_SIZE]
    total_count = sum(r[1] for r in rows)
    total_bonus = sum(r[2] for r in rows)
    text = (
        "📊 Referal hisobot — kim kimni taklif qilgan\n\n"
        f"👥 Referal qilganlar: {len(rows)} ta\n"
        f"🔗 Jami takliflar: {total_count} ta\n"
        f"💰 Jami ishlangan bonus: {fmt_money(total_bonus)} so'm\n\n"
        f"📄 Sahifa {page + 1}/{pages} — batafsil ko'rish uchun birini bosing:"
    )
    buttons = [
        [InlineKeyboardButton(
            text=f"{i}. {user_label(ref)} — {cnt} ta / {fmt_money(bonus)} so'm",
            callback_data=f"ref_det_{ref}_0",
        )]
        for i, (ref, cnt, bonus) in enumerate(chunk, page * REF_PAGE_SIZE + 1)
    ]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"ref_rep_{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton(text="➡️", callback_data=f"ref_rep_{page + 1}"))
    if nav:
        buttons.append(nav)
    buttons.append(back_btn("adm_referral_home"))
    return text, kb(buttons)


def referral_detail_text(ref_uid, page):
    events = [e for e in db_data.get("referral_log", []) if e.get("referrer") == ref_uid]
    events.sort(key=lambda e: e.get("date", ""), reverse=True)
    if not events:
        return f"⚠️ {user_label(ref_uid)} hali hech kimni taklif qilmagan.", kb([back_btn("ref_rep_0")])
    pages = max(1, (len(events) + REF_PAGE_SIZE - 1) // REF_PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    chunk = events[page * REF_PAGE_SIZE:(page + 1) * REF_PAGE_SIZE]
    total_bonus = sum(e.get("bonus", 0) or 0 for e in events)
    lines = [
        f"{i}. {user_label(e.get('referred', ''))} — 📅 {e.get('date', '—')} — 💰 {fmt_money(e.get('bonus', 0))} so'm"
        for i, e in enumerate(chunk, page * REF_PAGE_SIZE + 1)
    ]
    text = (
        f"👤 {user_label(ref_uid)} taklif qilganlar\n\n"
        f"🔗 Jami: {len(events)} ta — 💰 {fmt_money(total_bonus)} so'm\n\n"
        + "\n".join(lines)
        + f"\n\n📄 Sahifa {page + 1}/{pages}"
    )
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"ref_det_{ref_uid}_{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton(text="➡️", callback_data=f"ref_det_{ref_uid}_{page + 1}"))
    rows = [nav] if nav else []
    rows.append(back_btn("ref_rep_0"))
    return text, kb(rows)


@dp.callback_query(F.data.startswith("ref_rep_"))
async def referral_report_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.clear()
    page = int(call.data.replace("ref_rep_", ""))
    text, markup = referral_report_text(page)
    await safe_edit(call.message, text, markup)
    await call.answer()


@dp.callback_query(F.data.startswith("ref_det_"))
async def referral_detail_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.clear()
    payload = call.data[len("ref_det_"):]
    ref_uid, _, page_s = payload.rpartition("_")
    page = int(page_s) if page_s.isdigit() else 0
    text, markup = referral_detail_text(ref_uid, page)
    await safe_edit(call.message, text, markup)
    await call.answer()


# ---------------------------------------------------------------- MAJBURIY A'ZOLIK (KANALLAR)
_sub_ok = {}          # uid -> oxirgi muvaffaqiyatli tekshiruv vaqti (keshi)
_pending_start = {}   # uid -> a'zo bo'lmasdan oldin yuborgan /start xabari (referal yo'qolmasligi uchun)
SUB_CACHE_TTL = 120   # sekund: a'zo bo'lgan foydalanuvchi qayta-qayta tekshirilmaydi


def force_channels():
    """Majburiy a'zolik yoqilgan bo'lsa kanallar ro'yxati, aks holda bo'sh ro'yxat."""
    st = db_data["settings"]
    if not st.get("force_sub_on", True):
        return []
    return st.get("force_channels", [])


async def is_member(uid, ch):
    try:
        m = await bot.get_chat_member(ch["id"], uid)
    except Exception as e:
        # bot kanaldan chiqarilgan yoki boshqa xato: foydalanuvchilarni bloklab qo'ymaymiz
        print("Majburiy a'zolikni tekshirishda xato:", ch.get("title"), e)
        return True
    status = getattr(m, "status", "")
    status = getattr(status, "value", status)
    if status in ("member", "administrator", "creator"):
        return True
    if status == "restricted":
        return bool(getattr(m, "is_member", False))
    return False


async def missing_channels(uid, channels):
    """Foydalanuvchi a'zo bo'lmagan kanallar (hammasiga a'zo bo'lsa — bo'sh ro'yxat)."""
    t = _sub_ok.get(uid)
    if t and time.time() - t < SUB_CACHE_TTL:
        return []
    missing = [ch for ch in channels if not await is_member(uid, ch)]
    if not missing:
        _sub_ok[uid] = time.time()
    return missing


FORCE_TEXT = (
    "📢 Botdan foydalanish uchun majburiy a'zo kanallarga a'zo bo'lishingiz kerak!\n\n"
    "Quyidagi kanallarga a'zo bo'ling va «✅ A'zo bo'ldim» tugmasini bosing 👇"
)


def force_markup(missing):
    rows = [[InlineKeyboardButton(text=f"📢 {ch.get('title') or 'Kanal'}", url=ch["url"])] for ch in missing]
    rows.append([InlineKeyboardButton(text="✅ A'zo bo'ldim", callback_data="fs_check", **sk("success"))])
    return kb(rows)


async def force_sub_gate(event, user):
    """True qaytarsa — foydalanuvchi a'zo emas va handler ishga tushmasligi kerak."""
    if user.id == OWNER_ID:
        return False
    if isinstance(event, types.CallbackQuery) and event.data == "fs_check":
        return False
    channels = force_channels()
    if not channels:
        return False
    missing = await missing_channels(user.id, channels)
    if not missing:
        return False  # avvaldan a'zo bo'lgan — hech narsa chiqmaydi
    if isinstance(event, types.Message) and (event.text or "").startswith("/start"):
        _pending_start[user.id] = event
    try:
        await bot.send_message(user.id, FORCE_TEXT, reply_markup=force_markup(missing))
    except Exception as e:
        print("Majburiy a'zolik xabarini yuborishda xato:", e)
    if isinstance(event, types.CallbackQuery):
        try:
            await event.answer()
        except Exception:
            pass
    return True


@dp.callback_query(F.data == "fs_check")
async def fs_check_cb(call: types.CallbackQuery, state: FSMContext):
    uid = call.from_user.id
    _sub_ok.pop(uid, None)
    channels = force_channels() if uid != OWNER_ID else []
    missing = await missing_channels(uid, channels) if channels else []
    if missing:
        await call.answer("❌ Siz hali barcha kanallarga a'zo bo'lmadingiz!", show_alert=True)
        await safe_edit(call.message, FORCE_TEXT, force_markup(missing))
        return
    try:
        await call.message.delete()
    except Exception:
        pass
    pending = _pending_start.pop(uid, None)
    if pending:
        try:
            await process_referral(pending)
        except Exception as e:
            print("Referalni qayta ishlashda xato:", e)
    await bot.send_message(uid, "✅ Rahmat! Endi botdan foydalanishingiz mumkin.\n\n🖥️ Asosiy menyudasiz", reply_markup=main_kb(uid))
    await call.answer()


# --- Admin: majburiy a'zolik sozlamalari
def force_admin_text():
    st = db_data["settings"]
    chs = st.get("force_channels", [])
    on = st.get("force_sub_on", True)
    lines = [
        "📢 Majburiy a'zolik",
        "",
        "Holati: " + ("✅ Yoqilgan" if on else "⛔ O'chirilgan"),
        f"Kanallar: {len(chs)} ta",
    ]
    for i, ch in enumerate(chs, 1):
        uname = f" (@{ch['username']})" if ch.get("username") else " (yopiq kanal)"
        lines.append(f"{i}. {ch.get('title') or ch['id']}{uname}")
    if not chs:
        lines += ["", "Hozircha kanal qo'shilmagan."]
    lines += ["", "ℹ️ Bot har bir kanalda admin bo'lishi shart.", "🗑 tugmasi kanalni ro'yxatdan o'chiradi."]
    return "\n".join(lines)


def force_admin_markup():
    st = db_data["settings"]
    rows = [[InlineKeyboardButton(text="➕ Kanal qo'shish", callback_data="fs_add", **sk("success"))]]
    on = st.get("force_sub_on", True)
    rows.append([InlineKeyboardButton(
        text="⛔ O'chirish" if on else "✅ Yoqish", callback_data="fs_toggle",
        **sk("danger" if on else "success"))])
    for i, ch in enumerate(st.get("force_channels", [])):
        rows.append([InlineKeyboardButton(text=f"🗑 {ch.get('title') or ch['id']}", callback_data=f"fs_del_{i}")])
    return kb(rows)


@dp.message(lambda m: bool(m.text) and is_admin_btn(m.text, "adm_forced"))
async def force_admin_handler(message: types.Message, state: FSMContext):
    await state.clear()
    if has_perm(message.from_user.id, "adm_forced"):
        await message.answer(force_admin_text(), reply_markup=force_admin_markup())


@dp.callback_query(F.data == "fs_home")
async def force_admin_home_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.clear()
    await safe_edit(call.message, force_admin_text(), force_admin_markup())
    await call.answer()


@dp.callback_query(F.data == "fs_toggle")
async def force_toggle_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    st = db_data["settings"]
    st["force_sub_on"] = not st.get("force_sub_on", True)
    _sub_ok.clear()
    save_data(db_data)
    await safe_edit(call.message, force_admin_text(), force_admin_markup())
    await call.answer("✅ Yoqildi" if st["force_sub_on"] else "⛔ O'chirildi")


@dp.callback_query(F.data.startswith("fs_del_"))
async def force_delete_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    idx = int(call.data.rsplit("_", 1)[1])
    chs = db_data["settings"].get("force_channels", [])
    if 0 <= idx < len(chs):
        chs.pop(idx)
        _sub_ok.clear()
        save_data(db_data)
    await safe_edit(call.message, force_admin_text(), force_admin_markup())
    await call.answer("🗑 O'chirildi")


@dp.callback_query(F.data == "fs_add")
async def force_add_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.set_state(AdminState.waiting_for_force_channel)
    await safe_edit(
        call.message,
        "📢 Kanalni yuboring:\n\n"
        "• @username (masalan @kanalim)\n"
        "• yoki kanal ID si (masalan -1001234567890)\n"
        "• yoki kanaldan istalgan postni forward qiling\n\n"
        "⚠️ Avval botni shu kanalga ADMIN qilib qo'shing!",
        kb([back_btn("fs_home")]),
    )
    await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_force_channel))
async def force_add_process(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    back = kb([back_btn("fs_home")])
    ref = None
    fo = getattr(message, "forward_origin", None)
    fchat = getattr(fo, "chat", None) or getattr(message, "forward_from_chat", None)
    if fchat is not None:
        ref = fchat.id
    else:
        raw = (message.text or "").strip()
        if re.fullmatch(r"-?\d+", raw):
            ref = int(raw)
        else:
            m = re.search(r"(?:t\.me/|@)([A-Za-z][A-Za-z0-9_]{3,})", raw) or re.fullmatch(r"([A-Za-z][A-Za-z0-9_]{3,})", raw)
            if m:
                ref = "@" + m.group(1)
    if ref is None:
        await message.answer("❌ Kanal aniqlanmadi. @username, ID yoki forward xabar yuboring:", reply_markup=back)
        return
    try:
        chat = await bot.get_chat(ref)
    except Exception:
        await message.answer("❌ Kanal topilmadi. Username/ID to'g'riligini va bot kanalda borligini tekshiring:", reply_markup=back)
        return
    if str(getattr(chat, "type", "")) not in ("channel", "supergroup", "ChatType.CHANNEL", "ChatType.SUPERGROUP"):
        await message.answer("❌ Bu kanal yoki guruh emas. Boshqasini yuboring:", reply_markup=back)
        return
    try:
        me = await bot.get_me()
        bm = await bot.get_chat_member(chat.id, me.id)
        bstatus = getattr(getattr(bm, "status", ""), "value", getattr(bm, "status", ""))
    except Exception:
        bstatus = ""
    if bstatus not in ("administrator", "creator"):
        await message.answer("❌ Bot bu kanalda admin emas! Avval botni kanalga admin qiling, keyin qayta yuboring:", reply_markup=back)
        return
    chs = db_data["settings"].setdefault("force_channels", [])
    if any(c["id"] == chat.id for c in chs):
        await message.answer("⚠️ Bu kanal allaqachon qo'shilgan. Boshqasini yuboring:", reply_markup=back)
        return
    if chat.username:
        url = f"https://t.me/{chat.username}"
    else:
        try:
            link = await bot.create_chat_invite_link(chat.id)
            url = link.invite_link
        except Exception:
            await message.answer(
                "❌ Bu yopiq kanal uchun havola yaratib bo'lmadi. Botga «Havola orqali taklif qilish» huquqini bering va qayta yuboring:",
                reply_markup=back,
            )
            return
    chs.append({"id": chat.id, "title": chat.title or str(chat.id), "url": url, "username": chat.username})
    _sub_ok.clear()
    save_data(db_data)
    await state.clear()
    await message.answer("✅ Kanal qo'shildi!\n\n" + force_admin_text(), reply_markup=force_admin_markup())


# ---------------------------------------------------------------- BUYURTMA KANALI
def order_channel():
    return db_data["settings"].get("order_channel")


def order_channel_text():
    ch = order_channel()
    if ch:
        uname = f" (@{ch['username']})" if ch.get("username") else " (yopiq kanal)"
        return (
            "📡 Buyurtma kanali\n\n"
            f"Biriktirilgan: {ch.get('title') or ch['id']}{uname}\n\n"
            "Yangi buyurtma tushganda shu kanalga xabar yuboriladi."
        )
    return (
        "📡 Buyurtma kanali\n\n"
        "Hozircha kanal biriktirilmagan.\n\n"
        "Yangi buyurtma tushganda xabar yuborish uchun kanal biriktiring."
    )


def order_channel_markup():
    ch = order_channel()
    rows = []
    if ch:
        rows.append([InlineKeyboardButton(text="✏️ Almashtirish", callback_data="ordch_add", **sk("primary"))])
        rows.append([InlineKeyboardButton(text="🗑 Olib tashlash", callback_data="ordch_del", **sk("danger"))])
    else:
        rows.append([InlineKeyboardButton(text="➕ Kanal biriktirish", callback_data="ordch_add", **sk("success"))])
    return kb(rows)


@dp.message(lambda m: bool(m.text) and is_admin_btn(m.text, "adm_channel"))
async def order_channel_handler(message: types.Message, state: FSMContext):
    await state.clear()
    if has_perm(message.from_user.id, "adm_channel"):
        await message.answer(order_channel_text(), reply_markup=order_channel_markup())


@dp.callback_query(F.data == "ordch_home")
async def ordch_home_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.clear()
    await safe_edit(call.message, order_channel_text(), order_channel_markup())
    await call.answer()


@dp.callback_query(F.data == "ordch_del")
async def ordch_del_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    db_data["settings"]["order_channel"] = None
    save_data(db_data)
    await safe_edit(call.message, order_channel_text(), order_channel_markup())
    await call.answer("🗑 Olib tashlandi")


@dp.callback_query(F.data == "ordch_add")
async def ordch_add_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.set_state(AdminState.waiting_for_order_channel)
    await safe_edit(
        call.message,
        "📡 Kanalni yuboring:\n\n"
        "• @username (masalan @kanalim)\n"
        "• yoki kanal ID si (masalan -1001234567890)\n"
        "• yoki kanaldan istalgan postni forward qiling\n\n"
        "⚠️ Avval botni shu kanalga ADMIN qilib qo'shing!",
        kb([back_btn("ordch_home")]),
    )
    await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_order_channel))
async def ordch_process(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    back = kb([back_btn("ordch_home")])
    ref = None
    fo = getattr(message, "forward_origin", None)
    fchat = getattr(fo, "chat", None) or getattr(message, "forward_from_chat", None)
    if fchat is not None:
        ref = fchat.id
    else:
        raw = (message.text or "").strip()
        if re.fullmatch(r"-?\d+", raw):
            ref = int(raw)
        else:
            m = re.search(r"(?:t\.me/|@)([A-Za-z][A-Za-z0-9_]{3,})", raw) or re.fullmatch(r"([A-Za-z][A-Za-z0-9_]{3,})", raw)
            if m:
                ref = "@" + m.group(1)
    if ref is None:
        await message.answer("❌ Kanal aniqlanmadi. @username, ID yoki forward xabar yuboring:", reply_markup=back)
        return
    try:
        chat = await bot.get_chat(ref)
    except Exception:
        await message.answer("❌ Kanal topilmadi. Username/ID to'g'riligini va bot kanalda borligini tekshiring:", reply_markup=back)
        return
    if str(getattr(chat, "type", "")) not in ("channel", "supergroup", "ChatType.CHANNEL", "ChatType.SUPERGROUP"):
        await message.answer("❌ Bu kanal yoki guruh emas. Boshqasini yuboring:", reply_markup=back)
        return
    try:
        me = await bot.get_me()
        bm = await bot.get_chat_member(chat.id, me.id)
        bstatus = getattr(getattr(bm, "status", ""), "value", getattr(bm, "status", ""))
    except Exception:
        bstatus = ""
    if bstatus not in ("administrator", "creator"):
        await message.answer("❌ Bot bu kanalda admin emas! Avval botni kanalga admin qiling, keyin qayta yuboring:", reply_markup=back)
        return
    db_data["settings"]["order_channel"] = {"id": chat.id, "title": chat.title or str(chat.id), "username": chat.username}
    save_data(db_data)
    await state.clear()
    await message.answer("✅ Kanal biriktirildi!\n\n" + order_channel_text(), reply_markup=order_channel_markup())


async def send_order_channel_post(order_id, it, qty, price, user, link):
    ch = order_channel()
    if not ch:
        return
    bot_username = await get_bot_username()
    u = get_user(user.id)
    text = (
        f"📦 Buyurtmalar @{bot_username}\n\n"
        f"🆕 Yangi buyurtma (@{bot_username})\n"
        f"☎️ ADMIN {OWNER_ID}\n\n"
        f"🛍 Buyurtma ID raqami: {order_id}\n"
        f"🆔 Xizmat id raqami: {it.get('sid')}\n"
        f"🔢 Buyurtma miqdori: {qty} ta\n"
        f"📊 Buyurtma narxi: {fmt_money(price)} so'm\n"
        f"📖 Xizmat nomi: {it['name']}\n"
        f"👤 Buyurtmachi: {user.first_name or user.id}\n"
        f"🆔 IDisi: {user.id}\n"
        f"🔗 Havola: {link}\n"
        f"💸 Buyurtmachini balansi: {fmt_money(u['balance'])} so'm"
    )
    rows = [[
        InlineKeyboardButton(text="🔍 Buyurtma xolati", callback_data=f"ordch_st_{order_id}"),
        InlineKeyboardButton(text="👤 Buyurtmachini ko'rish", callback_data=f"ordch_us_{user.id}"),
    ]]
    try:
        await bot.send_message(ch["id"], text, reply_markup=kb(rows))
    except Exception as e:
        print("Buyurtma kanaliga yuborishda xato:", e)


@dp.callback_query(F.data.startswith("ordch_st_"))
async def ordch_status_cb(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("⛔ Faqat admin uchun", show_alert=True)
        return
    order_id = int(call.data.rsplit("_", 1)[1])
    order = next((o for o in db_data["orders"] if o.get("id") == order_id), None)
    if not order:
        await call.answer("⚠️ Buyurtma topilmadi", show_alert=True)
        return
    try:
        await refresh_order(order)
    except Exception:
        pass
    await call.answer(f"📌 Holat: {order.get('status', 'Pending')}", show_alert=True)


@dp.callback_query(F.data.startswith("ordch_us_"))
async def ordch_user_cb(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("⛔ Faqat admin uchun", show_alert=True)
        return
    uid = int(call.data.rsplit("_", 1)[1])
    u = get_user(uid)
    cnt = sum(1 for o in db_data["orders"] if o.get("user_id") == uid)
    await call.answer(
        f"🆔 {uid}\n👛 Balans: {fmt_money(u['balance'])} so'm\n🛒 Buyurtmalar: {cnt} ta",
        show_alert=True,
    )


# ---------------------------------------------------------------- ADMIN: TO'LOV TIZIMLARI
@dp.message(lambda m: bool(m.text) and is_admin_btn(m.text, "adm_payment"))
async def payment_types_handler(message: types.Message, state: FSMContext):
    await state.clear()
    if has_perm(message.from_user.id, "adm_payment"):
        await message.answer(
            "💳 To'lov tizimlari\n\nQaysi turdagi to'lovni sozlaymiz?",
            reply_markup=kb([[InlineKeyboardButton(text="📝 Oddiy to'lov tizimlari", callback_data="pay_list", style="success")]]),
        )


async def show_payment_list(message_or_call):
    items = db_data["payment_systems"]
    if items:
        lines = ["💳 To'lov tizimlari:\n"]
        for i, p in enumerate(items):
            status = "✅" if p.get("active", True) else "🚫"
            lines.append(f"{i+1}. {status} {p['name']}")
        text = "\n".join(lines)
    else:
        text = "⚠️ To'lov tizimlari mavjud emas."

    rows = [[InlineKeyboardButton(text=f"{i+1}. {p['name']}", callback_data=f"pay_view_{i}", style="success")]
            for i, p in enumerate(items)]
    rows.append([InlineKeyboardButton(text="➕ To'lov tizimi qo'shish", callback_data="pay_add")])
    rows.append([InlineKeyboardButton(text="💵 Minimal to'lov", callback_data="pay_min"),
                 InlineKeyboardButton(text="📋 To'lov tavsifi", callback_data="pay_desc")])
    rows.append(back_btn("back_to_pay_types"))
    markup = kb(rows)

    if isinstance(message_or_call, types.Message):
        await message_or_call.answer(text, reply_markup=markup)
    else:
        await safe_edit(message_or_call.message, text, markup)


@dp.callback_query(F.data == "pay_list")
async def pay_list_cb(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    if is_admin(call.from_user.id):
        await show_payment_list(call)
        await call.answer()


@dp.callback_query(F.data == "back_to_pay_types")
async def back_to_pay_types_cb(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    if is_admin(call.from_user.id):
        await safe_edit(
            call.message,
            "💳 To'lov tizimlari\n\nQaysi turdagi to'lovni sozlaymiz?",
            kb([[InlineKeyboardButton(text="📝 Oddiy to'lov tizimlari", callback_data="pay_list", style="success")]]),
        )
        await call.answer()


def payment_item_text(p):
    status = "✅ Faol" if p.get("active", True) else "🚫 Nofaol"
    text = f"{p['name']}\n\nHolat: {status}\n\n💳 Karta: {p['card']}\n👤 Egasi: {p['owner']}"
    if p.get("desc"):
        text += f"\n\n📋 Tavsif: {p['desc']}"
    return text


def payment_item_markup(idx, p):
    toggle_text = "🚫 Nofaollashtirish" if p.get("active", True) else "✅ Faollashtirish"
    rows = [
        [InlineKeyboardButton(text="✏️ Nom", callback_data=f"pay_edit_name_{idx}")],
        [InlineKeyboardButton(text="💳 Karta raqami", callback_data=f"pay_edit_card_{idx}"),
         InlineKeyboardButton(text="👤 Karta egasi", callback_data=f"pay_edit_owner_{idx}")],
        [InlineKeyboardButton(text="📋 Tavsif", callback_data=f"pay_edit_desc_{idx}")],
        [InlineKeyboardButton(text=toggle_text, callback_data=f"pay_toggle_{idx}")],
        [InlineKeyboardButton(text="🗑 O'chirish", callback_data=f"pay_del_{idx}")],
        back_btn("pay_list"),
    ]
    return kb(rows)


@dp.callback_query(F.data.startswith("pay_view_"))
async def pay_view_cb(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    if not is_admin(call.from_user.id):
        return
    idx = int(call.data.replace("pay_view_", ""))
    items = db_data["payment_systems"]
    if idx >= len(items):
        await call.answer("Topilmadi", show_alert=True)
        return
    p = items[idx]
    await safe_edit(call.message, payment_item_text(p), payment_item_markup(idx, p))
    await call.answer()


@dp.callback_query(F.data == "pay_add")
async def pay_add_start(call: types.CallbackQuery, state: FSMContext):
    if is_admin(call.from_user.id):
        await state.set_state(AdminState.waiting_for_pay_name)
        await safe_edit(
            call.message,
            "✏️ To'lov tizimi nomini kiriting:\n\nPremium emoji ishlatsangiz ham bo'ladi. Masalan:\n💳 UzCard",
            kb([back_btn("pay_list")]),
        )
        await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_pay_name))
async def process_pay_name(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    name = (message.text or "").strip()
    if not name:
        await message.answer("❌ Nom bo'sh bo'lmasin:", reply_markup=kb([back_btn("pay_list")]))
        return
    await state.update_data(pay_name=name)
    await state.set_state(AdminState.waiting_for_pay_card)
    await message.answer(
        "💳 Karta raqamini kiriting:\nMisol: 8600 1234 5678 9012",
        reply_markup=kb([back_btn("pay_list")]),
    )


@dp.message(StateFilter(AdminState.waiting_for_pay_card))
async def process_pay_card(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    card = (message.text or "").strip()
    if not card:
        await message.answer("❌ Karta raqami bo'sh bo'lmasin:", reply_markup=kb([back_btn("pay_list")]))
        return
    await state.update_data(pay_card=card)
    await state.set_state(AdminState.waiting_for_pay_owner)
    await message.answer(
        "👤 Karta egasining ism-familiyasini kiriting:\nMisol: Lutfullayev Mansur",
        reply_markup=kb([back_btn("pay_list")]),
    )


@dp.message(StateFilter(AdminState.waiting_for_pay_owner))
async def process_pay_owner(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    owner = (message.text or "").strip()
    if not owner:
        await message.answer("❌ Karta egasi bo'sh bo'lmasin:", reply_markup=kb([back_btn("pay_list")]))
        return
    data = await state.get_data()
    name = data.get("pay_name")
    card = data.get("pay_card")
    db_data["payment_systems"].append({"name": name, "card": card, "owner": owner, "active": True, "desc": ""})
    save_data(db_data)
    await state.clear()
    await message.answer(
        f"✅ To'lov tizimi qo'shildi: {name}",
        reply_markup=kb([[InlineKeyboardButton(text="◀ To'lov tizimlari", callback_data="pay_list", style="primary")]]),
    )


@dp.callback_query(F.data.startswith("pay_toggle_"))
async def pay_toggle_cb(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    idx = int(call.data.replace("pay_toggle_", ""))
    items = db_data["payment_systems"]
    if idx >= len(items):
        await call.answer("Topilmadi", show_alert=True)
        return
    items[idx]["active"] = not items[idx].get("active", True)
    save_data(db_data)
    await safe_edit(call.message, payment_item_text(items[idx]), payment_item_markup(idx, items[idx]))
    await call.answer()


@dp.callback_query(F.data.startswith("pay_del_"))
async def pay_del_cb(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    idx = int(call.data.replace("pay_del_", ""))
    items = db_data["payment_systems"]
    if idx < len(items):
        items.pop(idx)
        save_data(db_data)
        await call.answer("🗑 O'chirildi!", show_alert=True)
    await show_payment_list(call)


@dp.callback_query(F.data.startswith("pay_edit_name_"))
async def pay_edit_name_start(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    idx = int(call.data.replace("pay_edit_name_", ""))
    await state.set_state(AdminState.waiting_for_edit_pay_name)
    await state.update_data(edit_idx=idx)
    await safe_edit(call.message, "✏️ Yangi nom kiriting:", kb([back_btn(f"pay_view_{idx}")]))
    await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_edit_pay_name))
async def process_edit_pay_name(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    idx = data.get("edit_idx")
    name = (message.text or "").strip()
    if idx is not None and idx < len(db_data["payment_systems"]) and name:
        db_data["payment_systems"][idx]["name"] = name
        save_data(db_data)
    await state.clear()
    await message.answer("✅ Nom yangilandi!", reply_markup=kb([back_btn(f"pay_view_{idx}")]))


@dp.callback_query(F.data.startswith("pay_edit_card_"))
async def pay_edit_card_start(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    idx = int(call.data.replace("pay_edit_card_", ""))
    await state.set_state(AdminState.waiting_for_edit_pay_card)
    await state.update_data(edit_idx=idx)
    await safe_edit(call.message, "💳 Yangi karta raqamini kiriting:", kb([back_btn(f"pay_view_{idx}")]))
    await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_edit_pay_card))
async def process_edit_pay_card(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    idx = data.get("edit_idx")
    card = (message.text or "").strip()
    if idx is not None and idx < len(db_data["payment_systems"]) and card:
        db_data["payment_systems"][idx]["card"] = card
        save_data(db_data)
    await state.clear()
    await message.answer("✅ Karta raqami yangilandi!", reply_markup=kb([back_btn(f"pay_view_{idx}")]))


@dp.callback_query(F.data.startswith("pay_edit_owner_"))
async def pay_edit_owner_start(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    idx = int(call.data.replace("pay_edit_owner_", ""))
    await state.set_state(AdminState.waiting_for_edit_pay_owner)
    await state.update_data(edit_idx=idx)
    await safe_edit(call.message, "👤 Karta egasining yangi ism-familiyasini kiriting:", kb([back_btn(f"pay_view_{idx}")]))
    await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_edit_pay_owner))
async def process_edit_pay_owner(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    idx = data.get("edit_idx")
    owner = (message.text or "").strip()
    if idx is not None and idx < len(db_data["payment_systems"]) and owner:
        db_data["payment_systems"][idx]["owner"] = owner
        save_data(db_data)
    await state.clear()
    await message.answer("✅ Karta egasi yangilandi!", reply_markup=kb([back_btn(f"pay_view_{idx}")]))


@dp.callback_query(F.data.startswith("pay_edit_desc_"))
async def pay_edit_desc_start(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    idx = int(call.data.replace("pay_edit_desc_", ""))
    await state.set_state(AdminState.waiting_for_edit_pay_desc)
    await state.update_data(edit_idx=idx)
    await safe_edit(call.message, "📋 Ushbu to'lov tizimi uchun tavsif/izoh kiriting:", kb([back_btn(f"pay_view_{idx}")]))
    await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_edit_pay_desc))
async def process_edit_pay_desc(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    idx = data.get("edit_idx")
    desc = (message.text or "").strip()
    if idx is not None and idx < len(db_data["payment_systems"]):
        db_data["payment_systems"][idx]["desc"] = desc
        save_data(db_data)
    await state.clear()
    await message.answer("✅ Tavsif yangilandi!", reply_markup=kb([back_btn(f"pay_view_{idx}")]))


@dp.callback_query(F.data == "pay_min")
async def pay_min_start(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.set_state(AdminState.waiting_for_min_deposit)
    await safe_edit(call.message, "💵 Yangi minimal to'lov summasini so'mda yuboring:", kb([back_btn("pay_list")]))
    await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_min_deposit))
async def process_min_deposit(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        amount = float((message.text or "").replace(",", ".").replace(" ", ""))
    except ValueError:
        await message.answer("❌ Faqat son kiriting.")
        return
    if amount < 0:
        await message.answer("❌ Summa manfiy bo'lmasin:")
        return
    db_data["settings"]["min_deposit"] = amount
    save_data(db_data)
    await state.clear()
    await message.answer(f"✅ Minimal to'lov: {fmt_money(amount)} saqlandi!", reply_markup=kb([back_btn("pay_list")]))


@dp.callback_query(F.data == "pay_desc")
async def pay_desc_start(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    cur = db_data["settings"].get("deposit_desc") or "(kiritilmagan)"
    await safe_edit(
        call.message,
        f"📋 To'lov tavsifi\n\nHozirgi: {cur}",
        kb([[InlineKeyboardButton(text="✏️ O'zgartirish", callback_data="pay_desc_edit")], back_btn("pay_list")]),
    )
    await call.answer()


@dp.callback_query(F.data == "pay_desc_edit")
async def pay_desc_edit_start(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.set_state(AdminState.waiting_for_deposit_desc)
    await safe_edit(call.message, "📋 Yangi to'lov tavsifini yuboring:", kb([back_btn("pay_list")]))
    await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_deposit_desc))
async def process_deposit_desc(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    text = (message.text or "").strip()
    db_data["settings"]["deposit_desc"] = text
    save_data(db_data)
    await state.clear()
    await message.answer("✅ To'lov tavsifi yangilandi!", reply_markup=kb([back_btn("pay_list")]))


@dp.message(lambda m: bool(m.text) and is_btn(m.text, "services"))
async def services_handler(message: types.Message, state: FSMContext):
    await state.clear()
    k = get_user_services_inline()
    if k:
        await message.answer("📁 Quyidagi ijtimoiy tarmoqlardan birini tanlang.", reply_markup=k)
    else:
        await message.answer("⚠️ Ijtimoiy tarmoqlar mavjud emas!")


# ---------------------------------------------------------------- USER: XIZMATLAR
@dp.callback_query(F.data == "u_back_to_services")
async def user_back_to_services(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    k = get_user_services_inline()
    if k:
        await safe_edit(call.message, "📁 Quyidagi ijtimoiy tarmoqlardan birini tanlang.", k)
    else:
        await safe_edit(call.message, "⚠️ Ijtimoiy tarmoqlar mavjud emas!")
    await call.answer()


@dp.callback_query(F.data == "u_search_start")
async def user_search_start(call: types.CallbackQuery, state: FSMContext):
    await state.set_state(ServiceSearchState.waiting_for_query)
    await safe_edit(
        call.message,
        "🔍 Xizmat qidirish\n\n"
        "🆔 ID raqam yoki xizmat nomini yuboring:\n\n"
        "Misol: 15 yoki Instagram followers",
        kb([[InlineKeyboardButton(text="❌ Bekor qilish", callback_data="u_search_cancel", **sk("danger"))]]),
    )
    await call.answer()


@dp.callback_query(F.data == "u_search_cancel")
async def user_search_cancel(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    k = get_user_services_inline()
    if k:
        await safe_edit(call.message, "📁 Quyidagi ijtimoiy tarmoqlardan birini tanlang.", k)
    else:
        await safe_edit(call.message, "⚠️ Ijtimoiy tarmoqlar mavjud emas!")
    await call.answer()


def find_services_by_query(query):
    """Barcha tarmoq/bo'lim xizmatlari orasidan ID (bid) yoki nomi bo'yicha qidiradi."""
    q = query.strip()
    q_digit = q.isdigit()
    results = []
    for ni, net in enumerate(nets()):
        cats = db_data["services"].get(net, [])
        for ci, cat in enumerate(cats):
            for si, it in enumerate(get_items(net, cat)):
                if q_digit and str(it.get("bid", "")) == q:
                    results.append((ni, ci, si, net, it))
                elif not q_digit and q.lower() in str(it.get("name", "")).lower():
                    results.append((ni, ci, si, net, it))
    return results


def search_result_text(net, it):
    orders = service_orders(it)
    return (
        f"<b>{escape(str(net))}</b> — {escape(str(it['name']))}\n\n"
        f"🆔 ID: {it.get('bid', '—')}\n"
        f"💰 Narx (x1000): {fmt_money(it['rate'])} so'm\n"
        f"📉 Minimal: {it['min']} ta\n"
        f"📈 Maksimal: {it['max']} ta\n"
        f"📊 Buyurtmalar: {len(orders)} ta"
    )


@dp.message(StateFilter(ServiceSearchState.waiting_for_query))
async def user_search_query(message: types.Message, state: FSMContext):
    query = (message.text or "").strip()
    cancel_kb = kb([[InlineKeyboardButton(text="❌ Bekor qilish", callback_data="u_search_cancel", **sk("danger"))]])
    if not query:
        await message.answer("❌ Bo'sh qidiruv. ID raqam yoki xizmat nomini yuboring:", reply_markup=cancel_kb)
        return
    results = find_services_by_query(query)
    if not results:
        await message.answer(
            "❌ Hech narsa topilmadi.\n\n🆔 ID raqam yoki xizmat nomini qaytadan yuboring:",
            reply_markup=cancel_kb,
        )
        return
    await state.clear()
    if len(results) == 1:
        ni, ci, si, net, it = results[0]
        rows = [
            [ibtn("buy", f"u_buy_{ni}_{ci}_{si}")],
            back_btn(f"u_cat_{ni}_{ci}"),
        ]
        await message.answer(search_result_text(net, it), reply_markup=kb(rows), parse_mode="HTML", **NO_PREVIEW)
    else:
        rows = [
            [InlineKeyboardButton(
                text=f"{net} — {it['name']} ({it.get('bid', '—')})",
                callback_data=f"u_srv_{ni}_{ci}_{si}", **sk(srv_style(it)))]
            for ni, ci, si, net, it in results[:30]
        ]
        rows.append([InlineKeyboardButton(text="🔍 Qayta qidirish", callback_data="u_search_start", **sk("primary"))])
        rows.append(back_btn("u_back_to_services"))
        await message.answer(f"🔍 Topildi: {len(results)} ta\n\nKerakli xizmatni tanlang:", reply_markup=kb(rows))


@dp.callback_query(F.data.startswith("u_net_"))
async def user_network_click(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    ni = int(call.data.split("_")[2])
    net = get_net(ni)
    if net is None:
        await call.answer("Topilmadi", show_alert=True)
        return
    cats = db_data["services"].get(net, [])
    if cats:
        rows = [[InlineKeyboardButton(text=c, callback_data=f"u_cat_{ni}_{ci}", **sk(cat_style(net, c)))] for ci, c in enumerate(cats)]
        rows.append(back_btn("u_back_to_services"))
        await safe_edit(call.message, "📁 Quyidagi Bo'limlardan birini tanlang.", kb(rows))
    else:
        await safe_edit(call.message, "⚠️ Bo'limlar mavjud emas!", kb([back_btn("u_back_to_services")]))
    await call.answer()


CAT_PAGE_SIZE = 40   # Telegram bir klaviaturada 100 tugmadan ko'pini qabul qilmaydi -> sahifalab ko'rsatamiz


@dp.callback_query(F.data.startswith("u_cat_"))
async def user_category_click(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    parts = call.data.split("_")
    ni, ci = int(parts[2]), int(parts[3])
    page = int(parts[4]) if len(parts) > 4 else 0
    net = get_net(ni)
    cat = get_cat(net, ci) if net else None
    if cat is None:
        await call.answer("Topilmadi", show_alert=True)
        return
    items = get_items(net, cat)
    if not items:
        await safe_edit(call.message, "⚠️ Xizmatlar mavjud emas!", kb([back_btn(f"u_net_{ni}")]))
    else:
        pages = (len(items) + CAT_PAGE_SIZE - 1) // CAT_PAGE_SIZE
        page = max(0, min(page, pages - 1))
        start = page * CAT_PAGE_SIZE
        rows = [
            [InlineKeyboardButton(
                text=f"{it['name']} — {fmt_money(it['rate'])} so'm",
                callback_data=f"u_srv_{ni}_{ci}_{si}", **sk(srv_style(it)))]
            for si, it in enumerate(items[start:start + CAT_PAGE_SIZE], start)
        ]
        if pages > 1:
            nav = []
            if page > 0:
                nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"u_cat_{ni}_{ci}_{page - 1}"))
            nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="noop"))
            if page < pages - 1:
                nav.append(InlineKeyboardButton(text="➡️", callback_data=f"u_cat_{ni}_{ci}_{page + 1}"))
            rows.append(nav)
        rows.append(back_btn(f"u_net_{ni}"))
        await safe_edit(call.message, f"📂 {cat}\n\nXizmatni tanlang (narx 1000 ta uchun):", kb(rows))
    await call.answer()


def service_text(it):
    return (
        f"📦 Xizmat nomi: {it['name']}\n"
        f"💰 Narx (1000 ta): {price_line(it['rate'])}\n"
        f"📉 Minimal: {it['min']} ta\n"
        f"📈 Maksimal: {it['max']} ta"
    )


def service_orders(it):
    """Shu xizmatga botdan berilgan barcha buyurtmalar."""
    res = []
    for o in db_data["orders"]:
        if o.get("api_url") != it.get("api_url"):
            continue
        if (o.get("sid") is not None and str(o.get("sid")) == str(it.get("sid"))) or o.get("service") == it.get("name"):
            res.append(o)
    return res


def fmt_duration(sec):
    sec = int(round(sec))
    h, rem = divmod(sec, 3600)
    m, sc = divmod(rem, 60)
    parts = []
    if h:
        parts.append(f"{h} soat")
    parts.append(f"{m} daqiqa")
    parts.append(f"{sc} sekund")
    return " ".join(parts)


def fmt_ago(sec):
    sec = max(int(sec), 0)
    d, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m, sc = divmod(rem, 60)
    parts = []
    if d:
        parts.append(f"{d} kun")
    parts += [f"{h} soat", f"{m} daqiqa", f"{sc} sekund"]
    return " ".join(parts) + " oldin"


def service_last_order(orders):
    """Oxirgi buyurtma matni: sana va necha vaqt oldin berilgani."""
    fmt = "%Y-%m-%d %H:%M:%S"
    last = None
    for o in orders:
        try:
            t = datetime.strptime(o["time"], fmt)
        except Exception:
            continue
        if last is None or t > last:
            last = t
    if last is None:
        return "hali buyurtma berilmagan"
    return f"{last.strftime('%d.%m.%Y %H:%M')} ({fmt_ago((datetime.now() - last).total_seconds())})"


def service_avg_time(orders):
    """Bajarilgan buyurtmalarning o'rtacha bajarilish vaqti (sekundda) yoki None."""
    fmt = "%Y-%m-%d %H:%M:%S"
    durs = []
    for o in orders:
        if str(o.get("status") or "").lower().strip() != "completed" or not o.get("done_time"):
            continue
        try:
            d = (datetime.strptime(o["done_time"], fmt) - datetime.strptime(o["time"], fmt)).total_seconds()
        except Exception:
            continue
        if d >= 0:
            durs.append(d)
    return sum(durs) / len(durs) if durs else None


# Xizmat tavsifi oxiriga avtomatik qo'shiladigan yozuv ({bot} o'rniga botingizning nomi qo'yiladi)
SERVICE_CREDIT = (
    "🌟 Ushbu xizmat {bot} botida @offline_boy_uzb tomonidan taqdim etilgan!\n"
    "👑 Loyihamiz Rahbari — @offline_boy_uzb: sifat va ishonch kafili 🔥\n"
    "💎 {bot} — eng zo'r xizmatlar faqat shu yerda!"
)
# Faqat bepul (narxi 0) xizmatlarga qo'shiladigan qator
SERVICE_CREDIT_FREE = "🎁 {bot} uchun maxsus qo'shilgan TEKIN xizmat!"


def service_credit(it, bot_name):
    lines = []
    if float(it.get("rate", 0) or 0) == 0:
        lines.append(SERVICE_CREDIT_FREE.format(bot=bot_name))
    lines.append(SERVICE_CREDIT.format(bot=bot_name))
    return "\n".join(lines)


def user_service_text(it, desc="", bot_name="Bot"):
    orders = service_orders(it)
    avg = service_avg_time(orders)
    avg_txt = fmt_duration(avg) if avg is not None else "hali ma'lumot yo'q"
    text = (
        f"<blockquote>🎯 <b><u>Xizmat nomi:</u></b> {escape(str(it['name']))}</blockquote>\n"
        f"🔑 <b>Xizmat IDsi:</b> {escape(str(it.get('bid', '—')))}\n"
        f"💵 <b><u>Narxi (1000 ta)</u></b> - {fmt_money(it['rate'])} so'm\n\n"
        f"<blockquote>🧮 Ushbu xizmat {len(orders)} marotaba buyurtma berilgan!</blockquote>\n"
        f"<blockquote>🕒 <b>Oxirgi buyurtma:</b> {service_last_order(orders)}</blockquote>\n"
        f"<blockquote>⏱ <b>O'rtacha bajarilish vaqti:</b> {avg_txt}</blockquote>\n"
    )
    body = escape(desc) if desc else "ℹ️ Xizmat haqida ma'lumot yo'q."
    body += "\n\n" + escape(service_credit(it, bot_name))
    text += f"\n<blockquote>📄 <b>Xizmat haqida ma'lumotlar</b> 👇\n{body}</blockquote>\n"
    text += (
        f"\n🔽 <b>Minimal:</b> {it['min']} ta\n"
        f"🔼 <b>Maksimal:</b> {it['max']} ta"
    )
    return text


@dp.callback_query(F.data.startswith("u_srv_"))
async def user_service_click(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    _, _, ni, ci, si = call.data.split("_")
    ni, ci, si = int(ni), int(ci), int(si)
    net = get_net(ni)
    cat = get_cat(net, ci) if net else None
    items = get_items(net, cat) if cat else []
    if si >= len(items):
        await call.answer("Xizmat topilmadi", show_alert=True)
        return
    rows = [
        [ibtn("buy", f"u_buy_{ni}_{ci}_{si}")],
        back_btn(f"u_cat_{ni}_{ci}"),
    ]
    desc = await service_description(items[si])
    try:
        bot_name = await get_bot_name()
    except Exception:
        bot_name = "Bot"
    await safe_edit(call.message, user_service_text(items[si], desc, bot_name), kb(rows), parse_mode="HTML", **NO_PREVIEW)
    await call.answer()


# ---------------------------------------------------------------- ANTI-SPAM: ARZON XIZMATGA TEZ-TEZ BUYURTMA CHEKLOVI
# Foydalanuvchi narxi antispam_price_limit() so'mdan past/teng bo'lgan xizmatdan antispam_window()
# vaqt oralig'ida antispam_count_limit() martadan ko'p buyurtma bersa — antispam_cooldown()
# davomida yangi buyurtma berolmaydi. Bloklangan vaqtda urinsa — qolgan vaqtni ko'rsatuvchi xabar
# yuboriladi va u har 3 soniyada avtomatik yangilanib turadi. Admin panel → 🛡 Anti-spam orqali sozlanadi.
ORDER_BLOCK_REFRESH = 3                         # sekund — bloklash xabari har necha soniyada yangilanadi

_cheap_order_log = {}     # uid -> [datetime, ...] — so'nggi arzon buyurtmalar vaqti
_order_block_until = {}   # uid -> datetime — shu vaqtgacha buyurtma berolmaydi
_order_block_live = {}    # uid -> {"message_id", "task"} — hozir jonli (avtomatik yangilanib turgan) xabar


def antispam_enabled():
    return bool(db_data["settings"].get("antispam_enabled", True))


def antispam_price_limit():
    return db_data["settings"].get("antispam_price_limit", 1000)


def antispam_count_limit():
    return db_data["settings"].get("antispam_count_limit", 10)


def antispam_window():
    return timedelta(minutes=db_data["settings"].get("antispam_window_min", 5))


def antispam_cooldown():
    return timedelta(minutes=db_data["settings"].get("antispam_cooldown_min", 10))


def register_cheap_order(uid, price):
    """Muvaffaqiyatli joylashtirilgan har bir buyurtmadan keyin chaqiriladi. Anti-spam o'chirilgan bo'lsa
    hech narsa qilmaydi. Narx arzon chegaradan past/teng bo'lsa hisoblaydi; oxirgi antispam_window()
    ichida limitdan oshsa — bloklaydi."""
    if not antispam_enabled():
        return
    try:
        price = float(price or 0)
    except (TypeError, ValueError):
        return
    if price > antispam_price_limit():
        return
    now = datetime.now()
    log = _cheap_order_log.setdefault(uid, [])
    log.append(now)
    cutoff = now - antispam_window()
    log[:] = [t for t in log if t >= cutoff]
    if len(log) >= antispam_count_limit():
        _order_block_until[uid] = now + antispam_cooldown()
        log.clear()


def order_block_remaining(uid):
    """Foydalanuvchi hali bloklangan bo'lsa — qolgan soniyalarni, aks holda None qaytaradi."""
    until = _order_block_until.get(uid)
    if not until:
        return None
    left = (until - datetime.now()).total_seconds()
    if left <= 0:
        _order_block_until.pop(uid, None)
        return None
    return left


def fmt_countdown(seconds):
    seconds = max(0, int(round(seconds)))
    m, s = divmod(seconds, 60)
    return f"{m} daqiqa {s} soniya"


def order_block_text(remaining):
    return (
        "🚫 <b>Juda ko'p va tez-tez buyurtma berdingiz!</b>\n\n"
        f"⏳ Iltimos, <b>{fmt_countdown(remaining)}</b> dan keyin qaytadan urinib ko'ring."
    )


async def send_order_block_message(uid, chat_id):
    """Bloklangan foydalanuvchi qayta buyurtma berishga urinsa chaqiriladi. Agar shu foydalanuvchi
    uchun allaqachon jonli (avtomatik yangilanib turgan) xabar bo'lsa — o'sha eski xabar endi
    tahrirlanmaydi (shunday qolib ketadi), yangi xabar yuboriladi va aynan shu yangisi vaqt
    tugaguncha har ORDER_BLOCK_REFRESH soniyada yangilanib turadi."""
    remaining = order_block_remaining(uid)
    if remaining is None:
        return False
    old = _order_block_live.pop(uid, None)
    if old and old.get("task"):
        old["task"].cancel()
    try:
        msg = await bot.send_message(chat_id, order_block_text(remaining), parse_mode="HTML")
    except Exception as e:
        print("Bloklash xabarini yuborishda xato:", e)
        return True
    task = asyncio.create_task(_order_block_countdown_loop(uid, chat_id, msg.message_id))
    _order_block_live[uid] = {"message_id": msg.message_id, "task": task}
    return True


async def _order_block_countdown_loop(uid, chat_id, message_id):
    """Berilgan xabarni bloklash vaqti tugaguncha har ORDER_BLOCK_REFRESH soniyada yangilab turadi.
    Foydalanuvchi qayta urinib, yangi xabar yuborilgan bo'lsa (message_id almashgan bo'lsa) — to'xtaydi."""
    try:
        while True:
            await asyncio.sleep(ORDER_BLOCK_REFRESH)
            live = _order_block_live.get(uid)
            if not live or live.get("message_id") != message_id:
                return   # bu xabar endi "jonli" emas — yangi xabar uni almashtirgan
            remaining = order_block_remaining(uid)
            if remaining is None:
                try:
                    await bot.edit_message_text(
                        "✅ Vaqt tugadi — endi qaytadan buyurtma berishingiz mumkin!",
                        chat_id=chat_id, message_id=message_id,
                    )
                except Exception:
                    pass
                _order_block_live.pop(uid, None)
                return
            try:
                await bot.edit_message_text(
                    order_block_text(remaining), chat_id=chat_id, message_id=message_id, parse_mode="HTML",
                )
            except Exception:
                pass
    except asyncio.CancelledError:
        return


# ---------------------------------------------------------------- USER: BUYURTMA
@dp.callback_query(F.data.startswith("u_buy_"))
async def order_start(call: types.CallbackQuery, state: FSMContext):
    if order_block_remaining(call.from_user.id) is not None:
        await call.answer()
        await send_order_block_message(call.from_user.id, call.message.chat.id)
        return
    _, _, ni, ci, si = call.data.split("_")
    ni, ci, si = int(ni), int(ci), int(si)
    net = get_net(ni)
    cat = get_cat(net, ci) if net else None
    items = get_items(net, cat) if cat else []
    if si >= len(items):
        await call.answer("Xizmat topilmadi", show_alert=True)
        return
    await state.set_state(OrderState.waiting_for_link)
    await state.update_data(net=net, cat=cat, si=si, ni=ni, ci=ci)
    await safe_edit(
        call.message,
        "🔗 Havolani (link) yuboring:\n\n📝 Namuna:\nhttps://t.me/kanal_nomi/123",
        kb([back_btn(f"u_srv_{ni}_{ci}_{si}")]),
    )
    await call.answer()


@dp.callback_query(F.data.startswith("u_again_"))
async def order_again(call: types.CallbackQuery, state: FSMContext):
    """«➕ Yana Buyurtma»: shu xizmatga darhol yangi buyurtma boshlaydi (qabul xabari joyida qoladi)."""
    if order_block_remaining(call.from_user.id) is not None:
        await call.answer()
        await send_order_block_message(call.from_user.id, call.message.chat.id)
        return
    _, _, ni, ci, si = call.data.split("_")
    ni, ci, si = int(ni), int(ci), int(si)
    net = get_net(ni)
    cat = get_cat(net, ci) if net else None
    items = get_items(net, cat) if cat else []
    if si >= len(items):
        await call.answer("Xizmat topilmadi", show_alert=True)
        return
    await state.clear()
    await state.set_state(OrderState.waiting_for_link)
    await state.update_data(net=net, cat=cat, si=si, ni=ni, ci=ci)
    await call.message.answer(
        f"📦 Xizmat: {items[si]['name']}\n\n"
        "🔗 Havolani (link) yuboring:\n\n📝 Namuna:\nhttps://t.me/kanal_nomi/123",
        reply_markup=kb([back_btn(f"u_srv_{ni}_{ci}_{si}")]),
    )
    await call.answer()


@dp.message(StateFilter(OrderState.waiting_for_link))
async def order_link(message: types.Message, state: FSMContext):
    link = (message.text or "").strip()
    data = await state.get_data()
    back = kb([back_btn(f"u_srv_{data['ni']}_{data['ci']}_{data['si']}")])
    if not (link.startswith("http://") or link.startswith("https://") or link.startswith("@")):
        await message.answer("❌ Havola noto'g'ri. Qaytadan yuboring:", reply_markup=back)
        return
    it = get_items(data["net"], data["cat"])[data["si"]]
    await state.update_data(link=link)
    await state.set_state(OrderState.waiting_for_quantity)
    await message.answer(
        f"🔢 Miqdorni kiriting:\n\n📉 Minimal: {it['min']} ta\n📈 Maksimal: {it['max']} ta",
        reply_markup=back,
    )


@dp.message(StateFilter(OrderState.waiting_for_quantity))
async def order_quantity(message: types.Message, state: FSMContext):
    data = await state.get_data()
    items = get_items(data["net"], data["cat"])
    back = kb([back_btn(f"u_srv_{data['ni']}_{data['ci']}_{data['si']}")])
    if data["si"] >= len(items):
        await state.clear()
        await message.answer("⚠️ Xizmat topilmadi.")
        return
    it = items[data["si"]]
    try:
        qty = int((message.text or "").strip())
    except ValueError:
        await message.answer("❌ Faqat son kiriting:", reply_markup=back)
        return
    if qty < it["min"] or qty > it["max"]:
        await message.answer(f"❌ Miqdor {it['min']} dan {it['max']} gacha bo'lishi kerak:", reply_markup=back)
        return

    price = round(it["rate"] / 1000 * qty, 2)
    await state.update_data(qty=qty, price=price)
    u = get_user(message.from_user.id)
    text = (
        f"🧾 Buyurtma ma'lumotlari\n\n"
        f"📦 Xizmat: {it['name']}\n"
        f"🔗 Havola: {data['link']}\n"
        f"🔢 Miqdor: {qty} ta\n"
        f"💰 Narx: {fmt_money(price)} so'm\n"
        f"👛 Balansingiz: {fmt_money(u['balance'])} so'm"
    )
    rows = [[
        ibtn("confirm", "confirm_order"),
        ibtn("cancel", "cancel_order"),
    ]]
    await message.answer(text, reply_markup=kb(rows))


@dp.callback_query(F.data == "cancel_order")
async def cancel_order(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit(call.message, "❌ Buyurtma bekor qilindi.")
    await call.answer()


@dp.callback_query(F.data == "confirm_order")
async def confirm_order(call: types.CallbackQuery, state: FSMContext):
    if order_block_remaining(call.from_user.id) is not None:
        await state.clear()
        await call.answer()
        await send_order_block_message(call.from_user.id, call.message.chat.id)
        return
    data = await state.get_data()
    if not data or "qty" not in data:
        await call.answer("Buyurtma topilmadi, qaytadan boshlang", show_alert=True)
        return
    await state.clear()

    items = get_items(data["net"], data["cat"])
    if data["si"] >= len(items):
        await safe_edit(call.message, "⚠️ Xizmat topilmadi.")
        await call.answer()
        return
    it = items[data["si"]]
    price = data["price"]
    u = get_user(call.from_user.id)

    if u["balance"] < price:
        await safe_edit(
            call.message,
            f"❌ Balansingiz yetarli emas!\n\n💰 Kerak: {fmt_money(price)} so'm\n👛 Sizda: {fmt_money(u['balance'])} so'm\n\nBalansni to'ldirish uchun 💰 Pul kiritish bo'limiga kiring.",
        )
        await call.answer()
        return

    api = find_api_by_url(it["api_url"])
    if not api:
        await safe_edit(call.message, "⚠️ Bu xizmatning provayderi topilmadi. Admin bilan bog'laning.")
        await call.answer()
        return

    await safe_edit(call.message, "🔄 Buyurtma yuborilmoqda...")
    submit_link = dedup_submit_link(data["link"])
    try:
        ok, resp = await api_post(api["url"], {
            "key": api["key"],
            "action": "add",
            "service": it["sid"],
            "link": submit_link,
            "quantity": data["qty"],
        })
    except Exception as e:
        ok, resp = False, str(e)

    if ok and isinstance(resp, dict) and "order" in resp:
        u["balance"] -= price
        order_id = next_order_id()
        db_data["orders"].append({
            "id": order_id,
            "user_id": call.from_user.id,
            "provider_order_id": resp["order"],
            "sid": it.get("sid"),
            "service": it["name"],
            "link": data["link"],
            "quantity": data["qty"],
            "price": price,
            "api_url": it["api_url"],
            "status": "Pending",
            "final": False,
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        })
        register_cheap_order(call.from_user.id, price)
        save_data(db_data)
        await svc_track(it["api_url"], it.get("sid"), call.from_user.id, "ok")
        await send_order_channel_post(order_id, it, data["qty"], price, call.from_user, data["link"])
        await safe_edit(
            call.message,
            order_accepted_text(order_id, it["name"], data["qty"], price, u["balance"]),
            kb([[InlineKeyboardButton(
                text="➕ Yana Buyurtma",
                callback_data=f"u_again_{data['ni']}_{data['ci']}_{data['si']}",
                **sk("success"),
            )]]),
        )
    else:
        err = resp.get("error") if isinstance(resp, dict) else resp
        await svc_track(it["api_url"], it.get("sid"), call.from_user.id, "fail", str(err))
        await safe_edit(call.message, f"❌ Buyurtma berilmadi!\nXato: {err}\n\nPul yechilmadi.")
    await call.answer()


# ---------------------------------------------------------------- ADMIN: TEZKOR XIZMAT ULASH
# Bu bo'lim faqat botga hali birorta ham xizmat ulanmagan bo'lsa admin panelida ko'rinadi.
# Vazifasi: ulangan API provayderlar ro'yxatini ko'rsatish -> admin bir nechta saytni
# belgilab tanlaydi -> "Ulash" bosilganda BARCHA tanlangan saytlar tahlil qilinib,
# ijtimoiy tarmoqlar va xizmatlar avtomatik aniqlanib botga ulanadi.
def qs_home_view(selected=None):
    selected = selected or set()
    apis = db_data.get("apis", [])
    if not apis:
        text = (
            "🚀 Xizmat ulash\n\n"
            "Boshlash uchun avval kamida bitta API provayder qo'shishingiz kerak.\n"
            "Pastdagi tugma orqali qo'shing 👇"
        )
        return text, kb([
            [InlineKeyboardButton(text="➕ Api qo'shish", callback_data="add_api", style="success")],
            [InlineKeyboardButton(text=f"💰 Arzon narx chegarasi: {fmt_money(cheap_max_rate())} so'm", callback_data="qs_cheap_rate", style="primary")],
        ])

    text = (
        "🚀 Xizmat ulash\n\n"
        f"🔑 Ulangan API provayderlar ro'yhati: {len(apis)} ta\n\n"
        "👇 Bir yoki bir nechta saytni belgilang (bosib tanlang), so'ng \"🚀 Ulash\" tugmasini bosing.\n"
        "Har bir sayt tahlil qilinib, tarmoq va bo'limlar avtomatik aniqlanadi. Yangi xizmatlar qo'shiladi, borlari qayta qo'shilmaydi:"
    )
    rows = []
    for idx, api in enumerate(apis):
        mark = "✅" if idx in selected else "▫️"
        rows.append([InlineKeyboardButton(
            text=f"{mark} {idx + 1}. {api_title(api)}",
            callback_data=f"qs_toggle_{idx}",
            style="success" if idx in selected else "primary",
        )])
    rows.append([
        InlineKeyboardButton(text="🌐 Barchasini belgilash", callback_data="qs_select_all"),
        InlineKeyboardButton(text="♻️ Belgilarni tozalash", callback_data="qs_select_none"),
    ])
    if selected:
        rows.append([InlineKeyboardButton(text=f"🚀 Ulash ({len(selected)} ta tanlandi)", callback_data="qs_go", style="success")])
    rows.append([InlineKeyboardButton(text="➕ Api qo'shish", callback_data="add_api")])
    rows.append([InlineKeyboardButton(text=f"💰 Arzon narx chegarasi: {fmt_money(cheap_max_rate())} so'm", callback_data="qs_cheap_rate", style="primary")])
    rows.append([InlineKeyboardButton(text="🔄 Arzon xizmatlarni yangilash", callback_data="qs_cheap_refresh", style="primary")])
    return text, kb(rows)


async def qs_render(target, state: FSMContext, edit=True):
    data = await state.get_data()
    selected = set(data.get("qs_selected") or [])
    text, markup = qs_home_view(selected)
    if edit:
        await safe_edit(target, text, markup)
    else:
        await target.answer(text, reply_markup=markup)


@dp.message(lambda m: bool(m.text) and is_admin_btn(m.text, "adm_quick_setup"))
async def qs_entry_handler(message: types.Message, state: FSMContext):
    await state.clear()
    if not has_perm(message.from_user.id, "adm_quick_setup"):
        return
    await qs_render(message, state, edit=False)


@dp.callback_query(F.data == "qs_home")
async def qs_home_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.set_state(None)
    await state.update_data(qs_selected=[])
    await qs_render(call.message, state)
    await call.answer()


@dp.callback_query(F.data.startswith("qs_toggle_"))
async def qs_toggle_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    idx = int(call.data.replace("qs_toggle_", ""))
    data = await state.get_data()
    selected = set(data.get("qs_selected") or [])
    if idx in selected:
        selected.discard(idx)
    else:
        selected.add(idx)
    await state.update_data(qs_selected=list(selected))
    await qs_render(call.message, state)
    await call.answer()


@dp.callback_query(F.data == "qs_select_all")
async def qs_select_all_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    apis = db_data.get("apis", [])
    await state.update_data(qs_selected=list(range(len(apis))))
    await qs_render(call.message, state)
    await call.answer()


@dp.callback_query(F.data == "qs_select_none")
async def qs_select_none_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.update_data(qs_selected=[])
    await qs_render(call.message, state)
    await call.answer()


# ================================================================ TARMOQLAR (AVTO ULASH)
# Tarmoq nomlari va TARTIBI botdagi 1-rasmdagidek:
#   💗 INSTAGRAM 💗 | 💙 TELEGRAM 💙 | 💚 Tik TOK 💚 | 💛 YOU TUBE 💛 | 🎁 ARZON XIZMATLAR 🎁 | 🔍 Qidiruv
QS_MAIN_NETWORKS = [
    ("instagram", "💗 INSTAGRAM 💗"),
    ("telegram", "💙 TELEGRAM 💙"),
    ("tiktok", "💚 Tik TOK 💚"),
    ("youtube", "💛 YOU TUBE 💛"),
]
QS_MAIN_KEYS = [k for k, _ in QS_MAIN_NETWORKS]
QS_CHEAP_NET = "🎁 " + bold_sans("ARZON XIZMATLAR") + " 🎁"  # qalin (𝗕𝗢𝗟𝗗) uslubda
QS_FALLBACK_NETWORK = "🗂 Boshqa xizmatlar"

# (kalit, [yopishtirilgan kalit so'zlar], [alohida so'z-qisqartmalar], qo'shimcha tarmoq nomi)
# Matn avval bo'sh joy/belgilardan tozalanadi, shuning uchun "YOU TUBE", "Tik-Tok", "TIK TOK" ham taniladi.
QS_PLATFORMS = [
    ("instagram", ["instagram", "инстаграм"], ["ig", "insta"], None),
    ("telegram", ["telegram", "telegra", "телеграм"], ["tg"], None),
    ("tiktok", ["tiktok", "тикток"], ["tt"], None),
    ("youtube", ["youtube", "ютуб", "ютьюб"], ["yt"], None),
    ("facebook", ["facebook", "фейсбук"], ["fb"], "📘 Facebook"),
    ("vkontakte", ["vkontakte", "вконтакте"], ["vk"], "🅱️ VKontakte"),
    ("twitter", ["twitter", "твиттер"], [], "🐦 Twitter (X)"),
    ("threads", ["threads"], [], "🧵 Threads"),
    ("spotify", ["spotify"], [], "🎧 Spotify"),
    ("soundcloud", ["soundcloud"], [], "☁️ SoundCloud"),
    ("twitch", ["twitch"], [], "🎮 Twitch"),
    ("discord", ["discord"], [], "🎙 Discord"),
    ("pinterest", ["pinterest"], [], "📌 Pinterest"),
    ("linkedin", ["linkedin"], [], "💼 LinkedIn"),
    ("likee", ["likee"], [], "💗 Likee"),
    ("snapchat", ["snapchat"], [], "👻 Snapchat"),
    ("whatsapp", ["whatsapp"], [], "💬 WhatsApp"),
    ("viber", ["viber"], [], "💬 Viber"),
    ("kwai", ["kwai"], [], "🎬 Kwai"),
    ("rumble", ["rumble"], [], "🎬 Rumble"),
]
# Eski versiyada avtomatik yaratilgan tarmoq nomlari (ularni yangi nomga birlashtiramiz)
QS_OLD_AUTO_NETS = {
    "📸 Instagram": "instagram", "🎵 TikTok": "tiktok", "▶️ YouTube": "youtube", "✈️ Telegram": "telegram",
}


def qs_net_display(platform):
    for k, name in QS_MAIN_NETWORKS:
        if k == platform:
            return name
    for k, _, _, name in QS_PLATFORMS:
        if k == platform and name:
            return name
    return QS_FALLBACK_NETWORK


def qs_platform(text):
    """Matndagi ijtimoiy tarmoqni aniqlaydi (eng oldin uchragani). Topilmasa None."""
    low = str(text or "").lower()
    compact = re.sub(r"[\W_]+", "", low)          # "YOU TUBE" -> "youtube", "Tik-Tok" -> "tiktok"
    tokens = set(re.findall(r"[^\W_]+", low))
    best = None
    for key, kws, toks, _ in QS_PLATFORMS:
        for kw in kws:
            i = compact.find(kw)
            if i >= 0 and (best is None or i < best[0]):
                best = (i, key)
        for t in toks:
            if t in tokens:
                i = compact.find(t)
                i = i if i >= 0 else 10 ** 6
                if best is None or i < best[0]:
                    best = (i, key)
    return best[1] if best else None


def qs_detect_platform(cat_text, names=()):
    """Bo'lim nomidan, bo'lmasa ichidagi xizmat nomlariga qarab (ko'pchilik ovozi) aniqlaydi."""
    p = qs_platform(cat_text)
    if p:
        return p
    votes = {}
    for n in names:
        q = qs_platform(n)
        if q:
            votes[q] = votes.get(q, 0) + 1
    return max(votes, key=votes.get) if votes else None


def qs_detect_network(category_text, names=()):
    return qs_net_display(qs_detect_platform(category_text, names))


def qs_clean_label(cat_text):
    """Bo'lim nomidan tarmoq nomi va ortiqcha belgilarni tozalab, umumiy nom hosil qiladi."""
    t = str(cat_text)
    for _, kws, _, _ in QS_PLATFORMS:
        for kw in kws:
            pat = r"[\W_]*".join(re.escape(ch) for ch in kw)   # "you tube", "tik-tok" ham o'chadi
            t = re.sub(pat, " ", t, flags=re.IGNORECASE)
    t = re.sub(r"[\[\]\(\)|_]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"^[^\w]+|[^\w]+$", "", t)
    return t or "Xizmat"


def qs_apply_labels(net_name, cat_name):
    """Bitta bo'lim ichida bir xil turdagi (2 va undan ko'p) xizmatlar bo'lsa,
    ularni V1, V2, V3... deb raqamlab, narxiga qarab TEKIN / ARZON / SIFATLI
    (yoki o'rtachasi uchun STANDART) tegini nomiga qo'shadi."""
    lst = get_items(net_name, cat_name)
    if len(lst) < 2:
        return
    base = qs_clean_label(cat_name)
    cost = lambda it: it.get("base_rate", it.get("rate", 0))   # ustamasiz (asl) narx bo'yicha solishtiramiz
    nonzero = sorted({cost(it) for it in lst if it.get("rate", 0) > 0})
    if not nonzero:
        min_rate = max_rate = None
    elif len(nonzero) == 1:
        min_rate = max_rate = nonzero[0]
    else:
        min_rate, max_rate = nonzero[0], nonzero[-1]

    for idx, it in enumerate(lst, 1):
        r = cost(it) if it.get("rate", 0) > 0 else 0
        if r <= 0:
            tag = "TEKIN"
        elif min_rate is not None and min_rate == max_rate:
            tag = "ARZON"
        elif r == min_rate:
            tag = "ARZON"
        elif r == max_rate:
            tag = "SIFATLI"
        else:
            tag = "STANDART"
        it["name"] = f"{base} V{idx} ( {tag} )"


# ---------------------------------------------------------------- ARZON XIZMATLAR (eng arzon xizmatlar)
QS_CHEAP_PER_TYPE = 3   # har bir bo'limda nechta eng arzon xizmat ko'rsatiladi
# Bo'lim nomlari 2-rasmdagidek: "💗 YOU TUBE 💗 📹 Video prasmotr", "🖤 TIK TOK 🖤 👤 Obunachi" ...
QS_CHEAP_PLATFORM_LABEL = {
    "instagram": "💗 INSTAGRAM 💗",
    "telegram": "💙 TELEGRAM 💙",
    "tiktok": "🖤 TIK TOK 🖤",
    "youtube": "💗 YOU TUBE 💗",
}
# (tur kaliti, emoji, nomi)
QS_CHEAP_TYPES = [
    ("follow", "👤", "Obunachi"),
    ("like", "❤️", "Like"),
    ("view", "📹", "Video prasmotr"),
    ("comment", "💬", "Coment"),
    ("share", "🔄", "Share | Ulashish va Saqlash"),
    ("reaction", "😃", "Reaksiya"),
    ("live_view", "🎥", "Jonli efir uchun tomoshabinlar"),
    ("live_like", "🎥", "Jonli efir uchun like"),
    ("live_comment", "💣", "Jonli efir coment | Reaksiya"),
]
QS_CHEAP_TYPE_MAP = {k: (e, n) for k, e, n in QS_CHEAP_TYPES}


def qs_service_type(text):
    """Xizmat turini (obunachi/like/ko'rish/...) matndan aniqlaydi. Aniqlanmasa None."""
    low = str(text or "").lower()

    def has(*ws):
        # so'z boshidan moslash: "review" ichidagi "view" yoki "deliver" ichidagi "live" tutilmasin
        return any(re.search(r"(?<![^\W\d_])" + re.escape(w), low) for w in ws)

    if has("dislike", "дизлайк", "unlike", "report", "refund"):
        return None
    if has("live", "jonli", "efir", "стрим", "эфир", "прямой"):
        if has("like", "лайк"):
            return "live_like"
        if has("comment", "коммент"):
            return "live_comment"
        if has("view", "watch", "viewer", "просмотр", "зрител", "tomosha"):
            return "live_view"
        return None
    if has("comment", "коммент"):
        return "comment"
    if has("share", "repost", "save", "репост", "сохран"):
        return "share"
    if has("reaction", "реакц"):
        return "reaction"
    if has("like", "лайк"):
        return "like"
    if has("follow", "subscrib", "member", "подписчик", "obuna"):
        return "follow"
    if has("view", "watch", "просмотр", "prasmotr", "ko'rish"):
        return "view"
    return None


def qs_cheap_cat_name(platform, type_key):
    e, n = QS_CHEAP_TYPE_MAP[type_key]
    return f"{QS_CHEAP_PLATFORM_LABEL[platform]} {e} {n}"


QS_CHEAP_MAX_RATE = 5000   # 1000 ta uchun shu narxdan (so'm) arzon/teng barcha xizmatlar ARZON XIZMATLAR ga qo'shiladi


def cheap_max_rate():
    """Admin paneldan o'zgartiriladigan ARZON XIZMATLAR narx chegarasi (so'm, 1000 ta uchun)."""
    try:
        v = float(db_data["settings"].get("cheap_max_rate", QS_CHEAP_MAX_RATE))
        return v if v > 0 else QS_CHEAP_MAX_RATE
    except Exception:
        return QS_CHEAP_MAX_RATE


def qs_cheap_platform_label(p):
    if p in QS_CHEAP_PLATFORM_LABEL:
        return QS_CHEAP_PLATFORM_LABEL[p]
    if p:
        return qs_net_display(p)
    return "🗂 BOSHQA"


def qs_collect_cheap(sources):
    """sources: [(api, services, currency), ...] (BARCHA ulangan saytlar).
    Narxi cheap_max_rate() so'mdan oshmaydigan (va 0 dan katta) BARCHA xizmatlarni
    (tarmoq, tur) bo'yicha guruhlaydi. Qaytaradi: {(platform, type): [item, ...]} arzonidan qimmatiga."""
    groups = {}
    limit = cheap_max_rate()
    for api, services, currency in sources:
        for s in services:
            if not isinstance(s, dict):
                continue
            cat = str(s.get("category") or "")
            name = str(s.get("name") or "")
            p = qs_platform(cat) or qs_platform(name)
            t = qs_service_type(f"{name} {cat}")
            try:
                item = import_build_item(s, api["url"], currency)
            except Exception:
                continue
            if not (0 < item["rate"] <= limit) or item["max"] < item["min"]:
                continue
            if svc_key(item["api_url"], item["sid"]) in svc_blocked():
                continue
            item["_orig_name"] = item["name"]
            groups.setdefault((p, t), []).append(item)
    result = {}
    for key, lst in groups.items():
        lst.sort(key=lambda it: (it["rate"], it["min"]))
        picked, seen = [], set()
        for it in lst:
            k = (it["sid"], it["api_url"])
            if k in seen:
                continue
            seen.add(k)
            picked.append(it)
        result[key] = picked
    return result


def qs_cheap_cat_for(p, t):
    if t in QS_CHEAP_TYPE_MAP:
        e, n = QS_CHEAP_TYPE_MAP[t]
    else:
        e, n = "📦", "Boshqa xizmatlar"
    return f"{qs_cheap_platform_label(p)} {e} {n}"


def qs_build_cheap_net(sources):
    """🎁 ARZON XIZMATLAR 🎁 tarmog'ini narxi 5000 so'mgacha bo'lgan BARCHA xizmatlar bilan to'ldiradi
    (avval avtomatik qo'shilganlari yangilanadi, qo'lda qo'shilganlarga tegilmaydi; ID lar saqlanadi).
    Qaytaradi: qo'shilgan xizmatlar soni."""
    groups = qs_collect_cheap(sources)
    net = QS_CHEAP_NET
    cats = db_data["services"].setdefault(net, [])

    # eski avto-xizmatlarni tozalash (ularning ID sini eslab qolamiz)
    old_bids = {}
    for c in list(cats):
        k = item_key(net, c)
        lst = db_data["items"].get(k, [])
        had_auto = any(it.get("auto_cheap") for it in lst)
        for it in lst:
            if it.get("auto_cheap") and it.get("bid"):
                old_bids[(str(it.get("sid")), it.get("api_url"))] = it["bid"]
        lst[:] = [it for it in lst if not it.get("auto_cheap")]
        if had_auto and not lst:
            cats.remove(c)
            db_data["items"].pop(k, None)

    plat_order = {p: i for i, p in enumerate(QS_MAIN_KEYS)}
    type_order = {t: i for i, (t, _, _) in enumerate(QS_CHEAP_TYPES)}
    keys = sorted(groups, key=lambda pt: (plat_order.get(pt[0], 50 if pt[0] else 99),
                                          pt[0] or "", type_order.get(pt[1], 99)))
    total = 0
    for p, t in keys:
        picks = groups[(p, t)]
        cname = qs_cheap_cat_for(p, t)
        if cname not in cats:
            cats.append(cname)
        lst = db_data["items"].setdefault(item_key(net, cname), [])
        label = QS_CHEAP_TYPE_MAP[t][1] if t in QS_CHEAP_TYPE_MAP else None
        for i, it in enumerate(picks, 1):
            orig = it.pop("_orig_name", it["name"])
            it["name"] = f"{label} V{i} ( ARZON )" if label else orig
            it["auto_cheap"] = True
            bid = old_bids.get((str(it["sid"]), it["api_url"]))
            if bid:
                it["bid"] = bid
            lst.append(it)
            total += 1
    db_data["ui"]["net_styles"][net] = "primary"   # 1-rasmdagidek ko'k
    return total


# ---------------------------------------------------------------- TARTIB / TUZATISH
def qs_compact(text):
    return re.sub(r"[\W_]+", "", str(text or "").lower())


def qs_merge_network(old, new):
    """old tarmoqni new ga qo'shadi (new bo'lmasa — oddiy qayta nomlaydi)."""
    if old == new or old not in db_data["services"]:
        return
    if new not in db_data["services"]:
        rename_network(old, new)
        return
    for c in list(db_data["services"][old]):
        qs_move_category(old, c, new)
    db_data["services"].pop(old, None)
    ns = db_data["ui"]["net_styles"]
    ns.pop(old, None)


def qs_move_category(src_net, cat, dst_net):
    cats = db_data["services"].get(src_net, [])
    if cat not in cats or src_net == dst_net:
        return
    src_key = item_key(src_net, cat)
    moved = db_data["items"].pop(src_key, [])
    cats.remove(cat)
    dst_cats = db_data["services"].setdefault(dst_net, [])
    if cat not in dst_cats:
        dst_cats.append(cat)
    dst_key = item_key(dst_net, cat)
    lst = db_data["items"].setdefault(dst_key, [])
    have = {(it.get("sid"), it.get("api_url")) for it in lst}
    for it in moved:
        if (it.get("sid"), it.get("api_url")) not in have:
            lst.append(it)
    cs = db_data["ui"]["cat_styles"]
    if src_key in cs:
        style = cs.pop(src_key)
        cs.setdefault(dst_key, style)


QS_FREE_WORDS = ("tekin", "bepul", "free")   # nomida shu so'z bo'lgan tarmoq eng pastga tushadi


def qs_is_free_net(name):
    """Nomida TEKIN / BEPUL (katta-kichik harf, 𝗤𝗔𝗟𝗜𝗡 shrift ham) bo'lsa True."""
    import unicodedata
    t = unicodedata.normalize("NFKC", str(name or "")).lower()
    return any(w in t for w in QS_FREE_WORDS)


def qs_sort_networks():
    """Tarmoqlarni tartibga keltiradi: Instagram, Telegram, TikTok, YouTube,
    boshqa tarmoqlar, 'Boshqa xizmatlar', 'ARZON XIZMATLAR' va ENG PASTDA
    nomida TEKIN / BEPUL bo'lgan tarmoqlar."""
    def rank(name):
        if name == QS_CHEAP_NET:
            return 1000   # ARZON XIZMATLAR pastda
        if name == QS_FALLBACK_NETWORK:
            return 99
        if qs_is_free_net(name):
            return 2000   # tekin / bepul tarmoqlar — eng pastda
        p = qs_platform(name)
        if p in QS_MAIN_KEYS:
            return QS_MAIN_KEYS.index(p)
        return len(QS_MAIN_KEYS) + 1
    names = sorted(db_data["services"].keys(), key=rank)   # sorted barqaror: qolgan tartib saqlanadi
    db_data["services"] = {n: db_data["services"][n] for n in names}


def qs_set_default_net_styles():
    ns = db_data["ui"]["net_styles"]
    for _, name in QS_MAIN_NETWORKS:
        if name in db_data["services"]:
            ns.setdefault(name, "success")     # yashil
    if QS_CHEAP_NET in db_data["services"]:
        ns[QS_CHEAP_NET] = "primary"           # ko'k


def qs_repair_networks():
    """Bot ishga tushganda (va /arzon da) ishlaydi, internet kerak emas:
    1) oddiy yozilgan "ARZON XIZMATLAR" -> 🎁 𝗔𝗥𝗭𝗢𝗡 𝗫𝗜𝗭𝗠𝗔𝗧𝗟𝗔𝗥 🎁  (TEKIN tarmoqlarga tegilmaydi)
    2) eski avto-nomlar (📸 Instagram ...) -> yangi nomlar
    3) noto'g'ri tarmoqqa tushib qolgan bo'limlarni (masalan YOU TUBE / TIK TOK) o'z tarmog'iga ko'chiradi
    4) tarmoqlarni 1-rasmdagi tartibga soladi.  Qaytaradi: o'zgarish bo'ldimi."""
    def snap():
        return json.dumps([db_data["services"], db_data["items"], db_data["ui"]], ensure_ascii=False)
    before = snap()

    # 1) faqat ARZON XIZMATLAR nomining boshqa yozilishi birlashtiriladi (TEKIN tarmoqlar alohida qoladi)
    for n in list(db_data["services"].keys()):
        if n != QS_CHEAP_NET and qs_compact(n) == "arzonxizmatlar":
            qs_merge_network(n, QS_CHEAP_NET)

    # 2) eski avtomatik nomlar
    for old, p in QS_OLD_AUTO_NETS.items():
        if old in db_data["services"]:
            qs_merge_network(old, qs_net_display(p))

    # 3) noto'g'ri joylashgan bo'limlar (ARZON XIZMATLAR ga tegilmaydi — u aralash bo'lishi mumkin)
    for net in list(db_data["services"].keys()):
        if net == QS_CHEAP_NET:
            continue
        net_p = qs_platform(net)
        for cat in list(db_data["services"].get(net, [])):
            if net != QS_FALLBACK_NETWORK and net_p is None:
                continue   # admin o'zi yaratgan maxsus tarmoq — tegmaymiz
            names = [it.get("name") for it in get_items(net, cat)]
            cat_p = qs_detect_platform(cat, names)
            if cat_p and cat_p != net_p:
                qs_move_category(net, cat, qs_net_display(cat_p))
        if net == QS_FALLBACK_NETWORK and not db_data["services"].get(net):
            db_data["services"].pop(net, None)

    qs_sort_networks()
    qs_set_default_net_styles()
    changed = snap() != before
    if changed:
        save_data(db_data)
    return changed


# ---------------------------------------------------------------- PROVAYDERDAN AVTO IMPORT
async def qs_import_from_api(ai):
    """Bitta APIdagi barcha xizmatlarni tahlil qilib, mos ijtimoiy tarmoqlarga avtomatik ulaydi.
    Qaytaradi: (ok, xato_yoki_None, {tarmoq_nomi: qoshilgan_soni}, jami_qoshildi, jami_otkazib_yuborildi, (api, services, currency))"""
    apis = db_data.get("apis", [])
    if ai >= len(apis):
        return False, "API topilmadi", {}, 0, 0, None
    api = apis[ai]
    ok, services = await fetch_api_services(api["url"], api["key"])
    if not ok:
        return False, str(services), {}, 0, 0, None
    if not services:
        return False, "Bu provayderda xizmatlar topilmadi", {}, 0, 0, None

    _, _, currency = await fetch_api_balance(api["url"], api["key"])
    currency = currency or "USD"

    # bo'lim -> uning xizmatlari; tarmoq bo'lim nomidan, bo'lmasa xizmat nomlaridan aniqlanadi
    by_cat = {}
    for s in services:
        if isinstance(s, dict):
            by_cat.setdefault(str(s.get("category") or "Boshqa").strip(), []).append(s)
    net_cats = {}  # tarmoq_nomi -> [bo'lim_matni, ...]
    for cat_text, lst in by_cat.items():
        net_name = qs_detect_network(cat_text, [x.get("name") for x in lst])
        net_cats.setdefault(net_name, []).append(cat_text)

    added_total = 0
    skipped_total = 0
    net_added_map = {}
    for net_name, cats in net_cats.items():
        if net_name not in db_data["services"]:
            db_data["services"][net_name] = []
        net_added = 0
        for c in cats:
            if c not in db_data["services"][net_name]:
                db_data["services"][net_name].append(c)
            lst = db_data["items"].setdefault(item_key(net_name, c), [])
            existing = {(it["sid"], it["api_url"]) for it in lst}
            for found in import_cat_items(services, c):
                item = import_build_item(found, api["url"], currency)
                key = (item["sid"], item["api_url"])
                if svc_key(item["api_url"], item["sid"]) in svc_blocked():
                    skipped_total += 1   # avtomatik olib tashlangan xizmat qayta qo'shilmaydi
                    continue
                if key in existing:
                    skipped_total += 1
                    continue
                lst.append(item)
                existing.add(key)
                added_total += 1
                net_added += 1
            qs_apply_labels(net_name, c)   # HAR BIR bo'lim uchun (avval faqat oxirgisiga ishlardi)
        net_added_map[net_name] = net_added
    return True, None, net_added_map, added_total, skipped_total, (api, services, currency)


@dp.callback_query(F.data == "qs_go")
async def qs_go_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    data = await state.get_data()
    apis = db_data.get("apis", [])
    selected = sorted(i for i in set(data.get("qs_selected") or []) if i < len(apis))
    if not selected:
        await call.answer("⚠️ Avval kamida bitta API belgilang!", show_alert=True)
        return
    await call.answer()
    await safe_edit(
        call.message,
        f"🔍 {len(selected)} ta provayder tahlil qilinmoqda, tarmoq va xizmatlar avtomatik aniqlanmoqda...\n\n⏳ Biroz kuting...",
    )

    provider_lines = []
    error_lines = []
    combined_net_added = {}
    total_added = 0
    total_skipped = 0
    cheap_sources = []
    for ai in selected:
        api = apis[ai]
        ok, err, net_added_map, added, skipped, src = await qs_import_from_api(ai)
        if not ok:
            error_lines.append(f"❌ {api_title(api)}: {err}")
            continue
        provider_lines.append(f"🔌 {api_title(api)} — {added} ta xizmat")
        total_added += added
        total_skipped += skipped
        cheap_sources.append(src)
        for net_name, net_added in net_added_map.items():
            combined_net_added[net_name] = combined_net_added.get(net_name, 0) + net_added
    # 🎁 ARZON XIZMATLAR 🎁 — tanlangan barcha saytlardagi eng arzon xizmatlar
    cheap_added = qs_build_cheap_net(cheap_sources) if cheap_sources else 0
    if cheap_added:
        combined_net_added[QS_CHEAP_NET] = cheap_added
    qs_repair_networks()          # tartib (Instagram, Telegram, TikTok, YouTube, ARZON) va nomlar
    save_data(db_data)
    await state.update_data(qs_selected=[])

    text = (
        f"✅ Tayyor!\n\n"
        f"📡 Tahlil qilingan provayderlar: {len(selected)} ta\n"
        f"🌐 Aniqlangan ijtimoiy tarmoqlar: {len(combined_net_added)} ta\n"
        f"📦 Jami ulangan xizmatlar: {total_added} ta\n"
    )
    if provider_lines:
        text += "\n" + "\n".join(provider_lines)
    if combined_net_added:
        text += "\n\n" + "\n".join(f"{n}: {v} xizmat" for n, v in combined_net_added.items())
    if total_skipped:
        text += f"\n\n⚠️ Allaqachon mavjud bo'lgani uchun o'tkazib yuborildi: {total_skipped} ta"
    if error_lines:
        text += "\n\n" + "\n".join(error_lines)
    await call.message.answer(text)
    await call.message.answer("👇 Admin panel", reply_markup=build_admin_kb(call.from_user.id))


async def qs_refresh_cheap():
    """Barcha ulangan saytlardan xizmatlarni olib, ARZON XIZMATLAR ni joriy narx chegarasi bo'yicha
    qayta to'ldiradi. Qaytaradi: (qo'shilgan_soni, xatolar_ro'yxati)."""
    sources, errors = [], []
    for api in db_data.get("apis", []):
        ok, services = await fetch_api_services(api["url"], api["key"])
        if not ok:
            errors.append(f"❌ {api_title(api)}: {services}")
            continue
        _, _, currency = await fetch_api_balance(api["url"], api["key"])
        sources.append((api, services, currency or "USD"))
    qs_repair_networks()
    added = qs_build_cheap_net(sources) if sources else 0
    qs_repair_networks()
    save_data(db_data)
    return added, errors


def qs_refresh_text(added, errors):
    text = (
        f"✅ Tayyor!\n\n💰 Narx chegarasi: {fmt_money(cheap_max_rate())} so'm (1000 ta uchun)\n"
        f"🎁 ARZON XIZMATLAR: {added} ta xizmat"
    )
    if errors:
        text += "\n\n" + "\n".join(errors)
    return text


@dp.message(Command("arzon"))
async def arzon_cmd(message: types.Message, state: FSMContext):
    """Faqat owner: 🎁 ARZON XIZMATLAR 🎁 ni qayta to'ldiradi, tarmoq nomi/tartibini to'g'rilaydi."""
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    if not db_data.get("apis"):
        await message.answer("⚠️ Avval API provayder qo'shing.")
        return
    wait = await message.answer("⏳ Saytlardagi arzon xizmatlar qidirilmoqda...")
    added, errors = await qs_refresh_cheap()
    await wait.edit_text(qs_refresh_text(added, errors))


@dp.callback_query(F.data == "qs_cheap_refresh")
async def qs_cheap_refresh_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await call.answer("⏳ Yangilanmoqda...")
    await safe_edit(call.message, "⏳ Saytlardagi arzon xizmatlar qidirilmoqda...")
    added, errors = await qs_refresh_cheap()
    await call.message.answer(qs_refresh_text(added, errors))
    await qs_render(call.message, state)


@dp.callback_query(F.data == "qs_cheap_rate")
async def qs_cheap_rate_start(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.set_state(AdminState.waiting_for_cheap_rate)
    await safe_edit(
        call.message,
        "💰 Arzon narx chegarasi\n\n"
        f"Hozir: {fmt_money(cheap_max_rate())} so'm (1000 ta uchun)\n\n"
        "🎁 ARZON XIZMATLAR ga saytdagi (ustamasiz) narxi shu chegaradan arzon yoki teng barcha xizmatlar qo'shiladi.\n"
        "Yangi chegarani so'mda yuboring, masalan: 3000",
        kb([[InlineKeyboardButton(text="❌ Bekor qilish", callback_data="qs_home", **sk("danger"))]]),
    )
    await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_cheap_rate))
async def qs_cheap_rate_save(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    raw = (message.text or "").lower().replace("so'm", "").replace("som", "").replace(" ", "").replace(",", ".")
    mult = 1
    if raw.endswith("ming"):
        raw, mult = raw[:-4], 1000
    try:
        val = float(raw) * mult
    except ValueError:
        await message.answer("❌ Faqat son yuboring. Masalan: 5000")
        return
    if val <= 0:
        await message.answer("❌ Chegara 0 dan katta bo'lsin. Masalan: 5000")
        return
    db_data["settings"]["cheap_max_rate"] = val
    save_data(db_data)
    await state.set_state(None)
    wait = await message.answer(f"✅ Chegara {fmt_money(val)} so'mga o'zgardi.\n⏳ ARZON XIZMATLAR yangilanmoqda...")
    if db_data.get("apis"):
        added, errors = await qs_refresh_cheap()
        await wait.edit_text(qs_refresh_text(added, errors))
    else:
        await wait.edit_text(f"✅ Chegara {fmt_money(val)} so'mga o'zgardi. API qo'shilgach arzon xizmatlar shu chegara bilan yig'iladi.")


# ---------------------------------------------------------------- ADMIN: NARX USTAMASI
def markup_values():
    st = db_data["settings"]
    return float(st.get("markup_percent", 0) or 0), float(st.get("markup_fixed", 0) or 0)


def markup_text():
    pct, fixed = markup_values()
    example = 10000 * (1 + pct / 100) + fixed
    return (
        "💹 Narx ustamasi\n\n"
        "Barcha xizmatlarning sotuv narxi = saytdagi narx + ustama.\n"
        "Foiz ham, summa ham bir vaqtda ishlashi mumkin.\n\n"
        f"📈 Foiz: {pct:g}%\n"
        f"💵 Qo'shimcha summa: {fmt_money(fixed)} so'm (1000 ta uchun)\n\n"
        f"🧮 Misol: saytda 10 000 so'm bo'lsa, botda {fmt_money(example)} so'm bo'ladi.\n\n"
        "ℹ️ Ustama qo'shilmaydi: 🎁 ARZON XIZMATLAR 🎁 dagi xizmatlarga, nomida (tarmoq/bo'lim/xizmat) TEKIN yoki BEPUL so'zi bor xizmatlarga, narxi 0 va qo'lda narx qo'yilgan xizmatlarga."
    )


def markup_markup():
    return kb([
        [InlineKeyboardButton(text="📈 Foiz qo'shish (%)", callback_data="mk_pct", style="primary")],
        [InlineKeyboardButton(text="💵 Summa qo'shish (so'm)", callback_data="mk_fix", style="primary")],
        [InlineKeyboardButton(text="♻️ Ustamani o'chirish", callback_data="mk_reset", style="danger")],
    ])


def parse_number(text):
    raw = (text or "").lower().replace("so'm", "").replace("som", "").replace("%", "").replace(" ", "").replace(",", ".")
    mult = 1
    if raw.endswith("ming"):
        raw, mult = raw[:-4], 1000
    return float(raw) * mult


@dp.message(lambda m: bool(m.text) and is_admin_btn(m.text, "adm_markup"))
async def markup_menu_handler(message: types.Message, state: FSMContext):
    await state.clear()
    if has_perm(message.from_user.id, "adm_markup"):
        await message.answer(markup_text(), reply_markup=markup_markup())


@dp.callback_query(F.data == "mk_home")
async def markup_home_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.clear()
    await safe_edit(call.message, markup_text(), markup_markup())
    await call.answer()


@dp.callback_query(F.data.in_({"mk_pct", "mk_fix"}))
async def markup_ask_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    cancel = kb([[InlineKeyboardButton(text="❌ Bekor qilish", callback_data="mk_home", **sk("danger"))]])
    if call.data == "mk_pct":
        await state.set_state(AdminState.waiting_for_markup_percent)
        text = "📈 Necha foiz qo'shib sotasiz?\n\nMasalan: 20  (saytdagi narxga +20%)\nFoizni o'chirish uchun 0 yuboring."
    else:
        await state.set_state(AdminState.waiting_for_markup_fixed)
        text = "💵 Har 1000 ta uchun necha so'm qo'shib sotasiz?\n\nMasalan: 1500  (yoki 1.5ming)\nSummani o'chirish uchun 0 yuboring."
    await safe_edit(call.message, text, cancel)
    await call.answer()


async def markup_save(message: types.Message, state: FSMContext, key, max_value=None):
    if not is_admin(message.from_user.id):
        return
    try:
        val = parse_number(message.text)
    except ValueError:
        await message.answer("❌ Faqat son yuboring. Masalan: 20")
        return
    if val < 0 or (max_value is not None and val > max_value):
        await message.answer("❌ Qiymat noto'g'ri. Manfiy bo'lmasin" + (f" va {max_value:g} dan oshmasin." if max_value else "."))
        return
    db_data["settings"][key] = val
    changed = apply_markup(db_data)
    save_data(db_data)
    await state.clear()
    await message.answer(f"✅ Saqlandi! Narxi yangilangan xizmatlar: {changed} ta\n\n" + markup_text(), reply_markup=markup_markup())


@dp.message(StateFilter(AdminState.waiting_for_markup_percent))
async def markup_percent_save(message: types.Message, state: FSMContext):
    await markup_save(message, state, "markup_percent", max_value=1000)


@dp.message(StateFilter(AdminState.waiting_for_markup_fixed))
async def markup_fixed_save(message: types.Message, state: FSMContext):
    await markup_save(message, state, "markup_fixed")


@dp.callback_query(F.data == "mk_reset")
async def markup_reset_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    db_data["settings"]["markup_percent"] = 0
    db_data["settings"]["markup_fixed"] = 0
    changed = apply_markup(db_data)   # narxlar asl (sayt) narxiga qaytadi
    save_data(db_data)
    await safe_edit(call.message, f"♻️ Ustama o'chirildi, narxlar asl holiga qaytdi ({changed} ta xizmat).\n\n" + markup_text(), markup_markup())
    await call.answer()


# ---------------------------------------------------------------- ADMIN: ANTI-SPAM SOZLAMALARI
def antispam_text():
    status = "✅ Yoqilgan" if antispam_enabled() else "⛔ O'chirilgan"
    return (
        "🛡 <b>Anti-spam</b>\n\n"
        "Arzon xizmatga juda tez-tez buyurtma bergan foydalanuvchini vaqtincha bloklaydi.\n\n"
        f"⚙️ Holati: {status}\n"
        f"💰 Arzon narx chegarasi: {fmt_money(antispam_price_limit())} so'm\n"
        f"🔢 Limit: {antispam_count_limit()} ta buyurtma\n"
        f"⏱ Oraliq: {db_data['settings'].get('antispam_window_min', 5)} daqiqa\n"
        f"🚫 Bloklash muddati: {db_data['settings'].get('antispam_cooldown_min', 10)} daqiqa"
    )


def antispam_markup():
    enabled = antispam_enabled()
    return kb([
        [InlineKeyboardButton(
            text="⛔ O'chirish" if enabled else "✅ Yoqish",
            callback_data="asp_toggle",
            style="danger" if enabled else "success",
        )],
        [InlineKeyboardButton(text="💰 Narx chegarasi", callback_data="asp_price", style="primary")],
        [InlineKeyboardButton(text="🔢 Limit", callback_data="asp_count", style="primary")],
        [InlineKeyboardButton(text="⏱ Oraliq (daqiqa)", callback_data="asp_window", style="primary")],
        [InlineKeyboardButton(text="🚫 Bloklash muddati (daqiqa)", callback_data="asp_cooldown", style="primary")],
    ])


@dp.message(lambda m: bool(m.text) and is_admin_btn(m.text, "adm_antispam"))
async def antispam_menu_handler(message: types.Message, state: FSMContext):
    await state.clear()
    if has_perm(message.from_user.id, "adm_antispam"):
        await message.answer(antispam_text(), reply_markup=antispam_markup(), parse_mode="HTML")


@dp.callback_query(F.data == "asp_home")
async def antispam_home_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.clear()
    await safe_edit(call.message, antispam_text(), antispam_markup(), parse_mode="HTML")
    await call.answer()


@dp.callback_query(F.data == "asp_toggle")
async def antispam_toggle_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    st = db_data["settings"]
    st["antispam_enabled"] = not antispam_enabled()
    log_action(call.from_user.id, "🛡 Anti-spamni yoqdi" if st["antispam_enabled"] else "🛡 Anti-spamni o'chirdi")
    save_data(db_data)
    await safe_edit(call.message, antispam_text(), antispam_markup(), parse_mode="HTML")
    await call.answer("✅ Yoqildi" if st["antispam_enabled"] else "⛔ O'chirildi")


ANTISPAM_ASK = {
    "asp_price": (AdminState.waiting_for_antispam_price, "💰 Arzon narx chegarasini kiriting (so'm).\n\nMasalan: 1000"),
    "asp_count": (AdminState.waiting_for_antispam_count, "🔢 Necha marta buyurtma bersa bloklansin?\n\nMasalan: 10"),
    "asp_window": (AdminState.waiting_for_antispam_window, "⏱ Necha daqiqalik oraliqda hisoblansin?\n\nMasalan: 5"),
    "asp_cooldown": (AdminState.waiting_for_antispam_cooldown, "🚫 Necha daqiqaga bloklansin?\n\nMasalan: 10"),
}


@dp.callback_query(F.data.in_(ANTISPAM_ASK.keys()))
async def antispam_ask_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    new_state, text = ANTISPAM_ASK[call.data]
    await state.set_state(new_state)
    cancel = kb([[InlineKeyboardButton(text="❌ Bekor qilish", callback_data="asp_home", **sk("danger"))]])
    await safe_edit(call.message, text, cancel)
    await call.answer()


async def antispam_save(message: types.Message, state: FSMContext, key, min_value=0, as_int=False):
    if not is_admin(message.from_user.id):
        return
    raw = (message.text or "").strip().replace(",", ".")
    try:
        val = float(raw)
    except ValueError:
        await message.answer("❌ Faqat son yuboring. Masalan: 10")
        return
    if val < min_value:
        await message.answer(f"❌ Qiymat {min_value:g} dan kam bo'lmasin.")
        return
    db_data["settings"][key] = int(val) if as_int else val
    save_data(db_data)
    await state.clear()
    await message.answer("✅ Saqlandi!\n\n" + antispam_text(), reply_markup=antispam_markup(), parse_mode="HTML")


@dp.message(StateFilter(AdminState.waiting_for_antispam_price))
async def antispam_price_save(message: types.Message, state: FSMContext):
    await antispam_save(message, state, "antispam_price_limit", min_value=0)


@dp.message(StateFilter(AdminState.waiting_for_antispam_count))
async def antispam_count_save(message: types.Message, state: FSMContext):
    await antispam_save(message, state, "antispam_count_limit", min_value=1, as_int=True)


@dp.message(StateFilter(AdminState.waiting_for_antispam_window))
async def antispam_window_save(message: types.Message, state: FSMContext):
    await antispam_save(message, state, "antispam_window_min", min_value=1, as_int=True)


@dp.message(StateFilter(AdminState.waiting_for_antispam_cooldown))
async def antispam_cooldown_save(message: types.Message, state: FSMContext):
    await antispam_save(message, state, "antispam_cooldown_min", min_value=1, as_int=True)


# ---------------------------------------------------------------- AVTO-OLIB TASHLASH (buyurtma qabul qilinmasa)
# Bir xizmatga BIR KUN ichida (00:00:00 — 23:59:59) 3 ta turli foydalanuvchi buyurtma bersa va
# uchalasida ham buyurtma qabul qilinmasa, xizmat botdan olib tashlanadi, admin xabardor qilinadi
# va "♻️ Qayta joylash" tugmasi orqali xizmat avvalgi joyiga qaytariladi.
SVC_FAIL_LIMIT = 3
# Foydalanuvchining o'z xatosi (havola/miqdor) bo'lgan xatolar xizmatning aybi hisoblanmaydi
SVC_USER_ERR_RE = re.compile(r"\b(link|url|quantity|private|username|minimum|maximum|min|max)\b", re.IGNORECASE)


def svc_key(api_url, sid):
    return f"{api_url}|{sid}"


def svc_blocked():
    return set(db_data["settings"].setdefault("blocked_services", []))


def svc_find_entries(api_url, sid):
    """Shu provayder xizmati joylashgan barcha (tarmoq, bo'lim, o'rin) larni topadi."""
    res = []
    for net, cats in db_data["services"].items():
        for cat in cats:
            for idx, it in enumerate(get_items(net, cat)):
                if it.get("api_url") == api_url and str(it.get("sid")) == str(sid):
                    res.append((net, cat, idx))
    return res


def svc_remove(api_url, sid):
    """Xizmatni barcha bo'limlardan olib tashlaydi va tiklash uchun yozib qo'yadi. Yozuvni qaytaradi."""
    entries = svc_find_entries(api_url, sid)
    if not entries:
        return None
    saved = []
    for net, cat, idx in sorted(entries, key=lambda e: (e[0], e[1], -e[2])):   # orqadan boshlab o'chiramiz
        lst = db_data["items"].get(item_key(net, cat), [])
        saved.append({"net": net, "cat": cat, "idx": idx, "item": lst.pop(idx)})
    saved.sort(key=lambda e: (e["net"], e["cat"], e["idx"]))
    st = db_data["settings"]
    st["last_removed_id"] = (st.get("last_removed_id", 0) or 0) + 1
    rec = {
        "id": st["last_removed_id"],
        "key": svc_key(api_url, sid),
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "entries": saved,
    }
    db_data["removed_services"].append(rec)
    blocked = st.setdefault("blocked_services", [])
    if rec["key"] not in blocked:
        blocked.append(rec["key"])
    return rec


def svc_restore(rec):
    """Olib tashlangan xizmatni avvalgi bo'lim va o'rniga qaytaradi. Qaytarilgan nusxalar soni."""
    n = 0
    for e in rec["entries"]:
        cats = db_data["services"].setdefault(e["net"], [])
        if e["cat"] not in cats:
            cats.append(e["cat"])
        lst = db_data["items"].setdefault(item_key(e["net"], e["cat"]), [])
        if any(i.get("api_url") == e["item"].get("api_url") and str(i.get("sid")) == str(e["item"].get("sid")) for i in lst):
            continue
        lst.insert(min(e["idx"], len(lst)), e["item"])
        n += 1
    blocked = db_data["settings"].setdefault("blocked_services", [])
    if rec["key"] in blocked:
        blocked.remove(rec["key"])
    db_data["removed_services"] = [r for r in db_data["removed_services"] if r["id"] != rec["id"]]
    return n


async def svc_track(api_url, sid, uid, outcome, err="", date=None):
    """outcome: 'ok' (provayder buyurtmani qabul qildi) yoki 'fail' (qabul qilmadi/bekor qildi).
    Xatolik hech qachon buyurtma jarayonini buzmaydi."""
    try:
        if not api_url or sid is None:
            return
        if outcome == "fail" and err and SVC_USER_ERR_RE.search(err):
            return   # foydalanuvchi xatosi (masalan noto'g'ri havola)
        today = datetime.now().strftime("%Y-%m-%d")
        date = date or today
        track = db_data["settings"].setdefault("svc_track", {})
        key = svc_key(api_url, sid)
        t = track.get(key)
        if not t or t.get("date") != date:
            if t and str(t.get("date")) > date:
                return   # eski kunga tegishli kech kelgan natija
            t = track[key] = {"date": date, "fail": [], "ok": []}
        uid = int(uid)
        if outcome == "ok":
            if uid not in t["ok"]:
                t["ok"].append(uid)
            if uid in t["fail"]:
                t["fail"].remove(uid)
        else:
            if uid in t["ok"]:
                t["ok"].remove(uid)
            if uid not in t["fail"]:
                t["fail"].append(uid)
            t["last_err"] = str(err)[:200]
        # eski kunlar yozuvlarini tozalash
        for k in [k for k, v in track.items() if v.get("date") != today and k != key]:
            track.pop(k, None)

        limit = int(db_data["settings"].get("svc_fail_limit", SVC_FAIL_LIMIT) or SVC_FAIL_LIMIT)
        if outcome == "fail" and len(t["fail"]) >= limit and not t["ok"]:
            entries = svc_find_entries(api_url, sid)
            sample = None
            if entries:
                sample = dict(get_items(entries[0][0], entries[0][1])[entries[0][2]])
            rec = svc_remove(api_url, sid)
            track.pop(key, None)
            save_data(db_data)
            if rec:
                await svc_notify_removed(rec, sample, list(t["fail"]), t.get("last_err", ""), date)
        else:
            save_data(db_data)
    except Exception as e:
        print("Xizmat nazoratida xato:", e)


async def svc_notify_removed(rec, sample, users, err, date):
    api = find_api_by_url(sample.get("api_url")) if sample else None
    text = (
        "⚠️ Xizmat avtomatik olib tashlandi!\n\n"
        f"📦 Xizmat: {sample.get('name', '—') if sample else rec['key']}\n"
        f"🔑 Xizmat IDsi: {sample.get('bid', '—') if sample else '—'}\n"
        f"🔌 Sayt: {api_title(api) if api else '—'} (#{rec['key'].split('|')[-1]})\n"
        f"📍 Olib tashlangan joylar: {len(rec['entries'])} ta\n\n"
        f"📅 {date} kuni {len(users)} ta foydalanuvchi buyurtma bergan va uchalasida ham buyurtma qabul qilinmadi.\n"
        f"👥 Foydalanuvchilar: {', '.join(str(u) for u in users)}\n"
    )
    if err:
        text += f"❗ Oxirgi xato: {err}\n"
    text += "\nXizmatni qaytarish uchun pastdagi tugmani bosing 👇"
    try:
        await bot.send_message(
            OWNER_ID, text,
            reply_markup=kb([[InlineKeyboardButton(text="♻️ Qayta joylash", callback_data=f"svc_rs_{rec['id']}", style="success")]]),
        )
    except Exception as e:
        print("Adminga xabar yuborib bo'lmadi:", e)


@dp.callback_query(F.data.startswith("svc_rs_"))
async def svc_restore_cb(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    rid = int(call.data.split("_")[-1])
    rec = next((r for r in db_data["removed_services"] if r["id"] == rid), None)
    if not rec:
        await call.answer("Bu xizmat allaqachon qayta tiklangan.", show_alert=True)
        return
    n = svc_restore(rec)
    save_data(db_data)
    await safe_edit(call.message, (call.message.text or "") + f"\n\n✅ Qayta tiklandi ({n} ta joyga qaytarildi).")
    await call.answer("♻️ Xizmat qayta joylandi")


# ---------------------------------------------------------------- ADMIN: API BOSHQARUVI
async def show_api_list(message_or_call):
    apis = db_data.get("apis", [])
    text = f"🔑 API pravayderlar ro'yhati: {len(apis)} ta\n\n"
    results = await asyncio.gather(
        *(fetch_api_balance(api.get("url"), api.get("key")) for api in apis)
    )
    buttons = []
    for idx, (api, (ok, balance, currency)) in enumerate(zip(apis, results), 1):
        bal_str = f"{balance} {currency}" if ok else "Xato!"
        text += f"{idx}. {api_title(api)}  ({bal_str})\n"
        buttons.append(InlineKeyboardButton(text=f"| • {idx} • |", callback_data=f"view_api_{idx-1}", style="primary"))
    buttons = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]  # raqamlar yonma-yon, qatorda 3 tadan
    buttons.append([InlineKeyboardButton(text="➕ Api qo'shish", callback_data="add_api", style="success")])

    if isinstance(message_or_call, types.Message):
        await message_or_call.answer(text, reply_markup=kb(buttons))
    else:
        await safe_edit(message_or_call.message, text, kb(buttons))


@dp.message(lambda m: bool(m.text) and is_admin_btn(m.text, "adm_api"))
async def api_management_handler(message: types.Message, state: FSMContext):
    await state.clear()
    if has_perm(message.from_user.id, "adm_api"):
        await show_api_list(message)


@dp.callback_query(F.data == "back_to_api_list")
async def back_to_api_list_cb(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    if is_admin(call.from_user.id):
        await show_api_list(call)
        await call.answer()


@dp.callback_query(F.data.startswith("view_api_"))
async def view_api_details(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    idx = int(call.data.replace("view_api_", ""))
    apis = db_data.get("apis", [])
    if idx < len(apis):
        url, key = apis[idx].get("url"), apis[idx].get("key")
        ok, balance, currency = await fetch_api_balance(url, key)
        bal_str = f"{balance} {currency}" if ok else "Xato!"
        threshold = apis[idx].get("alert_threshold") or 0
        thr_line = f"{threshold} {currency}" if threshold > 0 else "O'rnatilmagan (ogohlantirish o'chiq)"
        text = (
            f"{idx+1}. {api_title(apis[idx])}  ✅\n\n🏷 Nomi: {api_title(apis[idx])}\n🔗 Havola: {url}\n🔑 Kalit: {key}\n\n"
            f"💰 Balans: {bal_str}\n⚠️ Kam balans chegarasi: {thr_line}"
        )
        rows = [
            [InlineKeyboardButton(text="✒️ Nomi", callback_data=f"edit_api_name_{idx}", style="success"),
             InlineKeyboardButton(text="✒️ URL", callback_data=f"edit_api_url_{idx}", style="success")],
            [InlineKeyboardButton(text="✒️ Kalit", callback_data=f"edit_api_key_{idx}", style="success")],
            [InlineKeyboardButton(text="⚠️ Kam balans chegarasi", callback_data=f"edit_api_thr_{idx}", style="success")],
            [InlineKeyboardButton(text="🗑️ O'chirish", callback_data=f"del_api_{idx}", style="danger"),
             InlineKeyboardButton(text="⏪ Orqaga", callback_data="back_to_api_list", style="primary")],
        ]
        await safe_edit(call.message, text, kb(rows))
    await call.answer()


@dp.callback_query(F.data == "add_api")
async def add_api_start(call: types.CallbackQuery, state: FSMContext):
    if is_admin(call.from_user.id):
        await state.set_state(AdminState.waiting_for_api_url)
        await safe_edit(call.message, "🔗 API manzilini kiriting:\n\n📝 Namuna:\nhttp://example.com/api/v2", kb([back_btn("back_to_api_list")]))
        await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_api_url))
async def process_api_url(message: types.Message, state: FSMContext):
    if is_admin(message.from_user.id):
        await state.update_data(api_url=message.text.strip())
        await state.set_state(AdminState.waiting_for_api_key)
        await message.answer("✅ URL qabul qilindi!\n\n🔑 Endi API kalitini kiriting:", reply_markup=kb([back_btn("back_to_api_list")]))


@dp.message(StateFilter(AdminState.waiting_for_api_key))
async def process_api_key(message: types.Message, state: FSMContext):
    if is_admin(message.from_user.id):
        key = message.text.strip()
        data = await state.get_data()
        url = data.get("api_url")
        msg = await message.answer("🔄 API ulanishi va balans tekshirilmoqda...")
        ok, balance, currency = await fetch_api_balance(url, key)
        back = kb([back_btn("back_to_api_list")])
        if ok:
            db_data["apis"].append({"url": url, "key": key})
            save_data(db_data)
            await state.clear()
            await msg.edit_text(
                f"✅ API muvaffaqiyatli qo'shildi!\n\n💰 Balans: {balance} {currency}\n🔗 Havola: {url}\nKalit: {key}",
                reply_markup=back)
        else:
            await msg.edit_text(f"❌ Ulanishda xatolik yuz berdi!\nXato: {balance}\n\nQaytadan urinib ko'ring.", reply_markup=back)


@dp.callback_query(F.data.startswith("del_api_"))
async def delete_api(call: types.CallbackQuery):
    if is_admin(call.from_user.id):
        idx = int(call.data.replace("del_api_", ""))
        apis = db_data.get("apis", [])
        if idx < len(apis):
            apis.pop(idx)
            save_data(db_data)
            await call.answer("API o'chirildi!", show_alert=True)
        await show_api_list(call)


@dp.callback_query(F.data.startswith("edit_api_name_"))
async def edit_api_name_start(call: types.CallbackQuery, state: FSMContext):
    if is_admin(call.from_user.id):
        idx = int(call.data.replace("edit_api_name_", ""))
        if idx >= len(db_data["apis"]):
            await call.answer("API topilmadi", show_alert=True)
            return
        await state.set_state(AdminState.waiting_for_edit_api_name)
        await state.update_data(edit_idx=idx)
        await safe_edit(
            call.message,
            f"📝 Provayder uchun yangi nom kiriting:\n\nHozirgi nom: {api_title(db_data['apis'][idx])}\n\nMasalan: TOP | SMM",
            kb([back_btn(f"view_api_{idx}")]),
        )
        await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_edit_api_name))
async def process_edit_api_name(message: types.Message, state: FSMContext):
    if is_admin(message.from_user.id):
        data = await state.get_data()
        idx = data.get("edit_idx")
        name = (message.text or "").strip()
        if not name:
            await message.answer("❌ Nom bo'sh bo'lmasin:", reply_markup=kb([back_btn(f"view_api_{idx}")]))
            return
        if idx is not None and idx < len(db_data["apis"]):
            db_data["apis"][idx]["name"] = name
            save_data(db_data)
        await state.clear()
        await message.answer(f"✅ API nomi yangilandi: {name}", reply_markup=kb([back_btn(f"view_api_{idx}")]))


@dp.callback_query(F.data.startswith("edit_api_url_"))
async def edit_api_url_start(call: types.CallbackQuery, state: FSMContext):
    if is_admin(call.from_user.id):
        idx = int(call.data.replace("edit_api_url_", ""))
        await state.set_state(AdminState.waiting_for_edit_url)
        await state.update_data(edit_idx=idx)
        await safe_edit(call.message, "📝 Yangi URL manzilini kiriting:", kb([back_btn(f"view_api_{idx}")]))
        await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_edit_url))
async def process_edit_api_url(message: types.Message, state: FSMContext):
    if is_admin(message.from_user.id):
        data = await state.get_data()
        idx = data.get("edit_idx")
        if idx is not None and idx < len(db_data["apis"]):
            old_url = db_data["apis"][idx]["url"]
            new_url = message.text.strip()
            db_data["apis"][idx]["url"] = new_url
            # shu provayderdagi xizmatlar ham yangi manzilga ulanadi
            for lst in db_data["items"].values():
                for it in lst:
                    if it.get("api_url") == old_url:
                        it["api_url"] = new_url
            for o in db_data["orders"]:
                if o.get("api_url") == old_url:
                    o["api_url"] = new_url
            save_data(db_data)
        await state.clear()
        await message.answer("✅ API URL yangilandi!", reply_markup=kb([back_btn(f"view_api_{idx}")]))


@dp.callback_query(F.data.startswith("edit_api_key_"))
async def edit_api_key_start(call: types.CallbackQuery, state: FSMContext):
    if is_admin(call.from_user.id):
        idx = int(call.data.replace("edit_api_key_", ""))
        await state.set_state(AdminState.waiting_for_edit_key)
        await state.update_data(edit_idx=idx)
        await safe_edit(call.message, "📝 Yangi API kalitini kiriting:", kb([back_btn(f"view_api_{idx}")]))
        await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_edit_key))
async def process_edit_api_key(message: types.Message, state: FSMContext):
    if is_admin(message.from_user.id):
        data = await state.get_data()
        idx = data.get("edit_idx")
        if idx is not None and idx < len(db_data["apis"]):
            db_data["apis"][idx]["key"] = message.text.strip()
            save_data(db_data)
        await state.clear()
        await message.answer("✅ API kaliti yangilandi!", reply_markup=kb([back_btn(f"view_api_{idx}")]))


@dp.callback_query(F.data.startswith("edit_api_thr_"))
async def edit_api_threshold_start(call: types.CallbackQuery, state: FSMContext):
    if is_admin(call.from_user.id):
        idx = int(call.data.replace("edit_api_thr_", ""))
        if idx >= len(db_data["apis"]):
            await call.answer("API topilmadi", show_alert=True)
            return
        await state.set_state(AdminState.waiting_for_api_threshold)
        await state.update_data(edit_idx=idx)
        await safe_edit(
            call.message,
            "⚠️ Balans shu sondan past yoki teng bo'lsa, sizga ogohlantirish yuboriladi "
            "(API o'zining valyutasida, masalan USD yoki UZS).\n\n"
            "O'chirish uchun 0 kiriting.\n\nMasalan: 5",
            kb([back_btn(f"view_api_{idx}")]),
        )
        await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_api_threshold))
async def process_edit_api_threshold(message: types.Message, state: FSMContext):
    if is_admin(message.from_user.id):
        data = await state.get_data()
        idx = data.get("edit_idx")
        try:
            value = float((message.text or "").replace(",", ".").replace(" ", ""))
        except ValueError:
            await message.answer("❌ Faqat son kiriting. Masalan: 5", reply_markup=kb([back_btn(f"view_api_{idx}")]))
            return
        if value < 0:
            await message.answer("❌ Chegara manfiy bo'lmasin:", reply_markup=kb([back_btn(f"view_api_{idx}")]))
            return
        if idx is not None and idx < len(db_data["apis"]):
            db_data["apis"][idx]["alert_threshold"] = value
            _api_state(db_data["apis"][idx].get("url", "")).update(last_low_alert=None)
            save_data(db_data)
        await state.clear()
        msg = "✅ Kam balans chegarasi o'chirildi." if value == 0 else f"✅ Kam balans chegarasi o'rnatildi: {value}"
        await message.answer(msg, reply_markup=kb([back_btn(f"view_api_{idx}")]))


# ---------------------------------------------------------------- ADMIN: TARMOQLAR
async def show_admin_networks(target, edit=True):
    n = nets()
    if n:
        text, k = f"📂 Ijtimoiy tarmoqlar  ({len(n)} ta):", get_admin_services_inline()
    else:
        text = "⚠️ Ijtimoiy tarmoqlar mavjud emas!"
        k = kb([[InlineKeyboardButton(text="➕ Qo'shish", callback_data="add_social_network")]])
    if edit:
        await safe_edit(target, text, k)
    else:
        await target.answer(text, reply_markup=k)


@dp.message(lambda m: bool(m.text) and is_admin_btn(m.text, "adm_services"))
async def admin_services_handler(message: types.Message, state: FSMContext):
    await state.clear()
    if has_perm(message.from_user.id, "adm_services"):
        await show_admin_networks(message, edit=False)


@dp.callback_query(F.data == "add_social_network")
async def add_social_network_callback(call: types.CallbackQuery, state: FSMContext):
    if is_admin(call.from_user.id):
        await state.set_state(AdminState.waiting_for_network_name)
        await safe_edit(call.message, "📝 Yangi ijtimoiy tarmoq nomini kiriting:", kb([back_btn("back_to_services")]))
        await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_network_name))
async def process_network_name(message: types.Message, state: FSMContext):
    if is_admin(message.from_user.id):
        name = message.text.strip()
        if qs_compact(name) == "arzonxizmatlar":
            name = QS_CHEAP_NET   # oddiy yozilgan "ARZON XIZMATLAR" -> chiroyli nomi
        if name not in db_data["services"]:
            db_data["services"][name] = []
            qs_sort_networks()   # ARZON XIZMATLAR doim eng pastda qoladi
            qs_set_default_net_styles()
            save_data(db_data)
        await state.clear()
        rows = [
            [InlineKeyboardButton(text="➕ Yana qo'shish", callback_data="add_social_network")],
            back_btn("back_to_services"),
        ]
        await message.answer(f"✅ {name} - muvaffaqiyatli qo'shildi!", reply_markup=kb(rows))


@dp.callback_query(F.data == "delete_social_network")
async def delete_social_network_mode(call: types.CallbackQuery):
    if is_admin(call.from_user.id):
        n = nets()
        if not n:
            await call.answer("⚠️ O'chirish uchun tarmoq yo'q!", show_alert=True)
            return
        rows = grid([InlineKeyboardButton(text=f"❌ {name}", callback_data=f"del_net_{i}", style="danger") for i, name in enumerate(n)])
        rows.append(back_btn("back_to_services"))
        await safe_edit(call.message, "🗑 O'chirmoqchi bo'lgan tarmoqni tanlang:", kb(rows))
        await call.answer()


@dp.callback_query(F.data.startswith("del_net_"))
async def process_delete_network(call: types.CallbackQuery):
    if is_admin(call.from_user.id):
        ni = int(call.data.replace("del_net_", ""))
        net = get_net(ni)
        if net:
            del db_data["services"][net]
            for k in [k for k in db_data["items"] if k.startswith(f"{net}|")]:
                del db_data["items"][k]
            save_data(db_data)
            await call.answer(f"{net} o'chirildi!", show_alert=True)
        await show_admin_networks(call.message)


@dp.callback_query(F.data == "back_to_services")
async def back_to_services_callback(call: types.CallbackQuery, state: FSMContext):
    if is_admin(call.from_user.id):
        await state.clear()
        await show_admin_networks(call.message)
        await call.answer()


# ---------------------------------------------------------------- ADMIN: BO'LIMLAR
async def show_admin_categories(call_message, ni):
    net = get_net(ni)
    if net is None:
        await show_admin_networks(call_message)
        return
    cats = db_data["services"].get(net, [])
    rows = [[InlineKeyboardButton(text=c, callback_data=f"cat_info_{ni}_{ci}", **sk(cat_style(net, c)))] for ci, c in enumerate(cats)]
    rows.append([
        InlineKeyboardButton(text="➕ Qo'shish", callback_data=f"add_cat_{ni}"),
        InlineKeyboardButton(text="➖ Ayirish", callback_data=f"del_mode_cat_{ni}"),
    ])
    rows.append([
        InlineKeyboardButton(text="✒️ Tahrirlash", callback_data=f"edit_net_{ni}"),
        InlineKeyboardButton(text="🎨 Rangi", callback_data=f"cs_n_{ni}"),
    ])
    rows.append(back_btn("back_to_services"))
    text = f"📂 {net} bo'limlari ({len(cats)} ta):" if cats else f"⚠️ {net} ichida bo'limlar mavjud emas!"
    await safe_edit(call_message, text, kb(rows))


@dp.callback_query(F.data.startswith("edit_net_"))
async def edit_network_start(call: types.CallbackQuery, state: FSMContext):
    if is_admin(call.from_user.id):
        ni = int(call.data.split("_")[2])
        net = get_net(ni)
        if net is None:
            await call.answer("Topilmadi", show_alert=True)
            return
        await state.set_state(AdminState.waiting_for_edit_net_name)
        await state.update_data(ni=ni)
        await safe_edit(call.message, f"📝 [{net}] uchun yangi nom kiriting:", kb([back_btn(f"a_net_{ni}")]))
        await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_edit_net_name))
async def process_edit_network_name(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    ni = data.get("ni")
    old = get_net(ni)
    new = (message.text or "").strip()
    back = kb([back_btn(f"a_net_{ni}")])
    if old is None:
        await state.clear()
        await message.answer("⚠️ Tarmoq topilmadi.")
        return
    if not new or "|" in new:
        await message.answer("❌ Nom bo'sh bo'lmasin va '|' belgisi bo'lmasin:", reply_markup=back)
        return
    if qs_compact(new) == "arzonxizmatlar" and QS_CHEAP_NET not in db_data["services"]:
        new = QS_CHEAP_NET   # oddiy yozilgan "ARZON XIZMATLAR" -> chiroyli nomi
    if new != old and new in db_data["services"]:
        await message.answer("❌ Bunday nomli tarmoq allaqachon bor. Boshqa nom kiriting:", reply_markup=back)
        return
    if new != old:
        rename_network(old, new)
        save_data(db_data)
    await state.clear()
    await message.answer(f"✅ Tarmoq nomi o'zgartirildi: {old} → {new}", reply_markup=back)


@dp.callback_query(F.data.startswith("a_net_"))
async def admin_network_click(call: types.CallbackQuery, state: FSMContext):
    if is_admin(call.from_user.id):
        await state.clear()
        await show_admin_categories(call.message, int(call.data.split("_")[2]))
        await call.answer()


@dp.callback_query(F.data.startswith("add_cat_"))
async def add_category_callback(call: types.CallbackQuery, state: FSMContext):
    if is_admin(call.from_user.id):
        ni = int(call.data.replace("add_cat_", ""))
        net = get_net(ni)
        if net is None:
            await call.answer("Topilmadi", show_alert=True)
            return
        await state.set_state(AdminState.waiting_for_category_name)
        await state.update_data(ni=ni)
        await safe_edit(call.message, f"📝 [{net}] uchun yangi bo'lim nomini kiriting:", kb([back_btn(f"a_net_{ni}")]))
        await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_category_name))
async def process_category_name(message: types.Message, state: FSMContext):
    if is_admin(message.from_user.id):
        data = await state.get_data()
        ni = data.get("ni")
        net = get_net(ni)
        name = message.text.strip()
        if net and name not in db_data["services"][net]:
            db_data["services"][net].append(name)
            save_data(db_data)
        await state.clear()
        rows = [
            [InlineKeyboardButton(text="➕ Yana qo'shish", callback_data=f"add_cat_{ni}")],
            back_btn(f"a_net_{ni}"),
        ]
        await message.answer(f"✅ {name} bo'limi muvaffaqiyatli qo'shildi!", reply_markup=kb(rows))


@dp.callback_query(F.data.startswith("del_mode_cat_"))
async def delete_category_mode(call: types.CallbackQuery):
    if is_admin(call.from_user.id):
        ni = int(call.data.replace("del_mode_cat_", ""))
        net = get_net(ni)
        cats = db_data["services"].get(net, []) if net else []
        if not cats:
            await call.answer("⚠️ O'chirish uchun bo'lim yo'q!", show_alert=True)
            return
        rows = grid([InlineKeyboardButton(text=f"❌ {c}", callback_data=f"del_cat_{ni}_{ci}", style="danger") for ci, c in enumerate(cats)])
        rows.append(back_btn(f"a_net_{ni}"))
        await safe_edit(call.message, "🗑 O'chirmoqchi bo'lgan bo'limni tanlang:", kb(rows))
        await call.answer()


@dp.callback_query(F.data.startswith("del_cat_"))
async def process_delete_category(call: types.CallbackQuery):
    if is_admin(call.from_user.id):
        _, _, ni, ci = call.data.split("_")
        ni, ci = int(ni), int(ci)
        net = get_net(ni)
        cat = get_cat(net, ci) if net else None
        if cat:
            db_data["services"][net].pop(ci)
            db_data["items"].pop(item_key(net, cat), None)
            save_data(db_data)
            await call.answer(f"{cat} o'chirildi!", show_alert=True)
        await show_admin_categories(call.message, ni)


# ---------------------------------------------------------------- ADMIN: BO'LIM ICHIDAGI XIZMATLAR
async def show_admin_category(call_message, ni, ci):
    net = get_net(ni)
    cat = get_cat(net, ci) if net else None
    if cat is None:
        await show_admin_networks(call_message)
        return
    items = get_items(net, cat)
    rows = [
        [InlineKeyboardButton(
            text=f"{it['name']} — {fmt_money(it['rate'])} so'm",
            callback_data=f"srv_info_{ni}_{ci}_{si}", **sk(srv_style(it)))]
        for si, it in enumerate(items)
    ]
    rows.append([
        InlineKeyboardButton(text="➕ Qo'shish", callback_data=f"add_srv_{ni}_{ci}"),
        InlineKeyboardButton(text="📥 Yuklab olish", callback_data=f"imp_srv_{ni}_{ci}"),
    ])
    rows.append([
        InlineKeyboardButton(text="✒️ Tahrirlash", callback_data=f"edit_cat_{ni}_{ci}"),
        InlineKeyboardButton(text="🎨 Rangi", callback_data=f"cs_c_{ni}_{ci}"),
    ])
    rows.append(back_btn(f"a_net_{ni}"))
    if items:
        text = f"📂 {net} › {cat}\n\nXizmatlar ({len(items)} ta):"
    else:
        text = "⚠️ Xizmatlar mavjud emas!"
    await safe_edit(call_message, text, kb(rows))


@dp.callback_query(F.data.startswith("cat_info_"))
async def admin_category_click(call: types.CallbackQuery, state: FSMContext):
    if is_admin(call.from_user.id):
        await state.clear()
        _, _, ni, ci = call.data.split("_")
        await show_admin_category(call.message, int(ni), int(ci))
        await call.answer()


@dp.callback_query(F.data.startswith("srv_info_"))
async def admin_service_info(call: types.CallbackQuery):
    if is_admin(call.from_user.id):
        _, _, ni, ci, si = call.data.split("_")
        ni, ci, si = int(ni), int(ci), int(si)
        net = get_net(ni)
        cat = get_cat(net, ci) if net else None
        items = get_items(net, cat) if cat else []
        if si >= len(items):
            await call.answer("Topilmadi", show_alert=True)
            return
        it = items[si]
        text = service_text(it) + f"\n\n🆔 Provayder ID: {it['sid']}\n🔗 Provayder: {urlparse(it['api_url']).netloc or it['api_url']}"
        rows = [
            [InlineKeyboardButton(text="✒️ Tahrirlash", callback_data=f"edit_srv_{ni}_{ci}_{si}"),
             InlineKeyboardButton(text="🗑️ O'chirish", callback_data=f"del_srv_{ni}_{ci}_{si}", style="danger")],
            back_btn(f"cat_info_{ni}_{ci}"),
        ]
        await safe_edit(call.message, text, kb(rows))
        await call.answer()


@dp.callback_query(F.data.startswith("del_srv_"))
async def admin_delete_service(call: types.CallbackQuery):
    if is_admin(call.from_user.id):
        _, _, ni, ci, si = call.data.split("_")
        ni, ci, si = int(ni), int(ci), int(si)
        net = get_net(ni)
        cat = get_cat(net, ci) if net else None
        items = get_items(net, cat) if cat else []
        if si < len(items):
            items.pop(si)
            save_data(db_data)
            await call.answer("Xizmat o'chirildi!", show_alert=True)
        await show_admin_category(call.message, ni, ci)


# --- Bo'lim nomini tahrirlash
@dp.callback_query(F.data.startswith("edit_cat_"))
async def edit_category_start(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    _, _, ni, ci = call.data.split("_")
    ni, ci = int(ni), int(ci)
    net = get_net(ni)
    cat = get_cat(net, ci) if net else None
    if cat is None:
        await call.answer("Topilmadi", show_alert=True)
        return
    await state.set_state(AdminState.waiting_for_edit_cat_name)
    await state.update_data(ni=ni, ci=ci)
    await safe_edit(call.message, f"📝 [{cat}] bo'limi uchun yangi nom kiriting:", kb([back_btn(f"cat_info_{ni}_{ci}")]))
    await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_edit_cat_name))
async def process_edit_category_name(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    ni, ci = data.get("ni"), data.get("ci")
    net = get_net(ni)
    cat = get_cat(net, ci) if net else None
    new = (message.text or "").strip()
    back = kb([back_btn(f"cat_info_{ni}_{ci}")])
    if cat is None:
        await state.clear()
        await message.answer("⚠️ Bo'lim topilmadi.")
        return
    if not new:
        await message.answer("❌ Nom bo'sh bo'lmasin:", reply_markup=back)
        return
    if new != cat and new in db_data["services"][net]:
        await message.answer("❌ Bunday nomli bo'lim allaqachon bor. Boshqa nom kiriting:", reply_markup=back)
        return
    if new != cat:
        rename_category(net, ci, new)
        save_data(db_data)
    await state.clear()
    await message.answer(f"✅ Bo'lim nomi o'zgartirildi: {cat} → {new}", reply_markup=back)


# --- Xizmatni tahrirlash (nom, narx, min, max)
@dp.callback_query(F.data.startswith("edit_srv_"))
async def edit_service_menu(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.clear()
    _, _, ni, ci, si = call.data.split("_")
    ni, ci, si = int(ni), int(ci), int(si)
    net = get_net(ni)
    cat = get_cat(net, ci) if net else None
    items = get_items(net, cat) if cat else []
    if si >= len(items):
        await call.answer("Topilmadi", show_alert=True)
        return
    rows = [
        [InlineKeyboardButton(text="✒️ Nomi", callback_data=f"esf_name_{ni}_{ci}_{si}"),
         InlineKeyboardButton(text="✒️ Narxi", callback_data=f"esf_rate_{ni}_{ci}_{si}")],
        [InlineKeyboardButton(text="✒️ Minimal", callback_data=f"esf_min_{ni}_{ci}_{si}"),
         InlineKeyboardButton(text="✒️ Maksimal", callback_data=f"esf_max_{ni}_{ci}_{si}")],
        [InlineKeyboardButton(text="📄 Tavsif", callback_data=f"esf_desc_{ni}_{ci}_{si}")],
        [InlineKeyboardButton(text="🔌 Provayder / ID", callback_data=f"esrv_prov_{ni}_{ci}_{si}")],
        [InlineKeyboardButton(text="🎨 Rangi", callback_data=f"cs_s_{ni}_{ci}_{si}")],
        back_btn(f"srv_info_{ni}_{ci}_{si}"),
    ]
    await safe_edit(call.message, service_text(items[si]) + "\n\nNimani tahrirlaysiz?", kb(rows))
    await call.answer()


# --- Xizmatning provayderi va provayderdagi ID sini o'zgartirish
@dp.callback_query(F.data.startswith("esrv_prov_"))
async def edit_service_pick_provider(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.clear()
    parts = call.data.split("_")
    ni, ci, si = int(parts[-3]), int(parts[-2]), int(parts[-1])
    net = get_net(ni)
    cat = get_cat(net, ci) if net else None
    items = get_items(net, cat) if cat else []
    if si >= len(items):
        await call.answer("Topilmadi", show_alert=True)
        return
    apis = db_data["apis"]
    if not apis:
        await call.answer("⚠️ Avval API provayder qo'shing!", show_alert=True)
        return

    it = items[si]
    cur_api = find_api_by_url(it.get("api_url"))
    text = "🔌 Xizmatni qaysi provayderga bog'lamoqchisiz?\n\n"
    if cur_api:
        text += f"Hozirgi provayder: {api_title(cur_api)} (ID: {it['sid']})\n\n"
    text += "Quyida mavjud provayderlar ro'yxati keltirilgan.\nKerakli API raqamini tanlang 👇\n\n"
    for i, a in enumerate(apis, 1):
        text += f"{i}. {api_title(a)}\n"

    nums = [InlineKeyboardButton(text=str(i + 1), callback_data=f"esrv_api_{ni}_{ci}_{si}_{i}") for i in range(len(apis))]
    rows = [nums[i:i + 5] for i in range(0, len(nums), 5)]
    rows.append(back_btn(f"edit_srv_{ni}_{ci}_{si}"))
    await safe_edit(call.message, text, kb(rows))
    await call.answer()


@dp.callback_query(F.data.startswith("esrv_api_"))
async def edit_service_ask_id(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    parts = call.data.split("_")
    ni, ci, si, ai = int(parts[-4]), int(parts[-3]), int(parts[-2]), int(parts[-1])
    if ai >= len(db_data["apis"]):
        await call.answer("API topilmadi", show_alert=True)
        return
    await state.set_state(AdminState.waiting_for_edit_service_id)
    await state.update_data(ni=ni, ci=ci, si=si, ai=ai)
    await safe_edit(
        call.message,
        "🔑 Provayderdagi yangi Xizmat (Service) ID sini kiriting:\n\nMasalan: 1227",
        kb([back_btn(f"edit_srv_{ni}_{ci}_{si}")]),
    )
    await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_edit_service_id))
async def process_edit_service_id(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    ni, ci, si, ai = data["ni"], data["ci"], data["si"], data["ai"]
    back = kb([back_btn(f"edit_srv_{ni}_{ci}_{si}")])

    net = get_net(ni)
    cat = get_cat(net, ci) if net else None
    items = get_items(net, cat) if cat else []
    if cat is None or si >= len(items) or ai >= len(db_data["apis"]):
        await state.clear()
        await message.answer("⚠️ Xizmat, bo'lim yoki API topilmadi.")
        return

    api = db_data["apis"][ai]
    title = api_title(api)
    sid = (message.text or "").strip()
    if not sid.isdigit():
        await message.answer("❌ Faqat raqam kiriting.\n\nMasalan: 1227", reply_markup=back)
        return

    msg = await message.answer("🔄 Xizmat qidirilmoqda...")
    ok, services = await fetch_api_services(api["url"], api["key"])
    if not ok:
        await msg.edit_text(f"❌ Provayderdan xizmatlarni olib bo'lmadi!\nXato: {services}\n\nBoshqa ID kiriting:", reply_markup=back)
        return

    found = next((s for s in services if str(s.get("service")) == sid), None)
    if not found:
        await msg.edit_text(f"❌ {title} provayderida #{sid} ID li xizmat mavjud emas!\n\nBoshqa ID kiriting:", reply_markup=back)
        return

    if any(i for i, it in enumerate(items) if i != si and it["sid"] == sid and it["api_url"] == api["url"]):
        await msg.edit_text(f"⚠️ #{sid} ID li xizmat bu bo'limga allaqachon qo'shilgan!\n\nBoshqa ID kiriting:", reply_markup=back)
        return

    _, _, currency = await fetch_api_balance(api["url"], api["key"])
    it = items[si]
    it["sid"] = sid
    it["api_url"] = api["url"]
    it["name"] = found.get("name", it.get("name", f"Xizmat #{sid}"))
    it["rate"] = to_uzs(found.get("rate", 0), currency or "USD")
    it.pop("base_rate", None)
    it.pop("manual_price", None)
    it["min"] = int(found.get("min", it.get("min", 1)))
    it["max"] = int(found.get("max", it.get("max", 1000000)))
    save_data(db_data)

    await state.clear()
    rows = [
        [InlineKeyboardButton(text="✒️ Yana tahrirlash", callback_data=f"edit_srv_{ni}_{ci}_{si}")],
        back_btn(f"srv_info_{ni}_{ci}_{si}"),
    ]
    await msg.edit_text(
        f"✅ Provayder yangilandi!\n\n🔌 Yangi provayder: {title}\n\n" + service_text(it),
        reply_markup=kb(rows),
    )


FIELD_PROMPTS = {
    "name": "📝 Xizmatning yangi nomini kiriting:",
    "rate": "💰 Yangi narxni kiriting (1000 ta uchun, so'mda):\n\nMasalan: 6500\nBepul qilish uchun: 0",
    "min": "📉 Yangi minimal miqdorni kiriting:\n\nMasalan: 10",
    "max": "📈 Yangi maksimal miqdorni kiriting:\n\nMasalan: 1000000",
    "desc": "📄 Xizmat tavsifini yuboring (foydalanuvchiga «Xizmat haqida ma'lumotlar» bo'limida ko'rinadi).\n\nBu tavsif provayder saytidagi tavsifdan ustun turadi.\nO'chirish uchun: 0 (shunda tavsif provayder saytidan olinadi)",
}


@dp.callback_query(F.data.startswith("esf_"))
async def edit_service_field(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    _, field, ni, ci, si = call.data.split("_")
    ni, ci, si = int(ni), int(ci), int(si)
    if field not in FIELD_PROMPTS:
        await call.answer("Noma'lum maydon", show_alert=True)
        return
    await state.set_state(AdminState.waiting_for_srv_value)
    await state.update_data(field=field, ni=ni, ci=ci, si=si)
    await safe_edit(call.message, FIELD_PROMPTS[field], kb([back_btn(f"edit_srv_{ni}_{ci}_{si}")]))
    await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_srv_value))
async def process_service_value(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    d = await state.get_data()
    field, ni, ci, si = d["field"], d["ni"], d["ci"], d["si"]
    back = kb([back_btn(f"edit_srv_{ni}_{ci}_{si}")])
    net = get_net(ni)
    cat = get_cat(net, ci) if net else None
    items = get_items(net, cat) if cat else []
    if si >= len(items):
        await state.clear()
        await message.answer("⚠️ Xizmat topilmadi.")
        return
    it = items[si]
    raw = (message.text or "").strip()

    if field == "name":
        if not raw:
            await message.answer("❌ Nom bo'sh bo'lmasin:", reply_markup=back)
            return
        it["name"] = raw
    elif field == "desc":
        if not raw:
            await message.answer("❌ Tavsif bo'sh bo'lmasin (o'chirish uchun 0 yuboring):", reply_markup=back)
            return
        if raw == "0":
            it.pop("desc", None)
        else:
            it["desc"] = raw[:1500]
    elif field == "rate":
        try:
            v = float(raw.replace(",", ".").replace(" ", ""))
        except ValueError:
            await message.answer("❌ Faqat son kiriting. Masalan: 6500", reply_markup=back)
            return
        if v < 0:
            await message.answer("❌ Narx manfiy bo'lmasin (0 = bepul):", reply_markup=back)
            return
        it["rate"] = round(v, 2)
        it["manual_price"] = True   # qo'lda qo'yilgan narxga ustama qo'shilmaydi
        it.pop("base_rate", None)
    else:
        try:
            v = int(raw)
        except ValueError:
            await message.answer("❌ Faqat butun son kiriting:", reply_markup=back)
            return
        if v < 1:
            await message.answer("❌ Miqdor 1 dan kichik bo'lmasin:", reply_markup=back)
            return
        if field == "min" and v > it["max"]:
            await message.answer(f"❌ Minimal maksimaldan ({it['max']}) katta bo'lmasin:", reply_markup=back)
            return
        if field == "max" and v < it["min"]:
            await message.answer(f"❌ Maksimal minimaldan ({it['min']}) kichik bo'lmasin:", reply_markup=back)
            return
        it[field] = v

    save_data(db_data)
    await state.clear()
    rows = [
        [InlineKeyboardButton(text="✒️ Yana tahrirlash", callback_data=f"edit_srv_{ni}_{ci}_{si}")],
        back_btn(f"srv_info_{ni}_{ci}_{si}"),
    ]
    await message.answer("✅ Xizmat yangilandi!\n\n" + service_text(it), reply_markup=kb(rows))


# --- Xizmat qo'shish: 1) API tanlash
@dp.callback_query(F.data.startswith("add_srv_"))
async def add_service_choose_api(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.clear()
    _, _, ni, ci = call.data.split("_")
    ni, ci = int(ni), int(ci)
    apis = db_data["apis"]
    if not apis:
        await call.answer("⚠️ Avval API provayder qo'shing!", show_alert=True)
        return

    text = "🔑 Xizmatni qaysi API orqali qo'shmoqchisiz?\n\nQuyida mavjud provayderlar ro'yxati keltirilgan.\nKerakli API raqamini tanlang 👇\n\n"
    for i, a in enumerate(apis, 1):
        text += f"{i}. {api_title(a)}\n"

    nums = [InlineKeyboardButton(text=str(i + 1), callback_data=f"pick_api_{ni}_{ci}_{i}") for i in range(len(apis))]
    rows = [nums[i:i + 5] for i in range(0, len(nums), 5)]
    rows.append(back_btn(f"cat_info_{ni}_{ci}"))
    await safe_edit(call.message, text, kb(rows))
    await call.answer()


# --- 2) Service ID so'rash
@dp.callback_query(F.data.startswith("pick_api_"))
async def add_service_ask_id(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    _, _, ni, ci, ai = call.data.split("_")
    ni, ci, ai = int(ni), int(ci), int(ai)
    if ai >= len(db_data["apis"]):
        await call.answer("API topilmadi", show_alert=True)
        return
    await state.set_state(AdminState.waiting_for_service_id)
    await state.update_data(ni=ni, ci=ci, ai=ai)
    await safe_edit(
        call.message,
        "🔑 Provayderdagi Xizmat (Service) ID sini kiriting:\n\nMasalan: 1227",
        kb([back_btn(f"cat_info_{ni}_{ci}")]),
    )
    await call.answer()


# --- 3) ID ni qidirish va qo'shish
@dp.message(StateFilter(AdminState.waiting_for_service_id))
async def process_service_id(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    ni, ci, ai = data["ni"], data["ci"], data["ai"]
    back = kb([back_btn(f"cat_info_{ni}_{ci}")])

    net = get_net(ni)
    cat = get_cat(net, ci) if net else None
    if cat is None or ai >= len(db_data["apis"]):
        await state.clear()
        await message.answer("⚠️ Tarmoq, bo'lim yoki API topilmadi.")
        return

    api = db_data["apis"][ai]
    title = api_title(api)
    sid = (message.text or "").strip()
    if not sid.isdigit():
        await message.answer("❌ Faqat raqam kiriting.\n\nMasalan: 1227", reply_markup=back)
        return

    msg = await message.answer("🔄 Xizmat qidirilmoqda...")
    ok, services = await fetch_api_services(api["url"], api["key"])
    if not ok:
        await msg.edit_text(f"❌ Provayderdan xizmatlarni olib bo'lmadi!\nXato: {services}\n\nBoshqa ID kiriting:", reply_markup=back)
        return

    found = next((s for s in services if str(s.get("service")) == sid), None)
    if not found:
        await msg.edit_text(f"❌ {title} provayderida #{sid} ID li xizmat mavjud emas!\n\nBoshqa ID kiriting:", reply_markup=back)
        return

    lst = db_data["items"].setdefault(item_key(net, cat), [])
    if any(it["sid"] == sid and it["api_url"] == api["url"] for it in lst):
        await msg.edit_text(f"⚠️ #{sid} ID li xizmat bu bo'limga allaqachon qo'shilgan!\n\nBoshqa ID kiriting:", reply_markup=back)
        return

    _, _, currency = await fetch_api_balance(api["url"], api["key"])
    rate_uzs = to_uzs(found.get("rate", 0), currency or "USD")
    item = {
        "sid": sid,
        "name": found.get("name", f"Xizmat #{sid}"),
        "rate": rate_uzs,
        "min": int(found.get("min", 1)),
        "max": int(found.get("max", 1000000)),
        "api_url": api["url"],
    }
    lst.append(item)
    save_data(db_data)

    await msg.edit_text(
        "✅ Xizmat muvaffaqiyatli qo'shildi!\n\n"
        f"📦 Xizmat nomi: {item['name']}\n"
        f"💰 Narx: {price_line(item['rate'])}\n"
        f"📉 Minimal: {item['min']} ta\n"
        f"📈 Maksimal: {item['max']} ta\n\n"
        "➕ Yana xizmat qo'shish uchun xizmat ID sini kiriting:",
        reply_markup=back,
    )


# ---------------------------------------------------------------- ADMIN: XIZMATLARNI PROVAYDERDAN YUKLAB OLISH
IMPORT_PAGE_SIZE = 8


def import_cat_items(services, cat):
    return [s for s in services if str(s.get("category") or "Boshqa").strip() == cat]


def import_build_item(found, api_url, currency):
    sid = str(found.get("service"))
    return {
        "sid": sid,
        "name": found.get("name") or f"Xizmat #{sid}",
        "rate": to_uzs(found.get("rate", 0), currency or "USD"),
        "min": int(found.get("min", 1) or 1),
        "max": int(found.get("max", 1000000) or 1000000),
        "api_url": api_url,
    }


# --- 1) API tanlash
@dp.callback_query(F.data.startswith("imp_srv_"))
async def import_choose_api(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.clear()
    _, _, ni, ci = call.data.split("_")
    ni, ci = int(ni), int(ci)
    apis = db_data["apis"]
    if not apis:
        await call.answer("⚠️ Avval API provayder qo'shing!", show_alert=True)
        return

    text = "🔑 Xizmatlarni qaysi API orqali yuklab olmoqchisiz?\n\nQuyida mavjud provayderlar ro'yxati keltirilgan.\nKerakli API raqamini tanlang 👇\n\n"
    for i, a in enumerate(apis, 1):
        text += f"{i}. {api_title(a)}\n"

    nums = [InlineKeyboardButton(text=str(i + 1), callback_data=f"imp_api_{ni}_{ci}_{i}") for i in range(len(apis))]
    rows = [nums[i:i + 5] for i in range(0, len(nums), 5)]
    rows.append(back_btn(f"cat_info_{ni}_{ci}"))
    await safe_edit(call.message, text, kb(rows))
    await call.answer()


# --- 2) Tanlangan APIdan kategoriyalarni olish
@dp.callback_query(F.data.startswith("imp_api_"))
async def import_choose_category(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    parts = call.data.split("_")
    ni, ci, ai = int(parts[-3]), int(parts[-2]), int(parts[-1])
    if ai >= len(db_data["apis"]):
        await call.answer("API topilmadi", show_alert=True)
        return
    api = db_data["apis"][ai]
    await call.answer("🔄 Yuklanmoqda...")

    ok, services = await fetch_api_services(api["url"], api["key"])
    if not ok:
        await safe_edit(
            call.message,
            f"❌ Provayderdan xizmatlarni olib bo'lmadi!\nXato: {services}",
            kb([back_btn(f"imp_srv_{ni}_{ci}")]),
        )
        return

    cats = []
    for s in services:
        c = str(s.get("category") or "Boshqa").strip()
        if c not in cats:
            cats.append(c)
    if not cats:
        await safe_edit(call.message, "⚠️ Bu provayderda xizmatlar topilmadi.", kb([back_btn(f"imp_srv_{ni}_{ci}")]))
        return

    _, _, currency = await fetch_api_balance(api["url"], api["key"])
    await state.update_data(
        imp_ni=ni, imp_ci=ci, imp_ai=ai,
        imp_services=services, imp_cats=cats, imp_currency=currency or "USD",
    )

    rows = [[InlineKeyboardButton(text=f"📂 {c}", callback_data=f"imp_cat_{ni}_{ci}_{ai}_{idx}")] for idx, c in enumerate(cats)]
    rows.append(back_btn(f"imp_srv_{ni}_{ci}"))
    await safe_edit(call.message, f"📂 Kategoriyani tanlang\nJami: {len(cats)} ta", kb(rows))


# --- 3) Tanlangan kategoriya ichidagi xizmatlarni sahifalab ko'rsatish
async def show_import_page(call_message, state: FSMContext, ni, ci, ai, cidx, page):
    data = await state.get_data()
    services = data.get("imp_services") or []
    cats = data.get("imp_cats") or []
    currency = data.get("imp_currency") or "USD"

    if ai >= len(db_data["apis"]) or cidx >= len(cats):
        await safe_edit(call_message, "⚠️ Ma'lumot eskirgan, qaytadan boshlang.", kb([back_btn(f"imp_srv_{ni}_{ci}")]))
        return

    cat = cats[cidx]
    items = import_cat_items(services, cat)
    total = len(items)
    if total == 0:
        await safe_edit(call_message, "⚠️ Bu kategoriyada xizmatlar topilmadi.", kb([back_btn(f"imp_api_{ni}_{ci}_{ai}")]))
        return

    pages = max(1, (total + IMPORT_PAGE_SIZE - 1) // IMPORT_PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    chunk = items[page * IMPORT_PAGE_SIZE:(page + 1) * IMPORT_PAGE_SIZE]
    await state.update_data(imp_ni=ni, imp_ci=ci, imp_ai=ai, imp_cidx=cidx, imp_page=page, imp_currency=currency)

    net = get_net(ni)
    cat_local = get_cat(net, ci) if net else None
    existing = set()
    if net and cat_local:
        api = db_data["apis"][ai]
        existing = {it["sid"] for it in get_items(net, cat_local) if it["api_url"] == api["url"]}

    rows = []
    for i, s in enumerate(chunk):
        sid = str(s.get("service"))
        mark = "✅ " if sid in existing else ""
        try:
            price = fmt_money(to_uzs(s.get("rate") or 0, currency))
            price_part = f" — {price} so'm"
        except (TypeError, ValueError):
            price_part = ""
        label = f"{mark}{sid} - {(s.get('name') or '')[:40]}{price_part}"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"imp_one_{ni}_{ci}_{ai}_{cidx}_{page}_{i}")])

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=f"imp_page_{ni}_{ci}_{ai}_{cidx}_{page - 1}"))
    nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="imp_noop"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton(text="▶️", callback_data=f"imp_page_{ni}_{ci}_{ai}_{cidx}_{page + 1}"))
    if len(nav) > 1:
        rows.append(nav)

    rows.append([InlineKeyboardButton(text=f"📥 Shu sahifani yuklash ({len(chunk)} ta)", callback_data=f"imp_pg_{ni}_{ci}_{ai}_{cidx}_{page}")])
    rows.append([InlineKeyboardButton(text=f"📥 Barchasini yuklash ({total} ta)", callback_data=f"imp_all_{ni}_{ci}_{ai}_{cidx}")])
    rows.append(back_btn(f"imp_api_{ni}_{ci}_{ai}"))

    text = f"📋 {cat}\n{total} ta xizmat. Birini tanlang yoki barchasini yuklang:"
    await safe_edit(call_message, text, kb(rows))


@dp.callback_query(F.data.startswith("imp_cat_"))
async def import_pick_category(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    parts = call.data.split("_")
    ni, ci, ai, cidx = int(parts[-4]), int(parts[-3]), int(parts[-2]), int(parts[-1])
    await show_import_page(call.message, state, ni, ci, ai, cidx, 0)
    await call.answer()


@dp.callback_query(F.data.startswith("imp_page_"))
async def import_change_page(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    parts = call.data.split("_")
    ni, ci, ai, cidx, page = int(parts[-5]), int(parts[-4]), int(parts[-3]), int(parts[-2]), int(parts[-1])
    await show_import_page(call.message, state, ni, ci, ai, cidx, page)
    await call.answer()


@dp.callback_query(F.data == "imp_noop")
async def import_noop(call: types.CallbackQuery):
    await call.answer()


# --- 4) Bitta xizmatni qo'shish (ro'yxatdan bosilganda)
@dp.callback_query(F.data.startswith("imp_one_"))
async def import_add_one(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    parts = call.data.split("_")
    ni, ci, ai, cidx, page, i = (int(p) for p in parts[-6:])

    data = await state.get_data()
    services = data.get("imp_services") or []
    cats = data.get("imp_cats") or []
    currency = data.get("imp_currency") or "USD"

    net = get_net(ni)
    cat_local = get_cat(net, ci) if net else None
    if net is None or cat_local is None or ai >= len(db_data["apis"]) or cidx >= len(cats):
        await call.answer("⚠️ Topilmadi, qaytadan boshlang", show_alert=True)
        return

    api = db_data["apis"][ai]
    items = import_cat_items(services, cats[cidx])
    chunk = items[page * IMPORT_PAGE_SIZE:(page + 1) * IMPORT_PAGE_SIZE]
    if i >= len(chunk):
        await call.answer("⚠️ Topilmadi", show_alert=True)
        return

    found = chunk[i]
    lst = db_data["items"].setdefault(item_key(net, cat_local), [])
    item = import_build_item(found, api["url"], currency)
    if any(it["sid"] == item["sid"] and it["api_url"] == api["url"] for it in lst):
        await call.answer("⚠️ Bu xizmat allaqachon qo'shilgan!", show_alert=True)
        return

    lst.append(item)
    save_data(db_data)
    await call.answer(f"✅ {item['name']} qo'shildi!", show_alert=True)
    await show_import_page(call.message, state, ni, ci, ai, cidx, page)


# --- 5) Sahifadagi yoki barcha xizmatlarni birdaniga qo'shish
async def import_bulk_add(call: types.CallbackQuery, state: FSMContext, ni, ci, ai, cidx, page_only):
    data = await state.get_data()
    services = data.get("imp_services") or []
    cats = data.get("imp_cats") or []
    currency = data.get("imp_currency") or "USD"

    net = get_net(ni)
    cat_local = get_cat(net, ci) if net else None
    if net is None or cat_local is None or ai >= len(db_data["apis"]) or cidx >= len(cats):
        await call.answer("⚠️ Topilmadi, qaytadan boshlang", show_alert=True)
        return

    api = db_data["apis"][ai]
    items = import_cat_items(services, cats[cidx])
    if page_only is not None:
        items = items[page_only * IMPORT_PAGE_SIZE:(page_only + 1) * IMPORT_PAGE_SIZE]

    lst = db_data["items"].setdefault(item_key(net, cat_local), [])
    existing = {(it["sid"], it["api_url"]) for it in lst}
    added = skipped = 0
    for found in items:
        item = import_build_item(found, api["url"], currency)
        key = (item["sid"], item["api_url"])
        if key in existing:
            skipped += 1
            continue
        lst.append(item)
        existing.add(key)
        added += 1

    save_data(db_data)
    msg = f"✅ {added} ta xizmat qo'shildi!"
    if skipped:
        msg += f"\n⚠️ {skipped} ta xizmat allaqachon mavjud edi."
    await call.answer(msg, show_alert=True)
    await show_admin_category(call.message, ni, ci)


@dp.callback_query(F.data.startswith("imp_pg_"))
async def import_load_page(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    parts = call.data.split("_")
    ni, ci, ai, cidx, page = (int(p) for p in parts[-5:])
    await import_bulk_add(call, state, ni, ci, ai, cidx, page_only=page)


@dp.callback_query(F.data.startswith("imp_all_"))
async def import_load_all(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    parts = call.data.split("_")
    ni, ci, ai, cidx = (int(p) for p in parts[-4:])
    await import_bulk_add(call, state, ni, ci, ai, cidx, page_only=None)


# ---------------------------------------------------------------- RUN
# ---------------------------------------------------------------- ADMIN: FOYDALANUVCHILAR
@dp.message(StateFilter(AdminState.waiting_for_btn_name))
async def process_button_name(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    d = await state.get_data()
    key = d.get("key")
    if key not in BTN_KEYS:
        await state.clear()
        return
    back = kb([back_btn(f"bt_{key}")])
    orig = message.text or ""
    new = orig.strip()
    if not new:
        await message.answer("❌ Nom bo'sh bo'lmasin:", reply_markup=back)
        return
    if len(new) > 40:
        await message.answer("❌ Nom juda uzun (40 belgigacha):", reply_markup=back)
        return
    if key in MAIN_KEYS:
        others = [k for k in MAIN_KEYS if k != key]
        taken = {btn_text(k) for k in others} | {BTN_DEFAULTS[k] for k in others} | RESERVED_TEXTS
        if new in taken:
            await message.answer("❌ Bu nom band. Boshqa nom yuboring:", reply_markup=back)
            return

    emoji_id = None
    label = None
    for e in (message.entities or []):
        if e.type == "custom_emoji":
            emoji_id = e.custom_emoji_id
            if e.offset == 0:
                # boshidagi premium emoji ikonka bo'ladi, qolgani matn
                rest = orig.encode("utf-16-le")[e.length * 2:].decode("utf-16-le").strip()
                if rest:
                    label = rest
            break

    set_button_name(key, new, emoji_id, label)
    save_data(db_data)
    await state.clear()
    text, markup = button_edit_view(key)
    await message.answer("✅ Tugma nomi yangilandi!\n\n" + text, reply_markup=markup, parse_mode="HTML")


@dp.message(StateFilter(AdminState.waiting_for_info_text))
async def process_info_text(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    d = await state.get_data()
    key = d.get("key")
    if key not in INFO_KEYS:
        await state.clear()
        return
    txt = (message.text or "").strip()
    if not txt:
        await message.answer("❌ Matn bo'sh bo'lmasin:", reply_markup=kb([back_btn(f"bt_{key}")]))
        return
    db_data["ui"]["texts"][key] = txt
    save_data(db_data)
    await state.clear()
    await message.answer("✅ Matn yangilandi!", reply_markup=kb([back_btn(f"bt_{key}")]))


def user_label(uid):
    u = db_data["users"].get(uid, {})
    info = u.get("info", {})
    name = " ".join(x for x in (info.get("first_name"), info.get("last_name")) if x)
    if not name:
        name = f"@{info['username']}" if info.get("username") else "Noma'lum"
    return f"{'🚫 ' if u.get('blocked') else ''}{name} ({uid})"


def user_card(uid):
    u = db_data["users"].get(uid)
    if not u:
        return "⚠️ Foydalanuvchi topilmadi.", kb([back_btn("usr_home")])
    info = u.get("info", {})
    ords = [o for o in db_data["orders"] if str(o.get("user_id")) == uid]
    spent = sum(o.get("price", 0) for o in ords)
    completed = sum(1 for o in ords if order_progress_stage(o) == 2)
    cancelled = sum(1 for o in ords if order_progress_stage(o) == -1)
    ref_count = u.get("referrals", 0)
    ref_bonus = sum(ev.get("bonus", 0) for ev in db_data.get("referral_log", []) if ev.get("referrer") == uid)
    premium = "Ha" if info.get("is_premium") else "Yo'q"
    blocked = u.get("blocked", False)
    username = f"@{info['username']}" if info.get("username") else "—"
    text = (
        "👤 Foydalanuvchi ma'lumotlari\n\n"
        f"🆔 ID: {uid}\n"
        f"👤 Ism: {info.get('first_name') or '—'}\n"
        f"👥 Familiya: {info.get('last_name') or '—'}\n"
        f"🔗 Username: {username}\n"
        f"🌐 Til: {info.get('language_code') or '—'}\n"
        f"💎 Premium: {premium}\n"
        f"📅 Qo'shilgan: {info.get('joined') or '—'}\n\n"
        f"💰 Balans: {fmt_money(u.get('balance', 0))} so'm\n"
        f"💳 Jami to'ldirgan: {fmt_money(u.get('deposited', 0))} so'm\n\n"
        "📊 User statistikasi\n"
        f"🛒 Jami buyurtmalar: {len(ords)} ta\n"
        f"💵 Jami sarf: {fmt_money(spent)} so'm\n"
        f"✅ Bajarilgan buyurtmalar: {completed} ta\n"
        f"❌ Bekor qilinganlar: {cancelled} ta\n"
        f"🤝 Referral natijalari: {ref_count} ta ({fmt_money(ref_bonus)} so'm)\n\n"
        f"📌 Holat: {'🚫 Bloklangan' if blocked else '✅ Faol'}"
    )
    rows = [
        [InlineKeyboardButton(text="➕ Qo'shish", callback_data=f"usr_add_{uid}", style="success"),
         InlineKeyboardButton(text="➖ Ayirish", callback_data=f"usr_sub_{uid}", style="danger")],
        [InlineKeyboardButton(
            text="✅ Blokdan chiqarish" if blocked else "🚫 Bloklash",
            callback_data=f"usr_blk_{uid}",
            style="success" if blocked else "danger")],
        back_btn("usr_home"),
    ]
    return text, kb(rows)


def users_list_markup(uids):
    rows = [[InlineKeyboardButton(text=user_label(uid), callback_data=f"usr_view_{uid}")] for uid in uids]
    rows.append(back_btn("usr_home"))
    return kb(rows)


@dp.callback_query(F.data == "usr_home")
async def users_home_cb(call: types.CallbackQuery, state: FSMContext):
    if is_admin(call.from_user.id):
        await state.clear()
        await safe_edit(call.message, users_stats_text(), users_home_markup())
        await call.answer()


@dp.callback_query(F.data == "usr_last")
async def users_last_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.clear()
    owner = str(OWNER_ID)
    uids = [k for k in db_data["users"].keys() if k != owner][-20:][::-1]
    if not uids:
        await safe_edit(call.message, "⚠️ Foydalanuvchilar mavjud emas!", kb([back_btn("usr_home")]))
    else:
        await safe_edit(call.message, f"📋 Oxirgi {len(uids)} ta foydalanuvchi:", users_list_markup(uids))
    await call.answer()


@dp.callback_query(F.data == "usr_search")
async def users_search_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.set_state(AdminState.waiting_for_user_query)
    await safe_edit(
        call.message,
        "🔍 Foydalanuvchi ID raqami, username yoki ismini kiriting:\n\nMasalan: 8648727479 yoki @username",
        kb([back_btn("usr_home")]),
    )
    await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_user_query))
async def process_user_query(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    q = (message.text or "").strip().lstrip("@").lower()
    if not q:
        return
    owner = str(OWNER_ID)
    found = []
    for uid, u in db_data["users"].items():
        if uid == owner:
            continue
        info = u.get("info", {})
        hay = " ".join(str(x or "") for x in (uid, info.get("first_name"), info.get("last_name"), info.get("username"))).lower()
        if q == uid or q in hay:
            found.append(uid)
    found = found[:20]
    if not found:
        await message.answer("❌ Foydalanuvchi topilmadi.\n\nBoshqa so'z kiriting:", reply_markup=kb([back_btn("usr_home")]))
        return
    await message.answer(f"🔍 Topildi: {len(found)} ta\n\nBoshqa qidirish uchun yana yozing:", reply_markup=users_list_markup(found))


@dp.callback_query(F.data.startswith("usr_view_"))
async def user_view_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    await state.clear()
    uid = call.data.split("_")[2]
    text, markup = user_card(uid)
    await safe_edit(call.message, text, markup)
    await call.answer()


@dp.callback_query(F.data.startswith("usr_add_") | F.data.startswith("usr_sub_"))
async def user_balance_start(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        return
    _, mode, uid = call.data.split("_")
    if uid not in db_data["users"]:
        await call.answer("Foydalanuvchi topilmadi", show_alert=True)
        return
    await state.set_state(AdminState.waiting_for_balance_amount)
    await state.update_data(uid=uid, mode=mode)
    word = "qo'shiladigan" if mode == "add" else "ayiriladigan"
    bal = fmt_money(db_data["users"][uid].get("balance", 0))
    await safe_edit(
        call.message,
        f"💰 {word.capitalize()} summani kiriting (so'mda):\n\n👛 Hozirgi balans: {bal} so'm\n\nMasalan: 10000",
        kb([back_btn(f"usr_view_{uid}")]),
    )
    await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_balance_amount))
async def process_balance_amount(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    d = await state.get_data()
    uid, mode = d["uid"], d["mode"]
    back = kb([back_btn(f"usr_view_{uid}")])
    u = db_data["users"].get(uid)
    if not u:
        await state.clear()
        await message.answer("⚠️ Foydalanuvchi topilmadi.")
        return
    try:
        amount = float((message.text or "").replace(",", ".").replace(" ", ""))
    except ValueError:
        await message.answer("❌ Faqat son kiriting. Masalan: 10000", reply_markup=back)
        return
    if amount <= 0:
        await message.answer("❌ Summa 0 dan katta bo'lishi kerak:", reply_markup=back)
        return

    if mode == "add":
        u["balance"] = u.get("balance", 0) + amount
        u["deposited"] = u.get("deposited", 0) + amount
        note = f"💰 Balansingiz {fmt_money(amount)} so'mga to'ldirildi.\n👛 Jami: {fmt_money(u['balance'])} so'm"
        result = f"✅ {fmt_money(amount)} so'm qo'shildi."
        log_action(message.from_user.id, "➕ Balans qo'shdi", f"Foydalanuvchi {uid} ga {fmt_money(amount)} so'm")
    else:
        if amount > u.get("balance", 0):
            await message.answer(
                f"❌ Balansda yetarli mablag' yo'q!\n👛 Hozirgi balans: {fmt_money(u.get('balance', 0))} so'm\n\nKichikroq summa kiriting:",
                reply_markup=back)
            return
        u["balance"] -= amount
        note = f"➖ Balansingizdan {fmt_money(amount)} so'm ayirildi.\n👛 Jami: {fmt_money(u['balance'])} so'm"
        result = f"✅ {fmt_money(amount)} so'm ayirildi."
        log_action(message.from_user.id, "➖ Balans ayirdi", f"Foydalanuvchi {uid} dan {fmt_money(amount)} so'm")
    save_data(db_data)
    await state.clear()
    await notify_user(int(uid), note)

    text, markup = user_card(uid)
    await message.answer(f"{result}\n\n{text}", reply_markup=markup)


@dp.callback_query(F.data.startswith("usr_blk_"))
async def user_toggle_block(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    uid = call.data.split("_")[2]
    u = db_data["users"].get(uid)
    if not u or uid == str(OWNER_ID):
        await call.answer("Bu foydalanuvchini bloklab bo'lmaydi", show_alert=True)
        return
    u["blocked"] = not u.get("blocked", False)
    log_action(call.from_user.id, "🚫 Foydalanuvchini bloklandi" if u["blocked"] else "✅ Foydalanuvchini blokdan chiqardi", f"Foydalanuvchi {uid}")
    save_data(db_data)
    if not u["blocked"]:
        await notify_user(int(uid), "✅ Siz blokdan chiqarildingiz. Botdan yana foydalanishingiz mumkin.\n\n/start")
    text, markup = user_card(uid)
    await safe_edit(call.message, text, markup)
    await call.answer("🚫 Bloklandi" if u["blocked"] else "✅ Blokdan chiqarildi", show_alert=True)


async def notify_user(uid, text, parse_mode=None, **kw):
    if is_blocked(uid):
        return
    try:
        await bot.send_message(uid, text, parse_mode=parse_mode, **kw)
    except Exception as e:
        print("Foydalanuvchiga xabar yuborilmadi:", uid, e)


def order_head(o):
    return (
        f"🆔 Buyurtma ID: {shown_id(o)}\n"
        f"📦 Xizmat: {o['service']}\n"
        f"🔢 Miqdor: {o['quantity']} ta\n"
        f"🔗 Havola: {o['link']}"
    )


def order_head_html(o):
    return (
        f"🆔 Buyurtma ID: {shown_id(o)}\n"
        f"📦 Xizmat: {escape(str(o.get('service', '')))}\n"
        f"🔢 Miqdor: {o.get('quantity')} ta\n"
        f"🔗 Havola: {escape(str(o.get('link', '')))}"
    )


def parse_dt(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def format_duration(total_seconds):
    """Soniyalarni 'N kun N soat N daqiqa N soniya' ko'rinishiga o'tkazadi (nol qiymatlar tashlab ketiladi)."""
    total_seconds = int(max(total_seconds, 0))
    days, rem = divmod(total_seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days} kun")
    if hours:
        parts.append(f"{hours} soat")
    if minutes:
        parts.append(f"{minutes} daqiqa")
    if secs or not parts:
        parts.append(f"{secs} soniya")
    return " ".join(parts)


def order_duration_line(o, label="Bajarilish vaqti"):
    """Buyurtma yaratilgandan hozirgi (yakunlangan) vaqtgacha o'tgan muddatni iqtibos (blockquote) shaklida qaytaradi."""
    start = parse_dt(o.get("time", ""))
    if not start:
        return ""
    secs = (datetime.now() - start).total_seconds()
    return f"\n\n<blockquote>⏱ {label}: {format_duration(secs)}</blockquote>"


def mark_done(o):
    """Buyurtma «Bajarildi» bo'lgan vaqtni yozib qo'yadi (xizmat kartasidagi o'rtacha vaqt uchun)."""
    o["done_time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")


async def refresh_order(o):
    """Provayderdan buyurtma holatini olib, kerak bo'lsa yakunlaydi. Javob olinsa True qaytaradi."""
    api = find_api_by_url(o.get("api_url", ""))
    if not api:
        return False
    ok, resp = await api_post(api["url"], {
        "key": api["key"],
        "action": "status",
        "order": o["provider_order_id"],
    })
    if not ok or not isinstance(resp, dict) or "status" not in resp:
        return False
    if o.get("final"):  # kutish paytida (masalan admin tomonidan) yakunlab bo'lingan
        return True

    status = str(resp["status"])
    low = status.lower().strip()
    uid = o["user_id"]
    u = get_user(uid)
    head = order_head_html(o)

    if low == "completed":
        o["final"], o["status"] = True, status
        mark_done(o)
        dur = order_duration_line(o, "Bajarilish vaqti")
        save_data(db_data)
        await notify_user(uid, f"✅ Buyurtmangiz bajarildi!\n\n{head}{dur}", parse_mode="HTML")
    elif low in ("canceled", "cancelled", "fail", "failed", "refunded"):
        o["final"], o["status"] = True, status
        u["balance"] += o["price"]
        dur = order_duration_line(o, "Bekor qilinish vaqti")
        save_data(db_data)
        await svc_track(o.get("api_url"), o.get("sid"), uid, "fail",
                        f"Provayder buyurtmani bekor qildi ({status})", date=str(o.get("time") or "")[:10] or None)
        await notify_user(
            uid,
            f"❌ Buyurtmangiz bekor qilindi!\n\n{head}{dur}\n\n"
            f"💰 {fmt_money(o['price'])} so'm balansingizga qaytarildi.\n"
            f"👛 Balans: {fmt_money(u['balance'])} so'm",
            parse_mode="HTML",
        )
    elif low == "partial":
        try:
            remains = float(resp.get("remains", 0) or 0)
        except (TypeError, ValueError):
            remains = 0
        qty = o["quantity"] or 1
        refund = round(o["price"] * min(remains, qty) / qty, 2)
        o["final"], o["status"] = True, status
        u["balance"] += refund
        dur = order_duration_line(o, "Bajarilish vaqti")
        save_data(db_data)
        await notify_user(
            uid,
            f"⚠️ Buyurtmangiz qisman bajarildi!\n\n{head}{dur}\n\n"
            f"📉 Bajarilmagan: {int(remains)} ta\n"
            f"💰 {fmt_money(refund)} so'm balansingizga qaytarildi.\n"
            f"👛 Balans: {fmt_money(u['balance'])} so'm",
            parse_mode="HTML",
        )
    elif o.get("status") != status:
        old_status = o.get("status")
        o["status"] = status
        save_data(db_data)
        if old_status:
            await notify_user(
                uid,
                f"🔔 Buyurtmangiz holati yangilandi!\n\n{head}\n\n"
                f"📊 Buyurtma progressi:\n{order_progress_text(o, status)}\n\n"
                f"📋 Holat: {order_status_text(o, status)}",
                parse_mode="HTML",
            )
    return True


# ---------------------------------------------------------------- ADMIN: BUYURTMALAR
ADM_ORD_PER_PAGE = 10
ADM_FILTER_LABELS = {"act": "⏳ Faol", "done": "✅ Bajarilgan", "can": "⛔ Bekor", "all": "📋 Barchasi"}
ADM_FILTER_TITLES = {"act": "Faol", "done": "Bajarilgan", "can": "Bekor", "all": "Barchasi"}


class AdminOrdState(StatesGroup):
    waiting_for_id = State()


def order_bucket(o):
    st = str(o.get("status") or "").lower().strip()
    if st in ("canceled", "cancelled", "fail", "failed", "refunded"):
        return "can"
    if st in ("completed", "partial"):
        return "done"
    return "act"


def order_icon(o):
    if str(o.get("status") or "").lower().strip() == "partial":
        return "⚠️"
    return {"act": "⏳", "done": "✅", "can": "❌"}[order_bucket(o)]


def get_order_by_id(oid):
    try:
        oid = int(oid)
    except (TypeError, ValueError):
        return None
    for o in db_data["orders"]:
        if o.get("id") == oid:
            return o
    return None


def admin_orders_view(f, page):
    orders = db_data["orders"]
    counts = {"act": 0, "done": 0, "can": 0}
    for o in orders:
        counts[order_bucket(o)] += 1
    lst = [o for o in reversed(orders) if f == "all" or order_bucket(o) == f]
    pages = max(1, (len(lst) + ADM_ORD_PER_PAGE - 1) // ADM_ORD_PER_PAGE)
    page = min(max(page, 1), pages)
    chunk = lst[(page - 1) * ADM_ORD_PER_PAGE: page * ADM_ORD_PER_PAGE]

    text = (
        "🛍 <b>SMM buyurtmalari</b>\n\n"
        f"📦 Jami: <b>{len(orders)} ta</b>\n"
        f"⏳ Faol: <b>{counts['act']} ta</b>\n"
        f"✅ Bajarilgan: <b>{counts['done']} ta</b>\n"
        f"⛔ Bekor: <b>{counts['can']} ta</b>\n\n"
        f"🔎 Ko'rsatilmoqda: <b>{ADM_FILTER_TITLES[f]}</b> ({len(lst)} ta)"
    )
    if not chunk:
        text += "\n\n⚠️ Bu bo'limda buyurtmalar yo'q."

    fbtns = []
    for key in ("act", "done", "can", "all"):
        label = ADM_FILTER_LABELS[key]
        if key == f:
            label = ("☑️ " if key == "done" else "✅ ") + label
        fbtns.append(InlineKeyboardButton(text=label, callback_data=f"aord_l_{key}_1"))
    rows = grid(fbtns, 2)
    rows += grid([
        InlineKeyboardButton(text=f"#{o['id']} {order_icon(o)}", callback_data=f"aord_v_{o['id']}_{f}_{page}")
        for o in chunk
    ], 2)

    nav = []
    if page > 1:
        nav.append(InlineKeyboardButton(text="⬅️ Oldingi", callback_data=f"aord_l_{f}_{page - 1}"))
    nav.append(InlineKeyboardButton(text=f"{page}/{pages}", callback_data="aord_noop"))
    if page < pages:
        nav.append(InlineKeyboardButton(text="Keyingi ➡️", callback_data=f"aord_l_{f}_{page + 1}"))
    rows.append(nav)
    rows.append([InlineKeyboardButton(text="🔍 ID bo'yicha qidirish", callback_data="aord_search")])
    rows.append([
        InlineKeyboardButton(text="🔄 Pending→Done", callback_data="aord_b_pend"),
        InlineKeyboardButton(text="🔄 Processing→Done", callback_data="aord_b_proc"),
    ])
    rows.append(back_btn("aord_close"))
    return text, kb(rows)


def admin_order_card(o, f, page):
    u = db_data["users"].get(str(o.get("user_id")), {})
    info = u.get("info", {})
    name = " ".join(x for x in (info.get("first_name"), info.get("last_name")) if x) or "—"
    username = f"@{info['username']}" if info.get("username") else "—"
    api = find_api_by_url(o.get("api_url", ""))
    try:
        dt = datetime.strptime(o["time"], "%Y-%m-%d %H:%M:%S").strftime("%d.%m.%Y %H:%M")
    except Exception:
        dt = "—"
    try:
        price = f"{float(o.get('price', 0)):.2f}"
    except (TypeError, ValueError):
        price = "0.00"
    text = (
        f"🛒 <b>Buyurtma #{o['id']}</b>\n\n"
        f"🌐 Provayder: {escape(api_title(api)) if api else '—'}\n"
        f"🆔 Provayderdagi ID: <code>{escape(str(o.get('provider_order_id')))}</code>\n"
        f"👤 Foydalanuvchi: {escape(name)} ({escape(username)})\n"
        f"🆔 Telegram ID: <code>{o.get('user_id')}</code>\n"
        f"📅 Sana: {dt}\n"
        f"📋 Xizmat: {escape(str(o.get('service', '—')))}\n"
        f"🔗 Havola: {escape(str(o.get('link', '—')))}\n"
        f"🔢 Miqdor: {o.get('quantity')} ta\n"
        f"💰 Narx: {price} so'm\n"
        f"📊 Holat: {order_status_text(o)}"
    )
    tail = f"{o['id']}_{f}_{page}"
    rows = []
    if not o.get("final"):
        rows.append([
            InlineKeyboardButton(text="✅ Bajarildi", callback_data=f"aord_a_done_{tail}", style="success"),
            InlineKeyboardButton(text="⛔ Bekor + pul qaytarish", callback_data=f"aord_c_{tail}", style="danger"),
        ])
    rows.append([InlineKeyboardButton(text="🔄 Provayderdan yangilash", callback_data=f"aord_a_sync_{tail}")])
    rows.append([InlineKeyboardButton(text="👤 Foydalanuvchi", callback_data=f"usr_view_{o.get('user_id')}")])
    rows.append(back_btn(f"aord_l_{f}_{page}"))
    return text, kb(rows)


@dp.message(lambda m: bool(m.text) and is_admin_btn(m.text, "adm_orders"))
async def admin_orders_entry(message: types.Message, state: FSMContext):
    await state.clear()
    if not has_perm(message.from_user.id, "adm_orders"):
        return
    text, markup = admin_orders_view("all", 1)
    await message.answer(text, reply_markup=markup, parse_mode="HTML")


@dp.callback_query(F.data.regexp(r"^aord_l_(all|act|done|can)_\d+$"))
async def admin_orders_list_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    await state.clear()
    _, _, f, p = call.data.split("_")
    text, markup = admin_orders_view(f, int(p))
    await safe_edit(call.message, text, markup, parse_mode="HTML")
    await call.answer()


@dp.callback_query(F.data == "aord_noop")
async def admin_orders_noop_cb(call: types.CallbackQuery):
    await call.answer()


@dp.callback_query(F.data == "aord_close")
async def admin_orders_close_cb(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    if is_admin(call.from_user.id):
        try:
            await call.message.delete()
        except Exception:
            pass
    await call.answer()


@dp.callback_query(F.data.regexp(r"^aord_v_\d+_(all|act|done|can)_\d+$"))
async def admin_order_view_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    await state.clear()
    _, _, oid, f, p = call.data.split("_")
    o = get_order_by_id(oid)
    if not o:
        await call.answer("⚠️ Buyurtma topilmadi", show_alert=True)
        return
    text, markup = admin_order_card(o, f, int(p))
    await safe_edit(call.message, text, markup, parse_mode="HTML", **NO_PREVIEW)
    await call.answer()


@dp.callback_query(F.data.regexp(r"^aord_c_\d+_(all|act|done|can)_\d+$"))
async def admin_order_cancel_ask_cb(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    _, _, oid, f, p = call.data.split("_")
    o = get_order_by_id(oid)
    if not o or o.get("final"):
        await call.answer("ℹ️ Bu buyurtma allaqachon yakunlangan", show_alert=True)
        return
    tail = f"{oid}_{f}_{p}"
    await safe_edit(
        call.message,
        f"⚠️ #{oid} buyurtma bekor qilinadi va {fmt_money(o.get('price', 0))} so'm foydalanuvchi balansiga qaytariladi.\n\n"
        "Diqqat: bu faqat botda bekor qiladi. Provayderdagi buyurtma to'xtatilmaydi.\n\nDavom etasizmi?",
        kb([[
            InlineKeyboardButton(text="✅ Ha, qaytarilsin", callback_data=f"aord_a_cancel_{tail}", style="danger"),
            InlineKeyboardButton(text="◀ Yo'q", callback_data=f"aord_v_{tail}"),
        ]]),
    )
    await call.answer()


@dp.callback_query(F.data.regexp(r"^aord_a_(done|sync|cancel)_\d+_(all|act|done|can)_\d+$"))
async def admin_order_action_cb(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    _, _, act, oid, f, p = call.data.split("_")
    o = get_order_by_id(oid)
    if not o:
        await call.answer("⚠️ Buyurtma topilmadi", show_alert=True)
        return

    toast, alert = None, False
    if act == "sync":
        try:
            got = await refresh_order(o)
        except Exception as e:
            print("Buyurtmani yangilashda xato:", e)
            got = False
        toast = "🔄 Yangilandi" if got else "⚠️ Provayderdan javob olinmadi"
    elif o.get("final"):
        toast, alert = "ℹ️ Bu buyurtma allaqachon yakunlangan", True
    elif act == "done":
        o["status"], o["final"] = "Completed", True
        mark_done(o)
        dur = order_duration_line(o, "Bajarilish vaqti")
        save_data(db_data)
        toast = "✅ Bajarildi deb belgilandi"
        await notify_user(o["user_id"], f"✅ Buyurtmangiz bajarildi!\n\n{order_head_html(o)}{dur}", parse_mode="HTML")
    else:  # cancel
        u = get_user(o["user_id"])
        u["balance"] = u.get("balance", 0) + o.get("price", 0)
        o["status"], o["final"] = "Canceled", True
        dur = order_duration_line(o, "Bekor qilinish vaqti")
        save_data(db_data)
        toast = "❌ Bekor qilindi, pul qaytarildi"
        await notify_user(
            o["user_id"],
            f"❌ Buyurtmangiz bekor qilindi!\n\n{order_head_html(o)}{dur}\n\n"
            f"💰 {fmt_money(o.get('price', 0))} so'm balansingizga qaytarildi.\n"
            f"👛 Balans: {fmt_money(u['balance'])} so'm",
            parse_mode="HTML",
        )

    text, markup = admin_order_card(o, f, int(p))
    await safe_edit(call.message, text, markup, parse_mode="HTML", **NO_PREVIEW)
    await call.answer(toast, show_alert=alert)


def bulk_orders(kind):
    names = ("pending",) if kind == "pend" else ("processing", "in progress")
    return [o for o in db_data["orders"]
            if not o.get("final") and str(o.get("status") or "").lower().strip() in names]


@dp.callback_query(F.data.regexp(r"^aord_b_(pend|proc)$"))
async def admin_orders_bulk_ask_cb(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    kind = call.data.rsplit("_", 1)[1]
    n = len(bulk_orders(kind))
    if not n:
        await call.answer("ℹ️ Bunday buyurtmalar yo'q", show_alert=True)
        return
    name = "Pending" if kind == "pend" else "Processing"
    await safe_edit(
        call.message,
        f"⚠️ {n} ta «{name}» buyurtma «Bajarildi» deb belgilanadi va foydalanuvchilarga xabar yuboriladi.\n\n"
        "Diqqat: pul qaytarilmaydi va provayderdagi holat tekshirilmaydi.\n\nDavom etasizmi?",
        kb([[
            InlineKeyboardButton(text="✅ Ha, belgilansin", callback_data=f"aord_bgo_{kind}", style="success"),
            InlineKeyboardButton(text="◀ Yo'q", callback_data="aord_l_all_1"),
        ]]),
    )
    await call.answer()


@dp.callback_query(F.data.regexp(r"^aord_bgo_(pend|proc)$"))
async def admin_orders_bulk_go_cb(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    targets = bulk_orders(call.data.rsplit("_", 1)[1])
    for o in targets:
        o["status"], o["final"] = "Completed", True
        mark_done(o)
    save_data(db_data)
    await call.answer(f"✅ {len(targets)} ta buyurtma belgilandi")
    for o in targets:
        await notify_user(o["user_id"], f"✅ Buyurtmangiz bajarildi!\n\n{order_head_html(o)}{order_duration_line(o, 'Bajarilish vaqti')}", parse_mode="HTML")
        await asyncio.sleep(0.05)
    text, markup = admin_orders_view("all", 1)
    await safe_edit(call.message, f"✅ {len(targets)} ta buyurtma «Bajarildi» deb belgilandi.\n\n" + text, markup, parse_mode="HTML")


@dp.callback_query(F.data == "aord_search")
async def admin_order_search_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    await state.set_state(AdminOrdState.waiting_for_id)
    await safe_edit(call.message, "🔍 Buyurtma ID raqamini kiriting:\n\nMasalan: 21", kb([back_btn("aord_l_all_1")]))
    await call.answer()


@dp.message(StateFilter(AdminOrdState.waiting_for_id))
async def admin_order_search_msg(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    raw = (message.text or "").strip().lstrip("#")
    back = kb([back_btn("aord_l_all_1")])
    if not raw.isdigit():
        await message.answer("❌ Faqat son kiriting. Masalan: 21", reply_markup=back)
        return
    o = get_order_by_id(raw)
    if not o:
        await message.answer(f"❌ #{raw} raqamli buyurtma topilmadi.\n\nBoshqa ID kiriting:", reply_markup=back)
        return
    await state.clear()
    text, markup = admin_order_card(o, "all", 1)
    await message.answer(text, reply_markup=markup, parse_mode="HTML", **NO_PREVIEW)


# ---------------------------------------------------------------- ADMIN: OMMAVIY XABAR
class BroadcastState(StatesGroup):
    waiting_for_message = State()


BC_BAR_LEN = 14
_bc_job = None  # bir vaqtda bitta ommaviy xabar (xotirada saqlanadi)


def bc_targets():
    owner = str(OWNER_ID)
    return [int(k) for k, u in db_data["users"].items() if k != owner and not u.get("blocked")]


def bc_kind_label(kind, short=False):
    if kind == "forward":
        return "↪️ Forward" if short else "↪️ Forward xabar"
    return "💬 Oddiy" if short else "💬 Oddiy xabar"


def bc_active():
    return _bc_job is not None and _bc_job["status"] in ("running", "paused")


def bc_type_screen():
    text = (
        "📨 <b>Ommaviy xabar yuborish</b>\n\n"
        f"👥 Foydalanuvchilar: <b>{len(bc_targets())} ta</b>\n\n"
        "📌 <b>Xabar turini tanlang:</b>\n\n"
        "<blockquote>💬 <b>Oddiy</b> — xabar botdan kelgandek (manba ko'rinmaydi).\n"
        "↪️ <b>Forward</b> — kim yuborgani ko'rinadi.</blockquote>"
    )
    markup = kb([
        [InlineKeyboardButton(text="💬 Oddiy xabar", callback_data="bc_t_copy")],
        [InlineKeyboardButton(text="↪️ Forward xabar", callback_data="bc_t_forward")],
        [InlineKeyboardButton(text="❌ Bekor", callback_data="bc_cancel", **sk("danger"))],
    ])
    return text, markup


def bc_status_text(job):
    total = len(job["targets"])
    done = job["sent"] + job["failed"]
    pct = 100.0 if total == 0 else done / total * 100
    filled = min(BC_BAR_LEN, int(pct / 100 * BC_BAR_LEN))
    bar = "▬" * filled + "▭" * (BC_BAR_LEN - filled)
    pct_txt = "100%" if pct >= 100 else f"{pct:.1f}%"
    state = {
        "running": "🟢 Yuborilmoqda",
        "paused": "⏸ Pauza",
        "done": "✅ Yakunlandi",
        "stopped": "🛑 To'xtatildi",
    }[job["status"]]
    live = job["status"] in ("running", "paused")
    lines = ["📨 <b>Ommaviy xabar</b>\n"]
    if live:
        lines.append(f"📌 <b>Turi:</b> {bc_kind_label(job['kind'])}")
    lines += [
        f"⚙️ <b>Holat:</b> {state}",
        f"✅ <b>Yuborildi:</b> {job['sent']} / {total} ta",
        f"❌ <b>Yuborilmadi:</b> {job['failed']} ta",
        f"⏳ <b>Jarayon:</b> {bar} {pct_txt}",
    ]
    if live:
        lines.append(f"\n🕒 {job['started']}")
    return "\n".join(lines)


def bc_status_markup(job):
    if job["status"] in ("done", "stopped"):
        return kb([[InlineKeyboardButton(text="🆕 Yangi xabar", callback_data="bc_new")]])
    mid = (InlineKeyboardButton(text="▶️ Davom ettirish", callback_data="bc_resume")
           if job["status"] == "paused"
           else InlineKeyboardButton(text="⏸ Pauza", callback_data="bc_pause"))
    return kb([
        [InlineKeyboardButton(text="🔄 Yangilash", callback_data="bc_refresh")],
        [mid],
        [InlineKeyboardButton(text="🗑 To'xtatish", callback_data="bc_stop")],
    ])


async def bc_edit_status(job):
    try:
        await bot.edit_message_text(
            bc_status_text(job),
            chat_id=job["chat_id"],
            message_id=job["message_id"],
            reply_markup=bc_status_markup(job),
            parse_mode="HTML",
        )
    except Exception:
        pass  # "message is not modified" va shunga o'xshash xatolar


async def bc_send_one(job, uid):
    for attempt in range(2):
        try:
            if job["kind"] == "forward":
                await bot.forward_message(uid, job["from_chat"], job["msg_id"])
            else:
                await bot.copy_message(uid, job["from_chat"], job["msg_id"])
            return True
        except Exception as e:
            wait = getattr(e, "retry_after", None)
            if wait and attempt == 0:  # Telegram "biroz kuting" desa, kutib qayta urinamiz
                await asyncio.sleep(wait + 1)
                continue
            return False
    return False


async def run_broadcast(job):
    loop = asyncio.get_running_loop()
    last_edit = 0.0
    try:
        while job["pos"] < len(job["targets"]):
            if job["status"] == "stopped":
                break
            if job["status"] == "paused":
                await asyncio.sleep(1)
                continue
            uid = job["targets"][job["pos"]]
            if await bc_send_one(job, uid):
                job["sent"] += 1
            else:
                job["failed"] += 1
            job["pos"] += 1
            if loop.time() - last_edit >= 3:
                last_edit = loop.time()
                await bc_edit_status(job)
            await asyncio.sleep(0.05)
        if job["status"] != "stopped":
            job["status"] = "done"
    except Exception as e:
        print("Ommaviy xabarda xato:", e)
        job["status"] = "stopped"
    finally:
        await bc_edit_status(job)


async def bc_show_start(target, edit=False):
    """Boshlang'ich oyna: yuborilayotgan xabar bo'lsa uning holati, bo'lmasa tur tanlash."""
    if bc_active():
        job = _bc_job
        text, markup = bc_status_text(job), bc_status_markup(job)
    else:
        job = None
        text, markup = bc_type_screen()
    if edit:
        await safe_edit(target, text, markup, parse_mode="HTML")
        msg = target
    else:
        msg = await target.answer(text, reply_markup=markup, parse_mode="HTML")
    if job:
        job["chat_id"], job["message_id"] = msg.chat.id, msg.message_id


@dp.message(lambda m: bool(m.text) and is_admin_btn(m.text, "adm_broadcast"))
async def bc_entry(message: types.Message, state: FSMContext):
    await state.clear()
    if not has_perm(message.from_user.id, "adm_broadcast"):
        return
    await bc_show_start(message)


@dp.callback_query(F.data == "bc_new")
async def bc_new_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    await state.clear()
    await bc_show_start(call.message, edit=True)
    await call.answer()


@dp.callback_query(F.data == "bc_cancel")
async def bc_cancel_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    await state.clear()
    await safe_edit(call.message, "❌ Bekor qilindi.")
    await call.answer()


@dp.callback_query(F.data.regexp(r"^bc_t_(copy|forward)$"))
async def bc_type_cb(call: types.CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    if bc_active():
        await call.answer("⏳ Hozir boshqa xabar yuborilmoqda", show_alert=True)
        return
    kind = call.data.rsplit("_", 1)[1]
    await state.set_state(BroadcastState.waiting_for_message)
    await state.update_data(kind=kind)
    await safe_edit(
        call.message,
        "✍️ <b>Yubormoqchi bo'lgan xabaringizni yuboring</b>\n\n"
        "<i>Matn, rasm, video, tugma — istalgan xabar. Premium emoji va HTML saqlanadi.</i>",
        kb([[InlineKeyboardButton(text="❌ Bekor", callback_data="bc_cancel", **sk("danger"))]]),
        parse_mode="HTML",
    )
    await call.answer()


@dp.message(StateFilter(BroadcastState.waiting_for_message))
async def bc_message_received(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    d = await state.get_data()
    kind = d.get("kind", "copy")
    total = len(bc_targets())
    if not total:
        await state.clear()
        await message.answer("⚠️ Yuboriladigan foydalanuvchilar yo'q.")
        return
    # ko'rib chiqish uchun xabarning nusxasini adminning o'ziga yuboramiz
    try:
        if kind == "forward":
            await bot.forward_message(message.chat.id, message.chat.id, message.message_id)
        else:
            await bot.copy_message(message.chat.id, message.chat.id, message.message_id)
    except Exception as e:
        await message.answer(f"❌ Bu xabarni yuborib bo'lmaydi: {e}\n\nBoshqa xabar yuboring:")
        return
    await state.update_data(from_chat=message.chat.id, msg_id=message.message_id)
    await message.answer(
        "📨 <b>Yuborilsinmi?</b>\n\n"
        f"📌 Turi: {bc_kind_label(kind, short=True).split(' ')[0]} <b>{bc_kind_label(kind, short=True).split(' ', 1)[1]}</b>\n"
        f"👥 Jami: <b>{total} ta</b> foydalanuvchi",
        reply_markup=kb([[
            InlineKeyboardButton(text="✅ Ha, yuborish", callback_data="bc_go"),
            InlineKeyboardButton(text="❌ Bekor", callback_data="bc_cancel", **sk("danger")),
        ]]),
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "bc_go")
async def bc_go_cb(call: types.CallbackQuery, state: FSMContext):
    global _bc_job
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    if bc_active():
        await call.answer("⏳ Hozir boshqa xabar yuborilmoqda", show_alert=True)
        return
    d = await state.get_data()
    if "msg_id" not in d:
        await call.answer("⚠️ Xabar topilmadi, qaytadan boshlang", show_alert=True)
        return
    await state.clear()
    targets = bc_targets()
    job = {
        "kind": d.get("kind", "copy"),
        "from_chat": d["from_chat"],
        "msg_id": d["msg_id"],
        "targets": targets,
        "pos": 0,
        "sent": 0,
        "failed": 0,
        "status": "running",
        "started": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "chat_id": call.message.chat.id,
        "message_id": call.message.message_id,
    }
    _bc_job = job
    await safe_edit(call.message, bc_status_text(job), bc_status_markup(job), parse_mode="HTML")
    job["task"] = asyncio.create_task(run_broadcast(job))
    await call.answer("🚀 Yuborish boshlandi")


@dp.callback_query(F.data == "bc_refresh")
async def bc_refresh_cb(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    job = _bc_job
    if not job:
        await call.answer("ℹ️ Ma'lumot topilmadi", show_alert=True)
        return
    job["chat_id"], job["message_id"] = call.message.chat.id, call.message.message_id
    await safe_edit(call.message, bc_status_text(job), bc_status_markup(job), parse_mode="HTML")
    await call.answer("🔄 Yangilandi")


@dp.callback_query(F.data.regexp(r"^bc_(pause|resume|stop)$"))
async def bc_control_cb(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    job = _bc_job
    if not job or job["status"] not in ("running", "paused"):
        await call.answer("ℹ️ Yuborish allaqachon yakunlangan", show_alert=True)
        return
    act = call.data.rsplit("_", 1)[1]
    job["status"] = {"pause": "paused", "resume": "running", "stop": "stopped"}[act]
    job["chat_id"], job["message_id"] = call.message.chat.id, call.message.message_id
    await safe_edit(call.message, bc_status_text(job), bc_status_markup(job), parse_mode="HTML")
    await call.answer({"pause": "⏸ Pauza qilindi", "resume": "▶️ Davom etmoqda", "stop": "🛑 To'xtatildi"}[act])


# ---------------------------------------------------------------- ADMIN: STATISTIKA
STATS_PERIODS = {"today": "📅 Bugun", "week": "🗓 7 kun", "month": "🗓 30 kun", "all": "♾ Hammasi"}
STATS_TOP_N = 5


def _stats_parse_dt(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def _stats_cutoff(period):
    now = datetime.now()
    if period == "today":
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "week":
        return now - timedelta(days=7)
    if period == "month":
        return now - timedelta(days=30)
    return None  # "all" — cheklovsiz


def _stats_in_period(dt_str, cutoff):
    if cutoff is None:
        return True
    dt = _stats_parse_dt(dt_str)
    return dt is not None and dt >= cutoff


def _stats_item_by_sid(sid):
    if sid is None:
        return None
    for lst in db_data["items"].values():
        for it in lst:
            if it.get("sid") == sid:
                return it
    return None


def order_cost(o):
    """Buyurtmaning taxminiy tannarxi (sof foyda hisobi uchun).
    Xizmat hali bazada bo'lsa — uning joriy base_rate'idan aniq hisoblanadi.
    Xizmat o'chirilgan bo'lsa — joriy ustama foizi/qo'shimchasi asosida orqaga hisoblanadi (taxminiy)."""
    qty = o.get("quantity", 0) or 0
    try:
        price = float(o.get("price", 0) or 0)
    except (TypeError, ValueError):
        price = 0.0
    it = _stats_item_by_sid(o.get("sid"))
    if it and it.get("base_rate") is not None:
        try:
            return round(float(it["base_rate"]) / 1000 * qty, 2)
        except (TypeError, ValueError):
            pass
    st = db_data.get("settings", {}) or {}
    try:
        pct = float(st.get("markup_percent", 0) or 0)
        fixed = float(st.get("markup_fixed", 0) or 0)
    except (TypeError, ValueError):
        pct = fixed = 0.0
    denom = 1 + pct / 100
    if denom <= 0:
        return price
    try:
        base_total = (price - fixed * qty / 1000) / denom
    except ZeroDivisionError:
        base_total = price
    return round(max(base_total, 0.0), 2)


def compute_stats(period):
    cutoff = _stats_cutoff(period)

    orders_p = [o for o in db_data["orders"] if _stats_in_period(o.get("time", ""), cutoff)]
    done = [o for o in orders_p if order_bucket(o) == "done"]
    active = [o for o in orders_p if order_bucket(o) == "act"]
    canceled = [o for o in orders_p if order_bucket(o) == "can"]
    revenue = sum(float(o.get("price", 0) or 0) for o in done)
    cost = sum(order_cost(o) for o in done)
    profit = round(revenue - cost, 2)

    users = db_data["users"]
    new_users = [u for u in users.values() if _stats_in_period((u.get("info") or {}).get("joined", ""), cutoff)]

    deps_p = [d for d in db_data["deposits"] if _stats_in_period(d.get("date", ""), cutoff)]
    deps_approved = [d for d in deps_p if d.get("status") == "approved"]
    deps_pending_total = [d for d in db_data["deposits"] if d.get("status") == "pending"]  # doim joriy, davrdan qat'i nazar
    deposit_sum = sum(float(d.get("amount", 0) or 0) for d in deps_approved)

    top_services = {}
    for o in done:
        name = o.get("service") or "—"
        s = top_services.setdefault(name, {"count": 0, "revenue": 0.0})
        s["count"] += 1
        s["revenue"] += float(o.get("price", 0) or 0)
    top_services_list = sorted(top_services.items(), key=lambda kv: kv[1]["revenue"], reverse=True)[:STATS_TOP_N]

    top_clients = {}
    for o in done:
        uid = o.get("user_id")
        c = top_clients.setdefault(uid, {"count": 0, "spent": 0.0})
        c["count"] += 1
        c["spent"] += float(o.get("price", 0) or 0)
    top_clients_list = sorted(top_clients.items(), key=lambda kv: kv[1]["spent"], reverse=True)[:STATS_TOP_N]

    return {
        "orders_total": len(orders_p), "orders_done": len(done), "orders_active": len(active),
        "orders_canceled": len(canceled), "revenue": revenue, "profit": profit,
        "users_total": len(users), "users_new": len(new_users),
        "deposit_sum": deposit_sum, "deposits_approved": len(deps_approved),
        "deposits_pending": len(deps_pending_total),
        "top_services": top_services_list, "top_clients": top_clients_list,
    }


def stats_client_label(uid):
    u = db_data["users"].get(str(uid), {})
    info = u.get("info", {}) or {}
    name = " ".join(x for x in (info.get("first_name"), info.get("last_name")) if x) or "—"
    return f"{escape(name)} (<code>{uid}</code>)"


# ------------------------------------------------------- KUNLIK HISOBOT (CSV) VA DAROMAD GRAFIGI
def daily_stats_range(period):
    """Berilgan davr uchun har bir kun sanasini (eskidan yangiga) ro'yxat qilib qaytaradi."""
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "today":
        days = 1
    elif period == "week":
        days = 7
    elif period == "month":
        days = 30
    else:  # "all" — birinchi buyurtma/foydalanuvchi sanasidan boshlab, lekin ko'pi bilan 180 kun
        oldest = None
        for src, field in ((db_data["orders"], "time"),):
            for o in src:
                dt = _stats_parse_dt(o.get(field, ""))
                if dt and (oldest is None or dt < oldest):
                    oldest = dt
        if oldest is None:
            days = 30
        else:
            oldest_day = oldest.replace(hour=0, minute=0, second=0, microsecond=0)
            days = min(180, max(1, (today - oldest_day).days + 1))
    return [today - timedelta(days=i) for i in range(days - 1, -1, -1)]


def daily_stats_rows(period):
    """Har bir kun uchun: buyurtmalar, tushum, sof foyda, yangi foydalanuvchi, depozit summasi."""
    dates = daily_stats_range(period)
    orders_dt = [(o, _stats_parse_dt(o.get("time", ""))) for o in db_data["orders"]]
    users_dt = [(u, _stats_parse_dt((u.get("info") or {}).get("joined", ""))) for u in db_data["users"].values()]
    deps_dt = [(d, _stats_parse_dt(d.get("date", ""))) for d in db_data["deposits"] if d.get("status") == "approved"]
    rows = []
    for day in dates:
        day_end = day + timedelta(days=1)
        day_orders = [o for o, dt in orders_dt if dt and day <= dt < day_end]
        done = [o for o in day_orders if order_bucket(o) == "done"]
        revenue = sum(float(o.get("price", 0) or 0) for o in done)
        cost = sum(order_cost(o) for o in done)
        profit = round(revenue - cost, 2)
        new_users = [u for u, dt in users_dt if dt and day <= dt < day_end]
        day_deps = [d for d, dt in deps_dt if dt and day <= dt < day_end]
        deposit_sum = sum(float(d.get("amount", 0) or 0) for d in day_deps)
        rows.append({
            "date": day.strftime("%Y-%m-%d"),
            "orders": len(day_orders),
            "done": len(done),
            "revenue": revenue,
            "profit": profit,
            "new_users": len(new_users),
            "deposit_sum": deposit_sum,
        })
    return rows


def build_stats_csv(period):
    """Kunlik hisobotni Excel'da to'g'ri ochiladigan CSV (UTF-8 BOM) ko'rinishida hosil qiladi."""
    rows = daily_stats_rows(period)
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf)
    writer.writerow(["Sana", "Buyurtmalar (jami)", "Bajarilgan", "Tushum (so'm)", "Sof foyda (so'm)", "Yangi foydalanuvchi", "Depozit (so'm)"])
    for r in rows:
        writer.writerow([r["date"], r["orders"], r["done"], f"{r['revenue']:.0f}", f"{r['profit']:.0f}", r["new_users"], f"{r['deposit_sum']:.0f}"])
    if rows:
        writer.writerow([])
        writer.writerow([
            "JAMI",
            sum(r["orders"] for r in rows),
            sum(r["done"] for r in rows),
            f"{sum(r['revenue'] for r in rows):.0f}",
            f"{sum(r['profit'] for r in rows):.0f}",
            sum(r["new_users"] for r in rows),
            f"{sum(r['deposit_sum'] for r in rows):.0f}",
        ])
    return buf.getvalue().encode("utf-8")


async def render_line_chart(labels, values, title):
    """QuickChart.io (bepul, kalitsiz xizmat) orqali kunlik daromad grafigini PNG rasm sifatida hosil qiladi.
    Internetga ulanib bo'lmasa yoki xizmat javob bermasa — None qaytaradi."""
    config = {
        "type": "line",
        "data": {
            "labels": labels,
            "datasets": [{
                "label": title,
                "data": values,
                "fill": True,
                "borderColor": "#2f7bff",
                "backgroundColor": "rgba(47,123,255,0.15)",
                "tension": 0.3,
                "pointRadius": 2,
            }],
        },
        "options": {
            "plugins": {"legend": {"display": False}, "title": {"display": True, "text": title}},
        },
    }
    payload = {"chart": config, "width": 800, "height": 400, "backgroundColor": "white", "format": "png"}
    try:
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post("https://quickchart.io/chart", json=payload) as resp:
                if resp.status != 200:
                    return None
                return await resp.read()
    except Exception as e:
        print("Grafik yaratishda xato:", e)
        return None


def stats_text(period):
    s = compute_stats(period)
    lines = [f"📊 <b>Statistika</b> — {STATS_PERIODS[period]}\n"]

    lines.append("📦 <b>Buyurtmalar</b>")
    lines.append(f"• Jami: <b>{s['orders_total']} ta</b>")
    lines.append(f"• ✅ Bajarilgan: <b>{s['orders_done']} ta</b>")
    lines.append(f"• ⏳ Faol: <b>{s['orders_active']} ta</b>")
    lines.append(f"• ❌ Bekor: <b>{s['orders_canceled']} ta</b>\n")

    lines.append("💰 <b>Savdo</b>")
    lines.append(f"• Tushum: <b>{fmt_money(s['revenue'])} so'm</b>")
    lines.append(f"• Sof foyda (taxminiy): <b>{fmt_money(s['profit'])} so'm</b>\n")

    lines.append("👥 <b>Foydalanuvchilar</b>")
    lines.append(f"• Jami: <b>{s['users_total']} ta</b>")
    lines.append(f"• Yangi qo'shilgan: <b>{s['users_new']} ta</b>\n")

    lines.append("💳 <b>Depozitlar</b>")
    lines.append(f"• Tasdiqlangan: <b>{fmt_money(s['deposit_sum'])} so'm</b> ({s['deposits_approved']} ta)")
    lines.append(f"• ⏳ Kutilmoqda (joriy): <b>{s['deposits_pending']} ta</b>\n")

    if s["top_services"]:
        lines.append("🏆 <b>Eng ko'p sotilgan xizmatlar</b>")
        for i, (name, d) in enumerate(s["top_services"], 1):
            lines.append(f"{i}. {escape(name)} — {d['count']} ta buyurtma, {fmt_money(d['revenue'])} so'm")
        lines.append("")

    if s["top_clients"]:
        lines.append("🥇 <b>Eng faol mijozlar</b>")
        for i, (uid, d) in enumerate(s["top_clients"], 1):
            lines.append(f"{i}. {stats_client_label(uid)} — {d['count']} ta buyurtma, {fmt_money(d['spent'])} so'm")
        lines.append("")

    lines.append("<i>ℹ️ Sof foyda xizmat o'chirilgan holatlarda joriy ustama sozlamalari asosida taxminiy hisoblanadi.</i>")
    return "\n".join(lines)


def stats_markup(period):
    rows = grid([
        InlineKeyboardButton(
            text=("☑️ " if key == period else "") + label,
            callback_data=f"ast_p_{key}",
        )
        for key, label in STATS_PERIODS.items()
    ], 2)
    rows.append([InlineKeyboardButton(text="🔄 Yangilash", callback_data=f"ast_p_{period}")])
    rows.append([
        InlineKeyboardButton(text="📥 Excel/CSV", callback_data=f"ast_csv_{period}", style="success"),
        InlineKeyboardButton(text="📈 Daromad grafigi", callback_data=f"ast_chart_{period}", style="success"),
    ])
    rows.append(back_btn("ast_close"))
    return kb(rows)


@dp.message(lambda m: bool(m.text) and is_admin_btn(m.text, "adm_stats"))
async def admin_stats_handler(message: types.Message, state: FSMContext):
    await state.clear()
    if not has_perm(message.from_user.id, "adm_stats"):
        return
    period = "week"
    await message.answer(stats_text(period), reply_markup=stats_markup(period), parse_mode="HTML")


@dp.callback_query(F.data.regexp(r"^ast_p_(today|week|month|all)$"))
async def admin_stats_period_cb(call: types.CallbackQuery, state: FSMContext):
    if not has_perm(call.from_user.id, "adm_stats"):
        await call.answer()
        return
    await state.clear()
    period = call.data.rsplit("_", 1)[1]
    await safe_edit(call.message, stats_text(period), stats_markup(period), parse_mode="HTML")
    await call.answer("🔄 Yangilandi")


@dp.callback_query(F.data.regexp(r"^ast_csv_(today|week|month|all)$"))
async def admin_stats_csv_cb(call: types.CallbackQuery, state: FSMContext):
    if not has_perm(call.from_user.id, "adm_stats"):
        await call.answer()
        return
    period = call.data.rsplit("_", 1)[1]
    await call.answer("📥 Hisobot tayyorlanmoqda...")
    data = build_stats_csv(period)
    fname = f"statistika_{period}_{datetime.now().strftime('%Y%m%d_%H%M')}.csv"
    doc = BufferedInputFile(data, filename=fname)
    try:
        await bot.send_document(
            call.from_user.id, doc,
            caption=f"📊 Kunlik hisobot — {STATS_PERIODS[period]}\n\n💡 Faylni Excel'da ochishingiz mumkin.",
        )
    except Exception as e:
        print("CSV hisobotni yuborishda xato:", e)
        await call.message.answer("❌ Faylni yuborishda xatolik yuz berdi.")


@dp.callback_query(F.data.regexp(r"^ast_chart_(today|week|month|all)$"))
async def admin_stats_chart_cb(call: types.CallbackQuery, state: FSMContext):
    if not has_perm(call.from_user.id, "adm_stats"):
        await call.answer()
        return
    period = call.data.rsplit("_", 1)[1]
    await call.answer("📈 Grafik tayyorlanmoqda...")
    rows = daily_stats_rows(period)
    if not rows or not any(r["revenue"] for r in rows):
        await call.message.answer("⚠️ Bu davr uchun tushum bo'yicha ma'lumot topilmadi.")
        return
    labels = [r["date"][5:] for r in rows]  # KK-OO ko'rinishida
    values = [round(r["revenue"], 0) for r in rows]
    png = await render_line_chart(labels, values, f"Daromad — {STATS_PERIODS[period]}")
    if png is None:
        await call.message.answer("❌ Grafik yaratib bo'lmadi (internetga ulanishda xatolik). Qaytadan urinib ko'ring.")
        return
    photo = BufferedInputFile(png, filename=f"daromad_{period}.png")
    try:
        await bot.send_photo(call.from_user.id, photo, caption=f"📈 Kunlik daromad — {STATS_PERIODS[period]}")
    except Exception as e:
        print("Grafikni yuborishda xato:", e)
        await call.message.answer("❌ Grafikni yuborishda xatolik yuz berdi.")


@dp.callback_query(F.data == "ast_close")
async def admin_stats_close_cb(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    if is_admin(call.from_user.id):
        try:
            await call.message.delete()
        except Exception:
            pass
    await call.answer()


async def check_orders_once():
    for o in list(db_data["orders"]):
        if o.get("final"):
            continue
        try:
            got = await refresh_order(o)
        except Exception as e:
            print("Buyurtma holatini olishda xato:", e)
            continue
        if got:
            await asyncio.sleep(0.5)


async def order_status_checker():
    while True:
        try:
            await check_orders_once()
        except Exception as e:
            print("Buyurtmalarni tekshirishda xato:", e)
        await asyncio.sleep(60)


# ---------------------------------------------------------------- API MONITORING (narx/balans va ishlash holati)
API_MONITOR_INTERVAL = 600            # sekund: har 10 daqiqada API larni tekshiradi
API_ALERT_FAIL_THRESHOLD = 3          # ketma-ket shuncha marta ulanmasa — "ishlamayapti" deb hisoblanadi
API_ALERT_COOLDOWN = timedelta(hours=6)   # bir xil ogohlantirish shuncha vaqt oralig'ida faqat 1 marta yuboriladi
_api_monitor_state = {}   # url -> {"fail_count", "down", "last_low_alert", "last_down_alert"}


def _api_state(url):
    return _api_monitor_state.setdefault(url, {
        "fail_count": 0, "down": False, "last_low_alert": None, "last_down_alert": None,
    })


async def notify_owner_alert(text):
    """Provayder ishlamay qolganda yoki balansi kam qolganda OWNER_ID ga ogohlantirish yuboradi."""
    try:
        await bot.send_message(OWNER_ID, text, parse_mode="HTML")
    except Exception as e:
        print("Ogohlantirish yuborishda xato:", e)


async def monitor_apis_once():
    """Har bir ulangan provayderni tekshiradi: ishlamay qolsa yoki balansi belgilangan
    chegaradan tushib ketsa — adminga (OWNER_ID) xabar yuboradi. Xabarlar spam bo'lmasligi
    uchun bir xil holat uchun API_ALERT_COOLDOWN vaqt oralig'ida faqat 1 marta yuboriladi."""
    now = datetime.now()
    for api in list(db_data.get("apis", [])):
        url, key = api.get("url"), api.get("key")
        if not url:
            continue
        st = _api_state(url)
        title = escape(api_title(api))
        try:
            ok, balance, currency = await fetch_api_balance(url, key)
        except Exception as e:
            ok, balance, currency = False, str(e), None

        if not ok:
            st["fail_count"] += 1
            became_down = st["fail_count"] >= API_ALERT_FAIL_THRESHOLD and not st["down"]
            still_down = st["down"] and (
                st["last_down_alert"] is None or now - st["last_down_alert"] >= API_ALERT_COOLDOWN
            )
            if became_down or still_down:
                st["down"] = True
                st["last_down_alert"] = now
                await notify_owner_alert(
                    "🔴 <b>Provayder ishlamayapti!</b>\n\n"
                    f"🔑 Nomi: {title}\n🔗 Havola: {escape(url)}\n"
                    f"⚠️ Xato: {escape(str(balance))}"
                )
            continue

        # API javob berdi — agar avval "ishlamayapti" deb belgilangan bo'lsa, tiklanganini xabar qilamiz
        if st["down"]:
            st["down"] = False
            await notify_owner_alert(
                f"🟢 <b>Provayder qayta ishga tushdi!</b>\n\n🔑 Nomi: {title}\n🔗 Havola: {escape(url)}\n"
                f"💰 Balans: {balance} {currency}"
            )
        st["fail_count"] = 0

        threshold = api.get("alert_threshold") or 0
        try:
            bal_num = float(balance)
        except (TypeError, ValueError):
            bal_num = None
        if threshold > 0 and bal_num is not None:
            if bal_num <= threshold:
                if st["last_low_alert"] is None or now - st["last_low_alert"] >= API_ALERT_COOLDOWN:
                    st["last_low_alert"] = now
                    await notify_owner_alert(
                        "⚠️ <b>Provayder balansi kam qoldi!</b>\n\n"
                        f"🔑 Nomi: {title}\n🔗 Havola: {escape(url)}\n"
                        f"💰 Balans: {balance} {currency}\n"
                        f"📉 Belgilangan chegara: {threshold} {currency}"
                    )
            else:
                st["last_low_alert"] = None   # balans tiklandi — keyingi safar yana kamayib qolsa, yangi ogohlantirish yuboriladi


async def api_monitor_scheduler():
    while True:
        try:
            await monitor_apis_once()
        except Exception as e:
            print("API monitoring xatosi:", e)
        await asyncio.sleep(API_MONITOR_INTERVAL)


# ---------------------------------------------------------------- NARX MONITORING (provayder narxi keskin o'zgarsa ogohlantirish)
PRICE_MONITOR_INTERVAL = 1800                    # sekund: har 30 daqiqada provayder narxlarini tekshiradi
PRICE_ALERT_THRESHOLD_PERCENT = 20               # shundan ko'p (%) o'zgarsa — adminga ogohlantirish yuboradi
PRICE_ALERT_COOLDOWN = timedelta(hours=12)       # bitta xizmat uchun shuncha vaqt oralig'ida faqat 1 marta ogohlantiradi
_price_monitor_state = {}   # (api_url, sid) -> {"last_alert": datetime | None}


async def monitor_prices_once():
    """Har bir ulangan provayderdagi xizmatlar narxini joriy asl narx (base_rate) bilan solishtiradi.
    Farq PRICE_ALERT_THRESHOLD_PERCENT dan katta bo'lsa — adminga (OWNER_ID) ogohlantirish yuboradi va
    xizmatning asl narxini yangilaydi (sotuv narxi keyin apply_markup orqali qayta hisoblanadi).
    Qo'lda narx qo'yilgan (manual_price) xizmatlarga tegilmaydi."""
    now = datetime.now()
    changed_any = False
    for api in list(db_data.get("apis", [])):
        url, key = api.get("url"), api.get("key")
        if not url:
            continue
        try:
            ok, services = await fetch_api_services(url, key)
        except Exception as e:
            ok, services = False, str(e)
        if not ok or not isinstance(services, list):
            continue
        try:
            _, _, currency = await fetch_api_balance(url, key)
        except Exception:
            currency = None
        currency = currency or "USD"
        svc_map = {str(s.get("service")): s for s in services if isinstance(s, dict)}

        for lst in (db_data.get("items") or {}).values():
            for it in lst:
                if it.get("api_url") != url or it.get("manual_price"):
                    continue
                s = svc_map.get(str(it.get("sid")))
                if not s or "rate" not in s:
                    continue
                try:
                    new_base = to_uzs(s.get("rate", 0), currency)
                except (TypeError, ValueError):
                    continue
                if new_base <= 0:
                    continue
                old_base = it.get("base_rate")
                if not old_base or old_base <= 0:
                    it["base_rate"] = new_base   # birinchi marta kuzatilayotgan xizmat — jim boshlang'ich narx sifatida saqlanadi
                    continue

                pct = abs(new_base - old_base) / old_base * 100
                if pct >= PRICE_ALERT_THRESHOLD_PERCENT:
                    skey = (url, it.get("sid"))
                    st = _price_monitor_state.setdefault(skey, {"last_alert": None})
                    if st["last_alert"] is None or now - st["last_alert"] >= PRICE_ALERT_COOLDOWN:
                        st["last_alert"] = now
                        direction = "oshdi 📈" if new_base > old_base else "tushdi 📉"
                        await notify_owner_alert(
                            "⚠️ <b>Narx o'zgarishi haqida ogohlantirish!</b>\n\n"
                            f"🆔 Xizmat #{it.get('bid')}: {escape(str(it.get('name') or ''))}\n"
                            f"📊 Narxi {pct:.0f}% ga {direction}\n"
                            f"💰 Eski: {fmt_money(old_base)} so'm → Yangi: {fmt_money(new_base)} so'm"
                        )
                    it["base_rate"] = new_base
                    changed_any = True

    if changed_any:
        apply_markup(db_data)
        save_data(db_data)


async def price_monitor_scheduler():
    while True:
        try:
            await monitor_prices_once()
        except Exception as e:
            print("Narx monitoring xatosi:", e)
        await asyncio.sleep(PRICE_MONITOR_INTERVAL)


# ---------------------------------------------------------------- ADMIN: ZAXIRA (BACKUP)
async def send_backup(chat_id=None, caption_prefix="💾 <b>Zaxira nusxa</b>"):
    """Joriy ma'lumotlar bazasini (users, orders, deposits va h.k.) JSON hujjat sifatida berilgan
    chatga (yo'q bo'lsa — OWNER_ID ga) yuboradi. Muvaffaqiyatli/muvaffaqiyatsiz bo'lishini qaytaradi."""
    target = chat_id or OWNER_ID
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    try:
        payload = json.dumps(db_data, ensure_ascii=False, indent=4).encode("utf-8")
        doc = BufferedInputFile(payload, filename=f"backup_{stamp}.json")
        size_kb = len(payload) / 1024
        caption = (
            f"{caption_prefix}\n\n"
            f"🕒 {datetime.now().strftime('%d.%m.%Y %H:%M:%S')}\n"
            f"📦 Hajmi: {size_kb:.1f} KB\n"
            f"👥 Foydalanuvchilar: {len(db_data['users'])} ta\n"
            f"🛒 Buyurtmalar: {len(db_data['orders'])} ta"
        )
        await bot.send_document(target, doc, caption=caption, parse_mode="HTML")
        return True, None
    except Exception as e:
        print("Zaxira yuborishda xato:", e)
        return False, str(e)


def backup_status_text():
    st = db_data["settings"]
    hour = st.get("backup_hour", 4)
    enabled = st.get("backup_enabled", True)
    last = st.get("last_backup_date") or "— hali yuborilmagan —"
    auto_line = "✅ Yoqilgan" if enabled else "⛔ O'chirilgan"
    return (
        "💾 <b>Zaxira (backup)</b>\n\n"
        "<i>Botning butun ma'lumotlar bazasi (foydalanuvchilar, buyurtmalar, depozitlar, sozlamalar) "
        "data.json faylida saqlanadi. Server o'chib qolsa yoki fayl buzilsa hamma narsa yo'qolib qolmasligi uchun, "
        "shu faylni muntazam o'zingizga zaxira sifatida yuboring.</i>\n\n"
        f"⏰ Avtomatik yuborish: {auto_line} — har kuni soat <b>{hour:02d}:00</b> da\n"
        f"📅 Oxirgi avtomatik zaxira: <b>{last}</b>"
    )


def backup_status_markup():
    st = db_data["settings"]
    enabled = st.get("backup_enabled", True)
    return kb([
        [InlineKeyboardButton(text="📤 Hozir zaxira olish", callback_data="bkp_now", style="success")],
        [InlineKeyboardButton(text="⏰ Vaqtni o'zgartirish", callback_data="bkp_hour")],
        [InlineKeyboardButton(
            text="⛔ Avtomatikni o'chirish" if enabled else "✅ Avtomatikni yoqish",
            callback_data="bkp_toggle",
            style="danger" if enabled else "success",
        )],
        [ibtn("cancel", "bkp_close")],
    ])


@dp.message(lambda m: bool(m.text) and is_admin_btn(m.text, "adm_backup"))
async def admin_backup_handler(message: types.Message, state: FSMContext):
    await state.clear()
    if message.from_user.id != OWNER_ID:
        return
    await message.answer(backup_status_text(), reply_markup=backup_status_markup(), parse_mode="HTML")


@dp.callback_query(F.data == "bkp_now")
async def backup_now_cb(call: types.CallbackQuery, state: FSMContext):
    if call.from_user.id != OWNER_ID:
        await call.answer()
        return
    await state.clear()
    await call.answer("📤 Yuborilmoqda...")
    ok, err = await send_backup(call.from_user.id, caption_prefix="💾 <b>Qo'lda olingan zaxira</b>")
    if ok:
        log_action(call.from_user.id, "💾 Qo'lda zaxira oldi")
        save_data(db_data)
    else:
        await call.message.answer(f"❌ Zaxira yuborilmadi: {escape(str(err))}")


@dp.callback_query(F.data == "bkp_toggle")
async def backup_toggle_cb(call: types.CallbackQuery, state: FSMContext):
    if call.from_user.id != OWNER_ID:
        await call.answer()
        return
    await state.clear()
    st = db_data["settings"]
    st["backup_enabled"] = not st.get("backup_enabled", True)
    log_action(call.from_user.id, "⏰ Avtomatik zaxirani yoqdi" if st["backup_enabled"] else "⏰ Avtomatik zaxirani o'chirdi")
    save_data(db_data)
    await safe_edit(call.message, backup_status_text(), backup_status_markup(), parse_mode="HTML")
    await call.answer("✅ Yoqildi" if st["backup_enabled"] else "⛔ O'chirildi")


@dp.callback_query(F.data == "bkp_hour")
async def backup_hour_cb(call: types.CallbackQuery, state: FSMContext):
    if call.from_user.id != OWNER_ID:
        await call.answer()
        return
    await state.set_state(AdminState.waiting_for_backup_hour)
    await safe_edit(
        call.message,
        "⏰ Avtomatik zaxira har kuni qaysi soatda yuborilsin?\n\n"
        "0 dan 23 gacha butun son kiriting (server vaqti bo'yicha).\nMasalan: 4",
        kb([[ibtn("cancel", "bkp_hour_cancel")]]),
    )
    await call.answer()


@dp.callback_query(F.data == "bkp_hour_cancel")
async def backup_hour_cancel_cb(call: types.CallbackQuery, state: FSMContext):
    if call.from_user.id != OWNER_ID:
        await call.answer()
        return
    await state.clear()
    await safe_edit(call.message, backup_status_text(), backup_status_markup(), parse_mode="HTML")
    await call.answer()


@dp.callback_query(F.data == "bkp_close")
async def backup_close_cb(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    if call.from_user.id == OWNER_ID:
        try:
            await call.message.delete()
        except Exception:
            pass
    await call.answer()


@dp.message(StateFilter(AdminState.waiting_for_backup_hour))
async def process_backup_hour(message: types.Message, state: FSMContext):
    if message.from_user.id != OWNER_ID:
        return
    raw = (message.text or "").strip()
    if not raw.isdigit() or not (0 <= int(raw) <= 23):
        await message.answer(
            "❌ 0 dan 23 gacha butun son kiriting. Masalan: 4",
            reply_markup=kb([[ibtn("cancel", "bkp_hour_cancel")]]),
        )
        return
    hour = int(raw)
    db_data["settings"]["backup_hour"] = hour
    log_action(message.from_user.id, "⏰ Zaxira vaqtini o'zgartirdi", f"Soat {hour:02d}:00")
    save_data(db_data)
    await state.clear()
    await message.answer(f"✅ Avtomatik zaxira endi har kuni soat {hour:02d}:00 da yuboriladi.")
    await message.answer(backup_status_text(), reply_markup=backup_status_markup(), parse_mode="HTML")


async def backup_scheduler():
    """Har daqiqada tekshirib turadi: belgilangan soat kelib, bugun hali yuborilmagan bo'lsa — OWNER_ID ga
    avtomatik zaxira (data.json) yuboradi."""
    while True:
        try:
            st = db_data["settings"]
            now = datetime.now()
            today = now.strftime("%Y-%m-%d")
            if (
                st.get("backup_enabled", True)
                and now.hour == int(st.get("backup_hour", 4) or 0)
                and st.get("last_backup_date") != today
            ):
                ok, _ = await send_backup(OWNER_ID, caption_prefix="💾 <b>Avtomatik kunlik zaxira</b>")
                if ok:
                    st["last_backup_date"] = today
                    save_data(db_data)
        except Exception as e:
            print("Avtomatik zaxira xatosi:", e)
        await asyncio.sleep(60)



async def set_main_menu(bot: Bot):
    await bot.set_my_commands([BotCommand(command="start", description="Qayta boshlash 🚀")])


async def main():
    try:
        if qs_repair_networks():
            print("✅ Tarmoq nomlari/tartibi yangilandi (ARZON XIZMATLAR, YOU TUBE/TIK TOK bo'limlari)")
    except Exception as e:
        print("Tarmoqlarni tuzatishda xato:", e)
    await set_main_menu(bot)
    checker_task = asyncio.create_task(order_status_checker())
    backup_task = asyncio.create_task(backup_scheduler())
    api_monitor_task = asyncio.create_task(api_monitor_scheduler())
    price_monitor_task = asyncio.create_task(price_monitor_scheduler())
    try:
        await dp.start_polling(bot)
    finally:
        checker_task.cancel()
        backup_task.cancel()
        api_monitor_task.cancel()
        price_monitor_task.cancel()


if __name__ == "__main__":
    asyncio.run(main())
