import asyncio, hashlib, hmac, importlib, json, logging, os, re, time
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from urllib.parse import parse_qsl
import aiohttp, asyncpg
from aiohttp import web
import sys
import adminapi, admin, extra, manage, panel, pay, plan, php, runner, style, support, webapi

TOKEN = os.environ["BOT_TOKEN"]
ADMINS = {int(os.environ["ADMIN_ID"])}   # asosiy admin + panelda qo'shilganlar

class Boss(int):
    """`uid == ADMIN` tekshiruvi barcha adminlar uchun to'g'ri chiqadi; xabar esa asosiy adminga boradi."""
    def __eq__(self, other): return other in ADMINS
    def __ne__(self, other): return other not in ADMINS
    __hash__ = int.__hash__

ADMIN = Boss(os.environ["ADMIN_ID"])
FAST, SLOW = asyncio.Semaphore(50), asyncio.Semaphore(3)
URL = os.environ.get("RENDER_EXTERNAL_URL") or os.environ["BASE_URL"]
# Yangi bot turi: templates/<kalit>.py qo'shib, shu yerga yozing
TEMPLATES = {"aloqa": {"name": "Aloqa bot", "price": 20000, "daily": 500,
                       "about": "Foydalanuvchilar bilan bog‘lanish uchun bot"},
             "konkurs": {"name": "Konkurs Pro", "price": 30000, "daily": 700, "about": "Battle va konkurs boti"},
             "mafia": {"name": "Mafiya bot", "price": 30000, "daily": 700, "about": "Guruhda mafiya o‘yini"},
             "guruh": {"name": "Guruh Help", "price": 25000, "daily": 600, "about": "Guruhni boshqarish boti"},
             "emoji": {"name": "Emoji bot", "price": 30000, "daily": 700, "about": "Premium emoji yaratish boti"},
             "nomer": {"name": "Sim bot v2", "price": 40000, "daily": 1000, "about": "Virtual nomer sotish boti (3 server)"},
             "smm": {"name": "SMM bot", "price": 40000, "daily": 1000, "about": "SMM xizmatlari sotish boti"},
             "anonim": {"name": "Anonim xabar", "price": 20000, "daily": 500, "about": "Anonim suhbat boti"},
             "kino": {"name": "Kino bot", "price": 25000, "daily": 600, "about": "Kod orqali kino beruvchi bot"},
             "ref": {"name": "Ref Stars bot", "price": 30000, "daily": 700, "about": "Referal orqali yulduz ishlash boti"},
             "muzika": {"name": "Save Muzika", "price": 25000, "daily": 600, "about": "Video va musiqa yuklovchi bot"},
             "reaksiya": {"name": "Avto reaksiya", "price": 15000, "daily": 400, "about": "Kanal postlariga o‘zi reaksiya (❤👍🔥) qo‘yadi"}}
FREE_DAYS = 3
for _kind in list(php.ENTRY):   # PHP papkasi bo'lmasa (yengil to'plam), PHP botlar menyudan chiqmaydi
    if not (Path(__file__).parent / "bots_php" / _kind).exists():
        TEMPLATES.pop(_kind, None)
db = http = None

def secret(token):
    return hmac.new(token.encode(), b"webhook", hashlib.sha256).hexdigest()

async def tg(token, method, **data):
    if token == TOKEN and method in ("sendMessage", "editMessageText"):
        data = style.apply(data)
    try:
        async with http.post(f"https://api.telegram.org/bot{token}/{method}", json=data) as r:
            return await r.json()
    except Exception:
        logging.warning("Telegram so'rovi bajarilmadi: %s", method)
        return {"ok": False}

