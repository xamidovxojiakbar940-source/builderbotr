"""Foydalanuvchi va admin web app uchun API."""
import asyncio, hashlib, hmac, json, time
from urllib.parse import parse_qsl
from aiohttp import web
import admin, extra, plan, style

def auth(token, init):
    data = dict(parse_qsl(str(init)))
    sign = data.pop("hash", "")
    line = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(key, line.encode(), hashlib.sha256).hexdigest(), sign) \
            or time.time() - int(data.get("auth_date", 0)) > 86400:
        raise web.HTTPForbidden()
    return json.loads(data["user"])["id"]

async def admin_action(app, act, x):
    db, boss = app.db, app.ADMIN
    num = lambda k: int(str(x.get(k, "")).strip())
    if act == "balance":
        ok = await db.fetchval("update users set balance=balance+$2 where id=$1 returning id", num("id"), num("sum"))
        return "Balans yangilandi." if ok else "ID topilmadi."
    if act == "block":
        v = await db.fetchval("update users set blocked=not blocked where id=$1 returning blocked", num("id"))
        return "ID topilmadi." if v is None else "Bloklandi." if v else "Blokdan chiqarildi."
    if act == "check":
        status = "ok" if x.get("ok") else "no"
        uid = await db.fetchval(
            "with p as (update payments set status=$2 where ref=$1 and status='wait' returning uid,amount,status) "
            "update users set balance=balance+case when p.status='ok' then p.amount else 0 end "
            "from p where users.id=p.uid returning users.id", x["ref"], status)
        if uid:
            await app.tg(app.TOKEN, "sendMessage", chat_id=uid, text="To‘lov tasdiqlandi." if x.get("ok") else "To‘lov rad etildi.")
        return "Bajarildi." if uid else "Allaqachon ko‘rilgan."
    if act == "ban":
        await db.execute("update bots set banned=not banned where id=$1", num("id"))
    elif act == "setting":
        key, value = str(x["key"]), str(x.get("value", "")).strip()
        allowed = set(admin.NAMES) | {f"{f}_{k}" for k in app.TEMPLATES for f in ("price", "daily")}
        if key not in allowed or (key not in ("card", "gram_wallet", "channels", "emoji_mode", "emoji_ids", "gram_min", "gram_max") and not (value.isdigit() and len(value) < 10)):
            return "Qiymat noto‘g‘ri."
        await admin.save(app, key, value)
    elif act == "cast":
        text = str(x.get("text", "")).strip()[:4000]
        if not text or x.get("target") not in ("main", "child", "channels", "all"):
            return "Matn yozing."
        r = await app.tg(app.TOKEN, "sendMessage", chat_id=boss, text=text)  # nusxa manbai
        if not r["ok"]:
            return "Yuborilmadi."
        draft = {"id": r["result"]["message_id"], "text": text, "entities": []}
        task = asyncio.create_task(admin.cast(app, x["target"], draft))
        admin.tasks.add(task); task.add_done_callback(admin.tasks.discard)
        return "Tarqatish boshlandi."
    return "Saqlandi."

def routes(app):
    async def index(req):
        return web.FileResponse("app.html")

    async def api(req):
        x, db = await req.json(), app.db
        uid = auth(app.TOKEN, x.get("init"))
        is_admin, act, msg = uid == app.ADMIN, x.get("act", ""), ""
        if block := await admin.gate(app, uid):
            return web.json_response({"blocked": block[0]})
        if (await app.user(uid))["blocked"] and not is_admin:
            return web.json_response({"blocked": "Siz bloklangansiz."})
        try:
            if act == "create":
                msg = await app.create_bot(uid, x.get("type"), str(x.get("token", "")).strip())
            elif act == "extend":
                bot = await db.fetchrow("select id,type from bots where id=$1 and owner=$2", int(x["id"]), uid)
                cost = app.TEMPLATES[bot["type"]]["daily"] * 7 if bot else 0
                done = bot and await db.fetchval(
                    "with p as (update users set balance=balance-$3 where id=$2 and balance>=$3 returning id) "
                    "update bots set active=true, paid_until=greatest(paid_until,now())+interval '7 days' "
                    "from p where bots.id=$1 and bots.owner=p.id returning bots.id", bot["id"], uid, cost)
                msg = "7 kunga uzaytirildi." if done else "Balans yetarli emas."
            elif act == "pro":
                msg = await plan.buy(db, uid)
            elif act == "promo":
                got = await extra.redeem(db, str(x.get("code", "")).strip().upper(), uid)
                msg = f"+{got} so‘m" if got else "Kod noto‘g‘ri, tugagan yoki ishlatilgan."
            elif act and is_admin:
                msg = await admin_action(app, act, x)
        except (KeyError, ValueError, TypeError):
            msg = "Ma’lumot noto‘g‘ri."
        me = await app.user(uid)
        name = (await app.tg(app.TOKEN, "getMe")).get("result", {}).get("username", "")
        rows = lambda r: [{k: (str(v) if k in ("id", "uid") else v) for k, v in dict(i).items()} for i in r]
        out = {"pro": await plan.is_pro(db, uid), "msg": msg, "balance": me["balance"], "refs": me["refs"], "bonus": extra.BONUS,
               "link": f"https://t.me/{name}?start=r{uid}", "templates": app.TEMPLATES,
               "bots": rows(await db.fetch("select id,username,active and not banned as active,"
                                           "to_char(paid_until,'DD.MM.YYYY') as until from bots where owner=$1", uid))}
        if is_admin:
            stats = await db.fetchrow("select (select count(*) from users) users,(select count(*) from bots) bots,"
                                      "(select coalesce(sum(balance),0)::bigint from users) money")
            keys = dict(admin.NAMES)
            keys.update({f"{f}_{k}": f"{t['name']}: {f}" for k, t in app.TEMPLATES.items() for f in ("price", "daily")})
            out["admin"] = {"emoji": style.mode, "stats": dict(stats), "keys": keys,
                "checks": rows(await db.fetch("select ref,uid,amount from payments where status='wait' limit 20")),
                "bots": rows(await db.fetch("select id,username,banned from bots order by created_at desc limit 30"))}
        return web.json_response(out)

    return [web.get("/", index), web.post("/api", api)]
