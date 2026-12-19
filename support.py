"""Online murojaat: foydalanuvchi yozadi, admin "Javob berish" orqali javob qaytaradi."""
from extra import b

MENU = ("/start", "/admin", "Bot yaratish", "Kabinet", "Pul kiritish", "Pul ishlash")

async def handle(app, u):
    db, admin = app.db, app.ADMIN
    async def tg(method, **d):
        return await app.tg(app.TOKEN, method, **d)
    async def send(chat, text, rows=None):
        kb = {"reply_markup": {"inline_keyboard": rows}} if rows else {}
        await tg("sendMessage", chat_id=chat, text=text, **kb)
    async def step(uid, value):
        await db.execute("insert into users(id,step) values($1,$2) on conflict(id) do update set step=$2", uid, value)

    if c := u.get("callback_query"):
        act, _, arg = c["data"].partition(":")
        if act != "reply" or c["from"]["id"] != admin:
            return False
        await tg("answerCallbackQuery", callback_query_id=c["id"])
        await step(admin, "reply:" + arg)
        await send(admin, "Javobingizni yozing:")
        return True
    m = u.get("message")
    if not m or m["chat"]["type"] != "private" or "successful_payment" in m:
        return False
    uid, text = m["from"]["id"], m.get("text", "")
    if text == "Murojaat":
        await step(uid, "support")
        await send(uid, "Murojaatingizni yozing, adminga yuboriladi.")
        return True
    state = await db.fetchval("select step from users where id=$1", uid) or ""
    if text in MENU or not (state == "support" or (uid == admin and state.startswith("reply:"))):
        return False
    await step(uid, None)
    if state == "support":
        await send(admin, f"Murojaat, ID {uid}", [[b("Javob berish", f"reply:{uid}", "success")]])
        await tg("copyMessage", chat_id=admin, from_chat_id=uid, message_id=m["message_id"])
        await send(uid, "Yuborildi. Javob shu bot orqali keladi.")
    else:
        r = await tg("copyMessage", chat_id=int(state[6:]), from_chat_id=admin, message_id=m["message_id"])
        await send(admin, "Javob yuborildi." if r["ok"] else "Yuborilmadi.")
    return True
