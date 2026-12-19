"""Pul ishlash (referal, promo kod) va admin panel."""
import asyncio, os, re
from urllib.parse import quote

BONUS = int(os.environ.get("REF_BONUS") or 4000)
tasks = set()

def b(text, data, style="primary"):
    return {"text": text, "callback_data": data, "style": style}

async def redeem(db, code, uid):
    return await db.fetchval(
        "with x as (insert into promo_used select $1,$2 where exists(select 1 from promos where code=$1 and uses>0) "
        "on conflict do nothing returning code), p as (update promos set uses=uses-1 from x "
        "where promos.code=x.code and uses>0 returning amount) "
        "update users set balance=balance+p.amount from p where id=$2 returning p.amount", code, uid)

async def broadcast(db, tg, admin, mid):
    ok = 0
    for r in await db.fetch("select id from users where not blocked"):
        ok += bool((await tg("copyMessage", chat_id=r["id"], from_chat_id=admin, message_id=mid))["ok"])
        await asyncio.sleep(0.05)  # Telegram limiti
    await tg("sendMessage", chat_id=admin, text=f"Xabar {ok} kishiga yetdi.")

async def handle(db, tg, u, admin):
    async def send(chat, text, rows=None):
        kb = {"reply_markup": {"inline_keyboard": rows}} if rows else {}
        await tg("sendMessage", chat_id=chat, text=text, **kb)
    async def step(uid, value):
        await db.execute("update users set step=$2 where id=$1", uid, value)

    c, m = u.get("callback_query"), u.get("message")
    src = c or m
    if not src or (m and m["chat"]["type"] != "private"):
        return False
    uid = src["from"]["id"]
    if uid != admin and await db.fetchval("select blocked from users where id=$1", uid):
        return True

    if c:
        act, _, arg = c["data"].partition(":")
        if act not in ("promo", "adm", "send", "home"):
            return False
        await tg("answerCallbackQuery", callback_query_id=c["id"])
        if act == "home":
            await step(uid, None); await send(uid, "Asosiy menyudasiz")
        elif act == "promo":
            await step(uid, "promo"); await send(uid, "Promo kodni yuboring:")
        elif uid != admin:
            return True
        elif act == "send":
            await step(uid, None)
            task = asyncio.create_task(broadcast(db, tg, admin, int(arg)))
            tasks.add(task); task.add_done_callback(tasks.discard)
            await send(uid, "Yuborilmoqda…")
        elif arg == "stat":
            s = await db.fetchrow("select (select count(*) from users) u, (select coalesce(sum(balance),0) from users) s, "
                                  "(select count(*) from bots) n, (select count(*) from bots where active) a")
            await send(uid, f"Foydalanuvchilar: {s['u']}\nBotlar: {s['n']} (faol: {s['a']})\nBalanslar jami: {s['s']} so‘m")
        else:
            hint = {"cast": "Yuboriladigan xabarni tashlang:", "bal": "Format: ID summa (ayirish uchun -summa)",
                    "block": "Bloklash yoki blokdan chiqarish uchun ID yuboring:",
                    "code": "Format: KOD summa necha_marta\nMasalan: YANGIYIL 5000 100"}
            if arg in hint:
                await step(uid, "ad:" + arg); await send(uid, hint[arg])
        return True

    text = m.get("text", "").strip()
    if text.startswith("/start"):
        x = re.fullmatch(r"/start r(\d{1,15})", text)
        new = await db.fetchval("insert into users(id) values($1) on conflict do nothing returning id", uid)
        ref = int(x[1]) if x else 0
        if new and ref != uid and await db.fetchval(
                "update users set balance=balance+$2, refs=refs+1 where id=$1 and not blocked returning id", ref, BONUS):
            await send(ref, f"Yangi referal! +{BONUS} so‘m")
        await step(uid, None)
        m["text"] = "/start"  # menyuni asosiy bot ko'rsatadi
        return False
    if text == "Pul ishlash":
        await db.execute("insert into users(id) values($1) on conflict do nothing", uid)
        await step(uid, None)
        link = f"https://t.me/{(await tg('getMe'))['result']['username']}?start=r{uid}"
        refs = await db.fetchval("select refs from users where id=$1", uid)
        await send(uid, f"💸 Pul ishlash\n\n🔗 Referal havolangiz:\n{link}\n\n🎁 1 ta referal uchun: {BONUS} so‘m\n"
                        f"👥 Sizning takliflaringiz: {refs} ta",
                   [[b("🎟 Promo kod", "promo:"),
                     {"text": "📤 Ulashish", "url": "https://t.me/share/url?url=" + quote(link), "style": "success"}],
                    [b("Orqaga", "home:", "danger")]])
        return True
    if text == "/admin" and uid == admin:
        await step(uid, None)
        await send(uid, "Admin panel", [[{"text": "Admin web ilova", "web_app": {"url": (os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("BASE_URL", "")) + "/adm"}, "style": "success"}],
                                        [b("Statistika", "adm:stat"), b("Xabar yuborish", "x:cast")],
                                        [b("Balans", "adm:bal", "success"), b("Promo yaratish", "adm:code", "success")],
                                        [b("Foydalanuvchi", "x:user"), b("Bitta odamga xabar", "x:msg")],
                                        [b("Botlar", "x:bots"), b("Bot qidirish", "x:bot")],
                                        [b("Cheklar", "x:checks"), b("Promolar", "x:promos")],
                                        [b("Top referallar", "x:top"), b("CSV eksport", "x:csv")],
                                        [b("Sozlamalar", "x:cfg", "success"), b("Texnik ishlar", "x:maint", "danger")],
                                        [b("Adminlar", "x:adms"), b("Bloklash", "adm:block", "danger")]])
        return True
    state = await db.fetchval("select step from users where id=$1", uid) or ""
    if text in ("Bot yaratish", "Kabinet", "Pul kiritish", "Murojaat") or not (state == "promo" or state.startswith("ad:")):
        return False
    if state == "promo":
        await step(uid, None)
        got = await redeem(db, text.upper(), uid)
        await send(uid, f"Qabul qilindi: +{got} so‘m" if got else "Kod noto‘g‘ri, tugagan yoki ishlatilgan.")
        return True
    if uid != admin:
        return False
    await step(uid, None)
    kind, p = state[3:], text.split()
    number = lambda s: re.fullmatch(r"-?\d{1,15}", s)
    if kind == "cast":
        await send(uid, "Shu xabar hammaga yuborilsinmi?", [[b("Ha", f"send:{m['message_id']}", "success"), b("Yo‘q", "home:", "danger")]])
    elif kind == "bal" and len(p) == 2 and all(map(number, p)):
        ok = await db.fetchval("update users set balance=balance+$2 where id=$1 returning id", int(p[0]), int(p[1]))
        await send(uid, "Balans yangilandi." if ok else "ID topilmadi.")
    elif kind == "block" and len(p) == 1 and number(p[0]):
        now = await db.fetchval("update users set blocked=not blocked where id=$1 returning blocked", int(p[0]))
        await send(uid, "ID topilmadi." if now is None else "Bloklandi." if now else "Blokdan chiqarildi.")
    elif kind == "code" and len(p) == 3 and number(p[1]) and number(p[2]) and int(p[1]) > 0 and int(p[2]) > 0:
        ok = await db.fetchval("insert into promos values($1,$2,$3) on conflict do nothing returning code",
                               p[0].upper(), int(p[1]), int(p[2]))
        await send(uid, "Promo kod yaratildi." if ok else "Bunday kod bor.")
    else:
        await send(uid, "Format noto‘g‘ri. /admin dan qayta tanlang.")
    return True
