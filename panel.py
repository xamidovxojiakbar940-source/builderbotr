"""Brauzer (PC) uchun Bir martalik kirish va bot paneli."""
import hashlib, secrets
from aiohttp import web

DAYS = 7

def digest(key):
    return hashlib.sha256(key.encode()).hexdigest()

async def new_login(db, url, bot_id, uid):
    """Bir martalik kod va havola, 5 daqiqa. Bazada faqat hashlar turadi."""
    key = secrets.token_urlsafe(24)
    code = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ") for _ in range(2)) + f"{secrets.randbelow(10**6):06}"
    await db.execute("delete from logins where (bot_id=$1 and uid=$2) or expires<now()", bot_id, uid)
    await db.execute("insert into logins(hash,bot_id,uid,expires,code_hash) values($1,$2,$3,now()+interval '5 minutes',$4)",
                     digest(key), bot_id, uid, digest(code))
    return code, f"{url}/panel#{key}"

async def exchange(db, body):
    """Kod yoki havolani 30 daqiqalik sessiyaga almashtiradi (faqat bir marta)."""
    if body.get("link"):
        row = await db.fetchrow("delete from logins where hash=$1 and code_hash is not null and expires>now() "
                                "returning bot_id,uid", digest(str(body["link"])))
    else:
        uid, code = str(body.get("uid", "")).strip(), str(body.get("code", "")).strip().upper()
        if not (uid.isdigit() and len(uid) < 16):
            return None
        # har urinish sanaladi, 5 tadan keyin kod ishlamaydi
        await db.execute("update logins set tries=tries+1 where uid=$1 and code_hash is not null", int(uid))
        row = await db.fetchrow("delete from logins where uid=$1 and code_hash=$2 and tries<=5 and expires>now() "
                                "returning bot_id,uid", int(uid), digest(code))
    if not row:
        return None
    session = secrets.token_urlsafe(24)
    await db.execute("insert into logins(hash,bot_id,uid,expires) values($1,$2,$3,now()+interval '30 minutes')",
                     digest(session), row["bot_id"], row["uid"])
    return session

def routes(get_db, templates):
    async def page(req):
        return web.FileResponse("panel.html")

    async def api(req):
        db, body = get_db(), await req.json()
        if "link" in body or "code" in body:
            session = await exchange(db, body)
            if not session:
                raise web.HTTPForbidden()
            return web.json_response({"session": session})
        bot = await db.fetchrow(
            "select b.* from logins l join bots b on b.id=l.bot_id and b.owner=l.uid "
            "where l.hash=$1 and l.code_hash is null and l.expires>now()", digest(str(body.get("key", ""))))
        if not bot:
            raise web.HTTPForbidden()
        daily, msg = templates[bot["type"]]["daily"], ""
        if body.get("extend"):
            done = await db.fetchval(
                "with p as (update users set balance=balance-$3 where id=$2 and balance>=$3 returning id) "
                "update bots set active=true, paid_until=greatest(paid_until,now())+make_interval(days=>$4) "
                "from p where bots.id=$1 and bots.owner=p.id returning bots.id", bot["id"], bot["owner"], daily * DAYS, DAYS)
            msg = "Uzaytirildi." if done else "Balans yetarli emas."
            bot = await db.fetchrow("select * from bots where id=$1", bot["id"])
        return web.json_response({"msg": msg, "name": bot["name"], "username": bot["username"],
            "type": templates[bot["type"]]["name"], "active": bot["active"], "daily": daily,
            "until": bot["paid_until"].isoformat(),
            "balance": await db.fetchval("select balance from users where id=$1", bot["owner"])})

    return [web.get("/panel", page), web.post("/panel-api", api)]
