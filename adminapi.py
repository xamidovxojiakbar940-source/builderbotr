"""Admin web ilova (/adm) uchun API. Faqat adminlar kira oladi."""
import json
from aiohttp import web
import admin, extra, pay, plan, style, webapi

LABELS = {"price": "Yaratish narxi", "daily": "Kunlik to‘lov"}
GROUPS = [("Narxlar", ["pro_price", "free_days", "ref_bonus"]), ("To‘lov", ["card", "star_rate", "gram_rate", "gram_min", "gram_max", "gram_wallet"]),
          ("Boshqa", ["channels", "emoji_mode", "emoji_ids"])]

async def current(app):
    saved = {r["key"]: r["value"] for r in await app.db.fetch("select * from settings")}
    vals = {"pro_price": plan.PRICE, "free_days": app.FREE_DAYS, "ref_bonus": extra.BONUS, "card": pay.CARD,
            "star_rate": pay.STAR_RATE, "gram_rate": pay.GRAM_RATE, "gram_wallet": pay.GRAM_WALLET,
            "gram_min": pay.GRAM_MIN, "gram_max": pay.GRAM_MAX,
            "channels": " ".join(admin.channels), "emoji_mode": style.mode, "emoji_ids": saved.get("emoji_ids", "")}
    groups = [{"title": t, "items": [{"key": k, "label": admin.NAMES.get(k, k), "value": str(vals[k] or "")} for k in keys]}
              for t, keys in GROUPS]
    groups.insert(1, {"title": "Bot turlari", "items": [
        {"key": f"{f}_{k}", "label": f"{t['name']}: {LABELS[f].lower()}", "value": str(t[f])}
        for k, t in app.TEMPLATES.items() for f in ("price", "daily")]})
    return groups

async def act(app, x):
    db, a, num = app.db, x["act"], (lambda k: int(str(x.get(k, "")).strip()))
    send = lambda uid, text: app.tg(app.TOKEN, "sendMessage", chat_id=uid, text=text)
    if a == "user_pro":
        days = num("days")
        await db.execute("update users set pro_until=case when $2=0 then null else "
                         "greatest(coalesce(pro_until,now()),now())+make_interval(days=>$2) end where id=$1", num("id"), days)
        return "Pro yangilandi."
    if a == "user_msg":
        r = await send(num("id"), str(x["text"])[:4000]); return "Yuborildi." if r["ok"] else "Yuborilmadi."
    if a == "bot_stop":
        r = await db.fetchrow("update bots set banned=true where id=$1 returning username,owner", num("id"))
        if r:
            await send(r["owner"], f"Botingiz @{r['username']} to‘xtatildi.\nSabab: {str(x.get('reason', ''))[:500]}")
        return "To‘xtatildi, egasiga sabab yuborildi."
    if a == "bot_start":
        await db.execute("update bots set banned=false where id=$1", num("id")); return "Yoqildi."
    if a == "bot_gift":
        await db.execute("update bots set active=true, paid_until=greatest(paid_until,now())+interval '7 days' where id=$1", num("id"))
        return "7 kun qo‘shildi."
    if a == "bot_del":
        if token := await db.fetchval("select token from bots where id=$1", num("id")):
            await app.tg(token, "deleteWebhook")
            for t, c in (("kv", "bot_id"), ("logins", "bot_id"), ("bots", "id")):
                await db.execute(f"delete from {t} where {c}=$1", num("id"))
        return "O‘chirildi."
    if a == "stars_link":
        n = num("stars")
        if not 1 <= n <= 10000:
            return "Star soni 1 dan 10000 gacha."
        r = await app.tg(app.TOKEN, "createInvoiceLink", title="Balans to‘ldirish", description=f"{n * pay.STAR_RATE} so‘m",
                         payload="topup", currency="XTR", prices=[{"label": "Stars", "amount": n}])
        return r["result"] if r["ok"] and isinstance(r["result"], str) else "Havola yaratilmadi."
    if a == "promo_add":
        ok = await db.fetchval("insert into promos values($1,$2,$3) on conflict do nothing returning code",
                               str(x["code"]).strip().upper(), num("amount"), num("uses"))
        return "Promo yaratildi." if ok else "Bunday kod bor."
    if a == "promo_del":
        await db.execute("update promos set uses=0 where code=$1", str(x["code"])); return "O‘chirildi."
    if a == "maint":
        await admin.save(app, "maintenance", "0" if admin.maintenance else "1")
        return "Texnik ishlar: " + ("yoqildi" if admin.maintenance else "o‘chirildi")
    if a == "brand":
        name, about = str(x.get("name", "")).strip()[:64], str(x.get("about", "")).strip()[:512]
        if name:
            r = await app.tg(app.TOKEN, "setMyName", name=name)
            if not r["ok"]:
                return "Nom o‘zgarmadi (Telegram qisqa vaqtda ko‘p o‘zgartirishga ruxsat bermaydi)."
            await admin.save(app, "brand_name", name)
        if about:
            await app.tg(app.TOKEN, "setMyDescription", description=about)
        return "Saqlandi."
    if a in ("admin_add", "admin_del"):
        if x["uid"] != int(app.ADMIN):
            return "Faqat asosiy admin."
        raw = str(x.get("who", "")).strip()
        who = int(raw) if raw.isdigit() else await db.fetchval("select id from users where username=$1", raw.lstrip("@").lower())
        if not who or who == int(app.ADMIN):
            return "Foydalanuvchi topilmadi."
        if a == "admin_add":
            await db.execute("insert into admins values($1) on conflict do nothing", who); app.ADMINS.add(who)
            await send(who, "Siz admin qilindingiz.")
        else:
            await db.execute("delete from admins where id=$1", who); app.ADMINS.discard(who)
        return "Bajarildi."
    return await webapi.admin_action(app, a, x)   # balans, blok, chek, sozlama, tarqatish

