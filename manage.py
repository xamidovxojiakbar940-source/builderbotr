"""Kabinet va bitta botni boshqarish paneli."""
import re
from datetime import timedelta, timezone
from html import escape
import panel

TZ = timezone(timedelta(hours=5))
EXTEND_DAYS = 7
MENU = ("/start", "Bot yaratish", "Pul kiritish", "Murojaat")

def b(text, data, style="primary"):
    return {"text": text, "callback_data": data, "style": style}

async def handle(db, tg, u, ctx):
    templates, url, secret, call = ctx["templates"], ctx["url"], ctx["secret"], ctx["call"]

    async def send(chat, text, rows=None, **extra):
        if rows:
            extra["reply_markup"] = {"inline_keyboard": rows}
        await tg("sendMessage", chat_id=chat, text=text, **extra)

    async def step(uid, value):
        await db.execute("insert into users(id,step) values($1,$2) on conflict(id) do update set step=$2", uid, value)

    async def get(bid, uid):  # faqat o'z boti
        return await db.fetchrow("select * from bots where id=$1 and owner=$2", bid, uid)

    async def cabinet(uid):
        await step(uid, None)
        balance = await db.fetchval("select balance from users where id=$1", uid)
        rows = await db.fetch("select id,username from bots where owner=$1 order by created_at", uid)
        pro = await db.fetchval("select pro_until>now() from users where id=$1", uid)
        await send(uid, f"ID: {uid}\nBalans: {balance} so‘m\nTarif: {'Pro' if pro else 'Oddiy'}\nBotlaringiz: {len(rows)} ta",
                   [[b("@" + r["username"], f"b_open:{r['id']}")] for r in rows] + [[b("Pro tarif", "plan:info", "success")]])

    async def card(uid, bot):
        t, token = templates[bot["type"]], bot["token"]
        hidden = token.split(":")[0] + ":" + token.split(":")[1][:4] + "••••••••" + token[-4:]
        until = bot["paid_until"].astimezone(TZ)
        state = f"🟢 Faol, {until:%d.%m.%Y %H:%M} gacha" if bot["active"] else "🔴 To‘xtatilgan"
        i = bot["id"]
        await send(uid, f"✅ <b>@{escape(bot['username'])}</b>\n\nBot turi: {t['name']}\nHolati: {state}\n"
                        f"Kunlik to‘lov: {t['daily']} so‘m\nYaratilgan: {bot['created_at'].astimezone(TZ):%d.%m.%Y %H:%M}\n"
                        f"Token: <code>{hidden}</code>", [
            [{"text": "Web-panelda boshqarish", "web_app": {"url": url + "/"}, "style": "primary"}],
            [b("💻 Brauzer (PC) kirish kodi", f"b_pc:{i}")],
            [b(f"{EXTEND_DAYS} kunga uzaytirish", f"b_ext:{i}", "success"), b("Yangilash", f"b_open:{i}")],
            [b("Webhook tekshirish", f"b_hook:{i}"), b("Tokenni o‘zgartirish", f"b_token:{i}")],
            [b("Transfer qilish", f"b_move:{i}"), b("Botni o‘chirish", f"b_del:{i}", "danger")],
            [{"text": "Botga o‘tish", "url": f"https://t.me/{bot['username']}", "style": "success"},
             b("Orqaga", "b_back:0", "danger")]], parse_mode="HTML")

    async def set_hook(bid, token):
        kind = await db.fetchval("select type from bots where id=$1", bid)
        return (await ctx["hook"](bid, kind, token))["ok"]

    if c := u.get("callback_query"):
        act, _, arg = c["data"].partition(":")
        if not act.startswith("b_"):
            return False
        uid = c["from"]["id"]
        await tg("answerCallbackQuery", callback_query_id=c["id"])
        parts = arg.split(":")
        bid = int(parts[0])
        if act == "b_back":
            await cabinet(uid)
            return True
        bot = await get(bid, uid)
        if not bot:
            await send(uid, "Bot topilmadi.")
            return True
        await step(uid, None)
        if act == "b_open":
            await card(uid, bot)
        elif act == "b_pc":
            code, link = await panel.new_login(db, url, bid, uid)
            await send(uid, f"💻 <b>Brauzer (PC) orqali kirish</b>: @{escape(bot['username'])}\n\n"
                            f"🆔 Telegram ID: <code>{uid}</code>\n🔑 Bir martalik kod: <code>{code}</code>\n\n"
                            f"🔗 Tezkor kirish havolasi:\n<code>{link}</code>\n\n"
                            f"⏳ <i>5 daqiqa amal qiladi, 1 marta ishlatiladi. Hech kimga bermang!</i>\n"
                            f"Kod bilan kirish: {url}/panel",
                       [[{"text": "🌐 Brauzerda ochish", "url": link, "style": "success"}],
                        [b("↩️ Orqaga", f"b_open:{bid}", "danger")]], parse_mode="HTML", protect_content=True,
                       link_preview_options={"is_disabled": True})
        elif act == "b_ext":
            cost = templates[bot["type"]]["daily"] * EXTEND_DAYS
            # pul yechish va uzaytirish bitta so'rovda
            done = await db.fetchval(
                "with p as (update users set balance=balance-$3 where id=$2 and balance>=$3 returning id) "
                "update bots set active=true, paid_until=greatest(paid_until,now())+make_interval(days=>$4) "
                "from p where bots.id=$1 and bots.owner=p.id returning bots.id", bid, uid, cost, EXTEND_DAYS)
            await send(uid, f"Uzaytirildi, {cost} so‘m yechildi." if done else f"Balans yetarli emas. Kerak: {cost} so‘m.")
        elif act == "b_hook":
            r = await call(bot["token"], "getWebhookInfo")
            if r["ok"] and r["result"].get("url") == f"{url}/child/{bid}" and bot["type"] == "aloqa":
                await send(uid, f"Webhook joyida. Navbatda: {r['result'].get('pending_update_count', 0)} ta xabar.")
            else:
                ok = await set_hook(bid, bot["token"])
                await send(uid, "Webhook qayta ulandi." if ok else "Ulanmadi. Tokenni tekshiring.")
        elif act == "b_token":
            await step(uid, f"tk:{bid}")
            await send(uid, "Shu botning yangi tokenini yuboring:")
        elif act == "b_move":
            await step(uid, f"tr:{bid}")
            await send(uid, "Yangi egasining ID raqamini yuboring (u shu botda /start bosgan bo‘lishi kerak):")
        elif act == "b_del":
            await send(uid, f"@{bot['username']} o‘chirilsinmi? Ma’lumotlari ham o‘chadi, pul qaytmaydi.",
                       [[b("Ha, o‘chirish", f"b_delyes:{bid}", "danger"), b("Yo‘q", f"b_open:{bid}")]])
        elif act == "b_delyes":
            await call(bot["token"], "deleteWebhook")
            await db.execute("delete from kv where bot_id=$1", bid)
            await db.execute("delete from logins where bot_id=$1", bid)
            await db.execute("delete from bots where id=$1 and owner=$2", bid, uid)
            await send(uid, "Bot o‘chirildi.")
        elif act == "b_moveyes":
            new = int(parts[1])
            await db.execute("update bots set owner=$3 where id=$1 and owner=$2", bid, uid, new)
            await send(uid, "Bot o‘tkazildi.")
            await send(new, f"Sizga @{bot['username']} boti o‘tkazildi.")
        return True

    m = u.get("message")
    if not m or m["chat"]["type"] != "private":
        return False
    uid, text = m["from"]["id"], m.get("text", "").strip()
    if text == "Kabinet":
        await cabinet(uid)
        return True
    state = await db.fetchval("select step from users where id=$1", uid) or ""
    if text in MENU or not state.startswith(("tk:", "tr:")):
        return False
    kind, bid = state.split(":")
    bot = await get(int(bid), uid)
    await step(uid, None)
    if not bot:
        await send(uid, "Bot topilmadi.")
    elif kind == "tk":
        await tg("deleteMessage", chat_id=uid, message_id=m["message_id"])
        valid = re.fullmatch(rf"{bid}:[\w-]{{30,}}", text)
        if valid and (await call(text, "getMe"))["ok"] and await set_hook(bot["id"], text):
            await db.execute("update bots set token=$2 where id=$1", bot["id"], text)
            await send(uid, "Token yangilandi.")
        else:
            await send(uid, "Token mos kelmadi. Aynan shu botning tokeni kerak.")
    else:
        new = int(text) if re.fullmatch(r"\d{1,15}", text) else 0
        if new != uid and await db.fetchval("select 1 from users where id=$1", new):
            await send(uid, f"@{bot['username']} {new} ID ga o‘tkazilsinmi? Ortga qaytarib bo‘lmaydi.",
                       [[b("Ha, o‘tkazish", f"b_moveyes:{bid}:{new}", "danger"), b("Yo‘q", f"b_open:{bid}")]])
        else:
            await send(uid, "Bunday foydalanuvchi topilmadi.")
    return True