class Child:
    def __init__(self, row):
        self.id, self.token, self.admin, self.name = row["id"], row["token"], row["owner"], row["name"]
    async def tg(self, method, **data):
        return await tg(self.token, method, **data)
    async def get(self, key):
        return await db.fetchval("select value from kv where bot_id=$1 and key=$2", self.id, key)
    async def count(self, prefix, value="1"):
        return await db.fetchval("select count(*) from kv where bot_id=$1 and key like $2 and value=$3",
                                 self.id, prefix + "%", value)
    async def delete(self, key):
        await db.execute("delete from kv where bot_id=$1 and key=$2", self.id, key)
    async def list(self, prefix):
        return [f"{r['value']} ({r['key'][len(prefix):]})" for r in
                await db.fetch("select key,value from kv where bot_id=$1 and key like $2", self.id, prefix + "%")]
    async def set(self, key, value):
        await db.execute("insert into kv values($1,$2,$3) on conflict(bot_id,key) do update set value=$3",
                         self.id, key, value)

async def user(uid):
    await db.execute("insert into users(id) values($1) on conflict do nothing", uid)
    return await db.fetchrow("select * from users where id=$1", uid)

async def charge(uid, amount):
    return await db.fetchval("update users set balance=balance-$2 where id=$1 and balance>=$2 returning id", uid, amount)

async def set_hook(bid, kind, token):
    if kind in runner.KINDS:  # bu botlar polling bilan ishlaydi
        return await tg(token, "deleteWebhook")
    more = {"allowed_updates": ["message", "callback_query", "channel_post", "my_chat_member"]} if kind == "reaksiya" else {}
    return await tg(token, "setWebhook", url=f"{URL}/child/{bid}", secret_token=secret(token), **more)

async def create_bot(uid, kind, token):
    t = TEMPLATES.get(kind)
    if not t or not re.fullmatch(r"\d+:[\w-]{30,}", token):
        return "Token yoki bot turi noto‘g‘ri."
    me = await tg(token, "getMe")
    if not me["ok"]:
        return "Token ishlamadi. @BotFather dan qayta nusxalang."
    me = me["result"]
    if token == TOKEN or await db.fetchval("select 1 from bots where id=$1", me["id"]):
        return "Bu bot allaqachon ulangan."
    if (await user(uid))["blocked"]:
        return "Siz bloklangansiz."
    if block := await admin.gate(sys.modules[__name__], uid):
        return block[0]
    error, free = await plan.check_new(db, uid)
    if error:
        return error
    cost = 0 if free else t["price"]
    if cost and not await charge(uid, cost):
        return "Balans yetarli emas. Avval hisobni to‘ldiring."
    if kind in runner.KINDS and await db.fetchval(
            "select count(*) from bots where type=any($1::text[]) and active", list(runner.KINDS)) >= runner.LIMIT:
        await db.execute("update users set balance=balance+$2 where id=$1", uid, cost)
        return "Serverda bu turdagi bot uchun joy qolmadi, pul qaytarildi."
    hook = await set_hook(me["id"], kind, token)
    if not hook["ok"]:
        await db.execute("update users set balance=balance+$2 where id=$1", uid, cost)
        return "Botni ulab bo‘lmadi, pul qaytarildi."
    # nom tokendan avtomatik olinadi
    await db.execute("insert into bots values($1,$2,$3,$4,$5,$6,now()+make_interval(days=>$7))",
                     me["id"], uid, kind, token, me["username"], me["first_name"], FREE_DAYS)
    await db.execute("update bots set free=$2 where id=$1", me["id"], free)
    await announce(uid, me, kind)
    return f"Tayyor! @{me['username']} ishga tushdi."

async def announce(uid, me, kind):
    """Yangi bot haqida kanalga xabar. ID ustiga bosilsa, profil ochiladi."""
    channel = os.environ.get("LOG_CHANNEL")
    if not channel:
        return
    now = datetime.now(timezone(timedelta(hours=5)))
    text = (f"<b>Yangi bot ochildi</b>\n\nBot: @{me['username']}\nNomi: {escape(me['first_name'])}\n"
            f"Shablon: {TEMPLATES[kind]['name']}\nEgasi: <a href=\"tg://user?id={uid}\">{uid}</a>\n"
            f"Vaqt: {now:%d.%m.%Y %H:%M}")
    r = await tg(TOKEN, "sendMessage", chat_id=channel, text=text, parse_mode="HTML", reply_markup={"inline_keyboard": [
        [{"text": "Botga kirish", "url": f"https://t.me/{me['username']}", "style": "primary"}]]})
    if not r["ok"]:
        logging.warning("Kanalga xabar yuborilmadi: %s", r.get("description"))

