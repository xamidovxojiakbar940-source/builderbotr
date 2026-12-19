"""Tariflar: Oddiy va Pro."""
from extra import b

LIMITS = {False: (3, 1), True: (10, 3)}   # (bot soni, tekin botlar soni)
PRICE, DAYS = 50000, 30

async def is_pro(db, uid):
    return bool(await db.fetchval("select pro_until>now() from users where id=$1", uid))

async def check_new(db, uid):
    """(xato, tekin_mi): yangi bot ochish mumkinmi va u tekin bo'ladimi."""
    max_bots, max_free = LIMITS[await is_pro(db, uid)]
    n, free = await db.fetchrow("select count(*), count(*) filter (where free) from bots where owner=$1", uid)
    if n >= max_bots:
        return f"Bot limiti tugadi ({max_bots} ta)." + ("" if max_bots > 3 else " Pro tarifda 10 tagacha bot ochasiz."), False
    return None, free < max_free

async def free_ok(db, bot):
    """Tekin bot hali ham tekin turish huquqiga egami (Pro tugagan bo'lishi mumkin)."""
    limit = LIMITS[await is_pro(db, bot["owner"])][1]
    rows = await db.fetch("select id from bots where owner=$1 and free order by created_at limit $2", bot["owner"], limit)
    return bot["id"] in {r["id"] for r in rows}

async def buy(db, uid):
    ok = await db.fetchval(
        "update users set balance=balance-$2, pro_until=greatest(coalesce(pro_until,now()),now())+make_interval(days=>$3) "
        "where id=$1 and balance>=$2 returning id", uid, PRICE, DAYS)
    return f"Pro tarif {DAYS} kunga yoqildi." if ok else f"Balans yetarli emas. Kerak: {PRICE} so‘m."

async def handle(db, tg, u):
    c = u.get("callback_query")
    if not c or not c["data"].startswith("plan:"):
        return False
    uid, act = c["from"]["id"], c["data"][5:]
    await tg("answerCallbackQuery", callback_query_id=c["id"])
    if act == "buy":
        text, rows = await buy(db, uid), None
    else:
        until = await db.fetchval("select pro_until from users where id=$1", uid)
        now = "Pro" if await is_pro(db, uid) else "Oddiy"
        text = (f"Sizning tarifingiz: {now}\n\nODDIY: 3 tagacha bot, 1 ta tekin bot, botlar sekinroq ishlaydi.\n"
                f"PRO: 10 tagacha bot, 3 ta tekin bot, botlar tezroq ishlaydi (birinchi navbatda).\n\n"
                f"Pro narxi: {PRICE} so‘m / {DAYS} kun" + (f"\nPro {until:%d.%m.%Y} gacha." if until else ""))
        rows = [[b("Pro olish", "plan:buy", "success")]]
    await tg("sendMessage", chat_id=uid, text=text, **({"reply_markup": {"inline_keyboard": rows}} if rows else {}))
    return True
