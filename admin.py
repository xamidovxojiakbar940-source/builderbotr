"""Kengaytirilgan admin panel, majburiy obuna va texnik ishlar rejimi."""
import asyncio, csv, io, json, re
import aiohttp
import extra, pay, plan, style
from extra import b

channels, maintenance, brand = [], False, ""
MENU = ("/start", "/admin", "Bot yaratish", "Kabinet", "Pul kiritish", "Pul ishlash", "Murojaat")
NAMES = {"free_days": "Bepul kunlar", "ref_bonus": "Referal puli",          "gram_rate": "1 Gram necha so‘m", "star_rate": "1 Star necha so‘m", "gram_min": "Gram minimum", "gram_max": "Gram maksimum", "card": "Karta", "gram_wallet": "Gram qabul qiluvchi hamyon", "channels": "Majburiy kanallar", "pro_price": "Pro narxi (30 kun)",
         "emoji_mode": "Emoji rejimi (premium / oddiy / yoq)", "emoji_ids": "Premium emoji ID (💸=123 🤖=456)"}

tasks = set()

async def cast(app, target, draft):
    """Asosiy botga istalgan xabar, ochilgan botlarga faqat matn."""
    db, sent, failed = app.db, 0, 0
    async def one(token, method, **d):
        nonlocal sent, failed
        r = await app.tg(token, method, **d)
        if not r["ok"] and (wait := r.get("parameters", {}).get("retry_after")):
            await asyncio.sleep(wait)
            r = await app.tg(token, method, **d)
        sent, failed = sent + bool(r["ok"]), failed + (not r["ok"])
        await asyncio.sleep(0.05)
    if target in ("main", "all"):
        for u in await db.fetch("select id from users where not blocked"):
            await one(app.TOKEN, "copyMessage", chat_id=u["id"], from_chat_id=draft.get("chat", app.ADMIN), message_id=draft["id"])
    if target in ("channels", "all") and draft["text"]:
        for u in await db.fetch("select distinct b.token, k.key from kv k join bots b on b.id=k.bot_id "
                                "where k.key like 'ch:%' and b.active and not b.banned"):
            await one(u["token"], "sendMessage", chat_id=int(u["key"][3:]), text=draft["text"], entities=draft["entities"])
    if target in ("child", "all") and draft["text"]:
        for u in await db.fetch("select b.token, k.key from kv k join bots b on b.id=k.bot_id "
                                "where k.key like 'user:%' and b.active and not b.banned"):
            await one(u["token"], "sendMessage", chat_id=int(u["key"][5:]), text=draft["text"], entities=draft["entities"])
    await app.tg(app.TOKEN, "sendMessage", chat_id=app.ADMIN, text=f"Tarqatish tugadi. Yetdi: {sent}, yetmadi: {failed}")

def apply(app, key, value):
    """Sozlamani ishlab turgan botga qo'llaydi."""
    global channels, maintenance, brand
    num = int(value) if value.isdigit() else 0
    if key == "free_days": app.FREE_DAYS = num
    elif key == "ref_bonus": extra.BONUS = num
    elif key == "star_rate": pay.STAR_RATE = num
    elif key == "gram_rate": pay.GRAM_RATE = num
    elif key == "card": pay.CARD = value
    elif key == "gram_wallet": pay.GRAM_WALLET = value
    elif key in ("gram_min", "gram_max"):
        try:
            setattr(pay, key.upper(), float(value.replace(",", ".")))
        except ValueError:
            pass
    elif key == "channels": channels = [c for c in value.split() if c.startswith("@")]
    elif key == "emoji_mode": style.mode = value if value in ("premium", "yoq") else "oddiy"
    elif key == "emoji_ids": style.ids = dict(x.split("=", 1) for x in value.split() if "=" in x and x.split("=", 1)[1].isdigit())
    elif key == "pro_price": plan.PRICE = num or plan.PRICE
    elif key == "brand_name": brand = value
    elif key == "maintenance": maintenance = value == "1"
    else:
        field, _, kind = key.partition("_")
        if kind in app.TEMPLATES: app.TEMPLATES[kind][field] = num

async def save(app, key, value):
    await app.db.execute("insert into settings values($1,$2) on conflict(key) do update set value=$2", key, value)
    apply(app, key, value)