def btn(text, data, style="primary"):
    return {"text": text, "callback_data": data, "style": style}

async def main_update(u):
    # "🤖 Bot yaratish" kabi tugma matnidan emojini olib tashlaydi
    if (m := u.get("message")) and style.clean(m.get("text", "")) in style.BUTTONS:
        m["text"] = style.clean(m["text"])
    bot_tg = lambda method, **d: tg(TOKEN, method, **d)
    if await admin.handle(sys.modules[__name__], u):
        return
    if await support.handle(sys.modules[__name__], u):
        return
    if await extra.handle(db, bot_tg, u, ADMIN):
        return
    if await pay.handle(db, bot_tg, u, ADMIN):
        return
    ctx = {"templates": TEMPLATES, "url": URL, "secret": secret, "call": tg, "hook": set_hook}
    if await manage.handle(db, bot_tg, u, ctx):
        return
    if await plan.handle(db, bot_tg, u):
        return
    send = lambda chat, text, kb=None: tg(TOKEN, "sendMessage", chat_id=chat, text=text,
                                          **({"reply_markup": kb} if kb else {}))
    menu = {"resize_keyboard": True, "keyboard": [
        [{"text": "Bot yaratish", "style": "success"}],
        [{"text": "Kabinet", "style": "primary"}, {"text": "Pul kiritish", "style": "primary"}],
        [{"text": "Pul ishlash", "style": "primary"}, {"text": "Murojaat", "style": "danger"}],
        [{"text": "Web ilova", "web_app": {"url": URL + "/"}}]]}
    if c := u.get("callback_query"):
        uid = c["from"]["id"]
        await user(uid)
        await tg(TOKEN, "answerCallbackQuery", callback_query_id=c["id"])
        act, _, kind = c["data"].partition(":")
        if t := TEMPLATES.get(kind):
            if act == "info":
                await send(uid, f"{t['name']}\n\n{t['about']}\n\nNarxi: {t['price']} so‘m\nKunlik: {t['daily']} so‘m\n{FREE_DAYS} kun bepul",
                           {"inline_keyboard": [[btn("Botni yaratish", f"new:{kind}", "success")]]})
            elif act == "new":
                await db.execute("update users set step=$2 where id=$1", uid, kind)
                await send(uid, "@BotFather bergan tokenni yuboring:")
        return
    m = u.get("message")
    if not m or m["chat"]["type"] != "private":
        return
    uid, text = m["from"]["id"], m.get("text", "").strip()
    me = await user(uid)
    if text in ("/start", "Bot yaratish", "Kabinet", "Pul kiritish", "Murojaat"):
        await db.execute("update users set step=null where id=$1", uid)
    if text == "/start":
        await send(uid, "Asosiy menyudasiz", menu)
    elif text == "Bot yaratish":
        await send(uid, "Bot turini tanlang.", {"inline_keyboard": [
            [btn(t["name"], f"info:{k}", "success")] for k, t in TEMPLATES.items()]})
    elif text == "Murojaat":
        await send(uid, f"Admin: tg://user?id={ADMIN}")
    elif uid == ADMIN and (x := re.fullmatch(r"/pul (\d+) (-?\d+)", text)):
        await user(int(x[1]))
        await db.execute("update users set balance=balance+$2 where id=$1", int(x[1]), int(x[2]))
        await send(uid, "Balans yangilandi.")
    elif me["step"]:
        result = await create_bot(uid, me["step"], text)
        await db.execute("update users set step=null where id=$1", uid)
        await tg(TOKEN, "deleteMessage", chat_id=uid, message_id=m["message_id"])
        await send(uid, result, menu)

def check(req, token):
    if not hmac.compare_digest(req.headers.get("X-Telegram-Bot-Api-Secret-Token", ""), secret(token)):
        raise web.HTTPForbidden()

async def hook(req):
    check(req, TOKEN)
    await main_update(await req.json())
    return web.Response()