async def view(app, x):
    db, v, q = app.db, x.get("view"), str(x.get("q", "")).strip().lstrip("@").lower()
    rows = lambda r: [{k: (str(i) if k in ("id", "owner", "uid") else (i.isoformat() if hasattr(i, "isoformat") else i))
                       for k, i in dict(row).items()} for row in r]
    if v == "dash":
        s = await db.fetchrow(
            "select (select count(*) from users) users,(select count(*) from users where created_at>now()-interval '1 day') today,"
            "(select count(*) from bots) bots,(select count(*) from bots where active and not banned) active,"
            "(select count(*) from users where pro_until>now()) pro,(select coalesce(sum(balance),0)::bigint from users) money,"
            "(select coalesce(sum(amount),0)::bigint from payments where status='ok') paid,"
            "(select count(*) from payments where status='wait') checks")
        types = await db.fetch("select type, count(*)::int n from bots group by type order by n desc")
        return {"brand": admin.brand, "stats": dict(s), "types": [{"name": app.TEMPLATES.get(t["type"], {}).get("name", t["type"]), "n": t["n"]} for t in types]}
    if v == "users":
        r = await db.fetch("select u.id,u.username,u.balance,u.refs,u.blocked,u.pro_until,(select count(*) from bots b where b.owner=u.id)::int bots "
                           "from users u where $1='' or u.id::text=$1 or u.username like $1||'%' order by u.created_at desc limit 25", q)
        return {"users": rows(r)}
    if v == "bots":
        r = await db.fetch("select b.id,b.username,b.owner,b.type,b.active,b.banned,b.free,b.paid_until,u.username owner_name from bots b "
                           "join users u on u.id=b.owner where $1='' or b.username ilike $1||'%' or b.owner::text=$1 or u.username like $1||'%' "
                           "order by b.created_at desc limit 30", q)
        return {"bots": rows(r), "names": {k: t["name"] for k, t in app.TEMPLATES.items()}}
    if v == "money":
        return {"star_rate": pay.STAR_RATE, "checks": rows(await db.fetch("select ref,uid,amount from payments where status='wait' limit 30")),
                "promos": rows(await db.fetch("select code,amount,uses from promos where uses>0 order by code limit 50"))}
    if v == "settings":
        ids = await db.fetch("select id from admins")
        return {"groups": await current(app), "maintenance": admin.maintenance, "brand": admin.brand,
                "admins": [str(app.ADMIN)] + [str(r["id"]) for r in ids]}
    return {}

def routes(app):
    async def page(req):
        return web.FileResponse("admin.html")

    async def api(req):
        x = await req.json()
        uid = webapi.auth(app.TOKEN, x.get("init"))
        if uid not in app.ADMINS:
            raise web.HTTPForbidden()
        x["uid"] = uid
        try:
            msg = await act(app, x) if x.get("act") else ""
            link = msg if msg.startswith("https://") else ""
            out = await view(app, x) if x.get("view") else {}
        except (KeyError, ValueError, TypeError):
            return web.json_response({"msg": "Ma’lumot noto‘g‘ri."})
        return web.json_response({"msg": "" if link else msg, "link": link, **out})

    return [web.get("/adm", page), web.post("/adm-api", api)]