async def load(app):
    for r in await app.db.fetch("select * from settings"):
        apply(app, r["key"], r["value"])

async def gate(app, uid):
    """Foydalanishga to'siq bo'lsa (matn, tugmalar), bo'lmasa None."""
    if uid == app.ADMIN:
        return None
    if maintenance:
        return "Texnik ishlar ketmoqda. Birozdan keyin urinib ko‘ring.", None
    missing = []
    for ch in channels:
        r = await app.tg(app.TOKEN, "getChatMember", chat_id=ch, user_id=uid)
        if not r["ok"] or r["result"]["status"] in ("left", "kicked"):
            missing.append(ch)
    if missing:
        rows = [[{"text": ch, "url": f"https://t.me/{ch[1:]}"}] for ch in missing]
        return "Davom etish uchun kanallarga a’zo bo‘ling.", rows + [[b("Tekshirish", "x:sub", "success")]]

async def handle(app, u):
    db, admin = app.db, app.ADMIN
    async def tg(method, **d):
        return await app.tg(app.TOKEN, method, **d)
    async def send(chat, text, rows=None):
        kb = {"reply_markup": {"inline_keyboard": rows}} if rows else {}
        return await tg("sendMessage", chat_id=chat, text=text[:4000], **kb)
    async def step(value):
        await db.execute("insert into users(id,step) values($1,$2) on conflict(id) do update set step=$2", admin, value)

    async def botcard(bid):
        r = await db.fetchrow("select * from bots where id=$1", bid)
        if not r:
            return await send(admin, "Bot topilmadi.")
        who = await db.fetchval("select username from users where id=$1", r["owner"])
        await send(admin, f"@{r['username']}\nEgasi: {r['owner']}" + (f" (@{who})" if who else "") + f"\nTuri: {r['type']}\nFaol: {'ha' if r['active'] else 'yo‘q'}\n"
                          f"Admin to‘xtatgan: {'ha' if r['banned'] else 'yo‘q'}",
                   [[b("Yoqish", f"x:ban:{bid}") if r["banned"] else b("To‘xtatish", f"x:why:{bid}", "danger"), b("+7 kun bepul", f"x:gift:{bid}", "success")],
                    [b("O‘chirish", f"x:delask:{bid}", "danger")]])

    c, m = u.get("callback_query"), u.get("message")
    src = c or m
    if not src or (m and (m["chat"]["type"] != "private" or "successful_payment" in m)):
        return False
    uid = src["from"]["id"]
    if src["from"].get("username"):   # @username bo'yicha admin qo'shish uchun
        await db.execute("insert into users(id,username) values($1,$2) on conflict(id) do update set username=$2",
                         uid, src["from"]["username"].lower())
    if uid in app.ADMINS:   # har bir admin o'z chatida ishlaydi
        admin = uid
    text = (m or {}).get("text", "").strip()

    if not text.startswith("/start"):  # /start referal uchun o'tkaziladi
        if block := await gate(app, uid):
            if c: await tg("answerCallbackQuery", callback_query_id=c["id"])
            await send(uid, *block)
            return True

    if c:
        act, _, rest = c["data"].partition(":")
        if act != "x":
            return False
        await tg("answerCallbackQuery", callback_query_id=c["id"])
        cmd, _, arg = rest.partition(":")
        if cmd == "sub":
            await send(uid, "Rahmat! Endi /start bosing.")
        elif uid != admin:
            return True
        elif cmd == "cast":
            await send(admin, "Qayerga yuboramiz?", [[b("Asosiy botga", "x:to:main")], [b("Ochilgan botlarga", "x:to:child")],
                                                    [b("Bot ulangan kanallarga", "x:to:channels")], [b("Hammasiga", "x:to:all", "success")]])
        elif cmd == "to":
            await step("x:cast:" + arg)
            await send(admin, "Xabarni yuboring." + ("" if arg == "main" else " Ochilgan botlarga faqat matn boradi."))
        elif cmd == "go":
            target, _, mid = arg.partition(":")
            raw = await db.fetchval("delete from settings where key='draft' returning value")
            draft = json.loads(raw) if raw else {}
            if str(draft.get("id")) != mid:
                await send(admin, "Bu xabar eskirgan yoki allaqachon yuborilgan.")
            else:
                task = asyncio.create_task(cast(app, target, draft))
                tasks.add(task); task.add_done_callback(tasks.discard)
                await send(admin, "Yuborilmoqda…")
        elif cmd == "stop":
            await db.execute("delete from settings where key='draft'")
            await send(admin, "Bekor qilindi.")
        elif cmd == "why":
            await step("x:why:" + arg)
            await send(admin, "To‘xtatish sababini yozing (bot egasiga yuboriladi):")
        elif cmd == "adms" and uid == int(app.ADMIN):
            ids = await db.fetch("select id from admins")
            await send(admin, "Qo‘shimcha adminlar", [[b(f"O‘chirish: {r['id']}", f"x:rmadm:{r['id']}", "danger")] for r in ids]
                       + [[b("Admin qo‘shish", "x:addadm", "success")]])
        elif cmd == "addadm" and uid == int(app.ADMIN):
            await step("x:addadm")
            await send(admin, "Yangi adminning ID yoki @username’ini yuboring (u botga kamida bir marta yozgan bo‘lishi kerak):")
        elif cmd == "rmadm" and uid == int(app.ADMIN):
            await db.execute("delete from admins where id=$1", int(arg))
            app.ADMINS.discard(int(arg))
            await send(admin, "Admin o‘chirildi.")
        elif cmd in ("user", "msg", "bot"):
            await step("x:" + cmd)
            await send(admin, {"user": "Foydalanuvchi ID:", "msg": "Format: ID matn", "bot": "Bot username:"}[cmd])
        elif cmd == "set":
            await step("x:set:" + arg)
            await send(admin, f"Yangi qiymatni yuboring ({NAMES.get(arg, arg)}). O‘chirish uchun: -")
        elif cmd == "cfg":
            keys = list(NAMES.items()) + [(f"{f}_{k}", f"{t['name']}: {n}") for k, t in app.TEMPLATES.items()
                                          for f, n in (("price", "narx"), ("daily", "kunlik"))]
            await send(admin, "Sozlamalar", [[b(n, f"x:set:{k}")] for k, n in keys])
        elif cmd == "maint":
            await save(app, "maintenance", "0" if maintenance else "1")
            await send(admin, "Texnik ishlar rejimi: " + ("yoqildi" if maintenance else "o‘chirildi"))
        elif cmd == "bots":
            rows = await db.fetch("select id,username,owner from bots order by created_at desc limit 15")
            await send(admin, "Oxirgi botlar", [[b(f"@{r['username']} · {r['owner']}", f"x:open:{r['id']}")] for r in rows] or None)
        elif cmd == "open":
            await botcard(int(arg))
        elif cmd == "ban":
            await db.execute("update bots set banned=not banned where id=$1", int(arg)); await botcard(int(arg))
        elif cmd == "gift":
            await db.execute("update bots set active=true, paid_until=greatest(paid_until,now())+interval '7 days' where id=$1", int(arg))
            await send(admin, "7 kun qo‘shildi.")
        elif cmd == "delask":
            await send(admin, "Bot butunlay o‘chirilsinmi?", [[b("Ha", f"x:del:{arg}", "danger"), b("Yo‘q", f"x:open:{arg}")]])
        elif cmd == "del":
            if token := await db.fetchval("select token from bots where id=$1", int(arg)):
                await app.tg(token, "deleteWebhook")
                for table, col in (("kv", "bot_id"), ("logins", "bot_id"), ("bots", "id")):
                    await db.execute(f"delete from {table} where {col}=$1", int(arg))
            await send(admin, "O‘chirildi.")
        elif cmd == "checks":
            rows = await db.fetch("select * from payments where status='wait' limit 10")
            for r in rows:
                await send(admin, f"ID {r['uid']}: {r['amount']} so‘m",
                           [[b("Tasdiqlash", f"ok:{r['ref']}"), b("Rad etish", f"no:{r['ref']}", "danger")]])
            if not rows: await send(admin, "Kutayotgan chek yo‘q.")
        elif cmd == "top":
            rows = await db.fetch("select id,refs from users where refs>0 order by refs desc limit 10")
            await send(admin, "Top referallar\n" + "\n".join(f"{r['id']}: {r['refs']} ta" for r in rows))
        elif cmd == "promos":
            rows = await db.fetch("select * from promos where uses>0 limit 20")
            await send(admin, "Faol promo kodlar (o‘chirish uchun bosing)",
                       [[b(f"{r['code']}: {r['amount']} so‘m, {r['uses']} ta", f"x:pdel:{r['code']}")] for r in rows] or None)
        elif cmd == "pdel":
            await db.execute("update promos set uses=0 where code=$1", arg); await send(admin, "Promo kod o‘chirildi.")
        elif cmd == "csv":
            out = io.StringIO(); w = csv.writer(out); w.writerow(["id", "balance", "refs", "blocked"])
            w.writerows(tuple(r) for r in await db.fetch("select id,balance,refs,blocked from users order by id"))
            form = aiohttp.FormData(); form.add_field("chat_id", str(admin))
            form.add_field("document", out.getvalue().encode(), filename="users.csv")
            async with app.http.post(f"https://api.telegram.org/bot{app.TOKEN}/sendDocument", data=form) as r:
                await r.read()
        return True

    state = await db.fetchval("select step from users where id=$1", uid) or ""
    if uid != admin or text in MENU or not state.startswith("x:") or not (text or state.startswith("x:cast:")):
        return False
    await step(None)
    kind = state[2:]
    if kind.startswith("why:"):
        bid, reason = int(kind[4:]), text[:500]
        r = await db.fetchrow("update bots set banned=true where id=$1 returning username,owner", bid)
        if r:
            await send(r["owner"], f"Botingiz @{r['username']} to‘xtatildi.\nSabab: {reason}")
        await send(admin, "To‘xtatildi, egasiga sabab yuborildi." if r else "Bot topilmadi.")
    elif kind == "addadm" and uid == int(app.ADMIN):
        new = int(text) if text.isdigit() else await db.fetchval("select id from users where username=$1", text.lstrip("@").lower())
        if new:
            await db.execute("insert into admins values($1) on conflict do nothing", new)
            app.ADMINS.add(new)
            await send(new, "Siz admin qilindingiz. /admin ni bosing.")
        await send(admin, "Admin qo‘shildi." if new else "Foydalanuvchi topilmadi.")
    elif kind.startswith("cast:"):
        target = kind[5:]
        if target != "main" and not text:
            await step(state)
            await send(admin, "Ochilgan botlar uchun matnli xabar yuboring.")
        else:
            draft = {"chat": uid, "id": m["message_id"], "text": m.get("text", ""), "entities": m.get("entities", [])}
            await db.execute("insert into settings values('draft',$1) on conflict(key) do update set value=$1", json.dumps(draft))
            await send(admin, "Shu xabar yuborilsinmi?",
                       [[b("Ha", f"x:go:{target}:{m['message_id']}", "success"), b("Yo‘q", "x:stop", "danger")]])
    elif kind == "user" and text.isdigit() and len(text) < 16:
        r = await db.fetchrow("select * from users where id=$1", int(text))
        if not r:
            await send(admin, "Topilmadi.")
        else:
            rows = await db.fetch("select id,username from bots where owner=$1", r["id"])
            await send(admin, f"ID: {r['id']}\nBalans: {r['balance']}\nReferallar: {r['refs']}\nBlok: {'ha' if r['blocked'] else 'yo‘q'}",
                       [[b("@" + x["username"], f"x:open:{x['id']}")] for x in rows] or None)
    elif kind == "msg" and (x := re.fullmatch(r"(\d{1,15})\s+([\s\S]+)", text)):
        r = await send(int(x[1]), x[2])
        await send(admin, "Yuborildi." if r["ok"] else "Yuborilmadi.")
    elif kind == "bot":
        bid = await db.fetchval("select id from bots where lower(username)=lower($1)", text.lstrip("@"))
        await botcard(bid or 0)
    elif kind.startswith("set:"):
        key, value = kind[4:], "" if text == "-" else text
        if key not in ("card", "gram_wallet", "channels", "emoji_mode", "emoji_ids", "gram_min", "gram_max") and not (value.isdigit() and len(value) < 10):
            await send(admin, "Faqat musbat raqam yuboring.")
        else:
            await save(app, key, value)
            await send(admin, "Saqlandi." + (" Bot har bir kanalda admin bo‘lishi shart." if key == "channels" else ""))
    else:
        await send(admin, "Format noto‘g‘ri. /admin dan qayta tanlang.")
    return True