async def child_hook(req):
    row = await db.fetchrow("select b.*, coalesce(u.pro_until>now(), false) as pro from bots b join users u on u.id=b.owner "
                            "where b.id=$1 and b.active and not b.banned", int(req.match_info["id"]))
    if row and row["type"] in php.ENTRY:
        payhook = "payhook" in req.query   # to'lovni PHP o'zi PayHamyon'dan tekshiradi
        if not payhook:
            check(req, row["token"])
        php.dispatch(row, await req.json(), URL, payhook)
    elif row:
        check(req, row["token"])
        update = await req.json()
        m = update.get("message")
        if m and m["chat"]["type"] == "private":  # tarqatma uchun foydalanuvchini eslab qolish
            await Child(row).set(f"user:{m['chat']['id']}", "1")
        async with (FAST if row["pro"] else SLOW):   # Pro botlar navbatsiz, oddiylar umumiy kichik navbatda
            await importlib.import_module(f"templates.{row['type']}").handle(Child(row), update)
    return web.Response()

async def remind():
    """Balansi kunlik to'lovga yetmaydigan egalarni 1 kun oldin ogohlantiradi."""
    for b in await db.fetch("select b.*, u.balance from bots b join users u on u.id=b.owner where b.active "
                            "and b.paid_until between now() and now()+interval '1 day' "
                            "and b.reminded is distinct from b.paid_until"):
        if b["balance"] < TEMPLATES[b["type"]]["daily"]:
            await tg(TOKEN, "sendMessage", chat_id=b["owner"],
                     text=f"@{b['username']} 1 kun ichida to‘xtaydi. Balansni to‘ldiring.")
            await db.execute("update bots set reminded=paid_until where id=$1", b["id"])

async def billing():
    while True:
        try:
            await remind()
            for b in await db.fetch("select * from bots where paid_until<now()"):
                ok = (b["free"] and await plan.free_ok(db, b)) or bool(await charge(b["owner"], TEMPLATES[b["type"]]["daily"]))
                await db.execute("update bots set active=$2, paid_until=case when $2 then now()+interval '1 day' "
                                 "else paid_until end where id=$1", b["id"], ok)
                if not ok and b["active"]:
                    await tg(TOKEN, "sendMessage", chat_id=b["owner"], text=f"@{b['username']} to‘xtatildi: balans yetarli emas.")
        except Exception:
            logging.exception("To'lov tekshiruvi xatosi")
        await asyncio.sleep(3600)

async def lifecycle(app):
    global db, http
    db = await asyncpg.create_pool(os.environ["DATABASE_URL"], statement_cache_size=0, min_size=1, max_size=5)
    await db.execute(Path("schema.sql").read_text())
    http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
    await admin.load(sys.modules[__name__])
    ADMINS.update(r["id"] for r in await db.fetch("select id from admins"))
    await tg(TOKEN, "setWebhook", url=URL + "/hook", secret_token=secret(TOKEN))
    task = asyncio.create_task(billing())
    procs = asyncio.create_task(runner.supervise(sys.modules[__name__]))
    cron = asyncio.create_task(php.cron(sys.modules[__name__]))
    gram = asyncio.create_task(pay.watch_gram(db, lambda m, **d: tg(TOKEN, m, **d), http))
    yield
    task.cancel()
    gram.cancel()
    cron.cancel()
    procs.cancel()
    await asyncio.gather(procs, return_exceptions=True)
    await http.close()
    await db.close()

async def health(req):
    await db.fetchval("select 1")  # Supabase ham faol turadi
    return web.Response(text="ok")

app = web.Application()
app.cleanup_ctx.append(lifecycle)
app.add_routes([web.get("/health", health), web.post("/hook", hook), web.post("/child/{id:\\d+}", child_hook)])
app.add_routes(webapi.routes(sys.modules[__name__]))
app.add_routes(adminapi.routes(sys.modules[__name__]))
logging.basicConfig(level=logging.INFO)
app.add_routes(panel.routes(lambda: db, TEMPLATES))
web.run_app(app, port=int(os.environ.get("PORT", 10000)), access_log=None)
