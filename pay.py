import asyncio, logging, os, re, secrets

CARD = os.environ.get("CARD")                          # karta raqami va egasi
STAR_RATE = int(os.environ.get("STAR_RATE") or 500)    # 1 Star = 500 so'm
GRAM_WALLET = os.environ.get("GRAM_WALLET")
GRAM_RATE = int(os.environ.get("GRAM_RATE") or 50000)  # 0.1 Gram = 5000 so'm
GRAM_MIN, GRAM_MAX = 0.1, 1.0
MENU = ("/start", "Bot yaratish", "Kabinet", "Murojaat")

async def credit(db, ref, uid, amount):
    """Bitta to'lov (ref) balansga faqat bir marta qo'shiladi."""
    return await db.fetchval(
        "with p as (insert into payments values($1,$2,$3,'ok') on conflict do nothing returning uid,amount) "
        "update users set balance=balance+p.amount from p where users.id=p.uid returning users.id", ref, uid, amount)

async def handle(db, tg, u, admin):
    async def send(chat, text, buttons=None):
        kb = {"reply_markup": {"inline_keyboard": [buttons]}} if buttons else {}
        await tg("sendMessage", chat_id=chat, text=text, **kb)
    async def step(uid, value):
        await db.execute("insert into users(id,step) values($1,$2) on conflict(id) do update set step=$2", uid, value)
    b = lambda text, data: {"text": text, "callback_data": data}

    if q := u.get("pre_checkout_query"):
        await tg("answerPreCheckoutQuery", pre_checkout_query_id=q["id"], ok=q["currency"] == "XTR" and STAR_RATE > 0)
        return True

    if c := u.get("callback_query"):
        uid, (act, _, arg) = c["from"]["id"], c["data"].partition(":")
        if act not in ("pay", "ok", "no"):
            return False
        await tg("answerCallbackQuery", callback_query_id=c["id"])
        if act == "pay" and arg == "card" and CARD:
            await step(uid, "card"); await send(uid, "Qancha so‘m kiritasiz? Raqam yuboring.")
        elif act == "pay" and arg == "stars" and STAR_RATE:
            await step(uid, "stars"); await send(uid, f"Necha Star? 1 Star = {STAR_RATE} so‘m")
        elif act == "pay" and arg == "gram" and GRAM_WALLET and GRAM_RATE:
            await step(uid, "gram")
            await send(uid, f"Necha Gram solmoqchisiz? {GRAM_MIN:g} dan {GRAM_MAX:g} gacha son yozing.\n{GRAM_MIN:g} Gram = {int(GRAM_MIN * GRAM_RATE)} so‘m")
        elif uid == admin and act in ("ok", "no"):
            if act == "ok":
                who = await db.fetchval(
                    "with p as (update payments set status='ok' where ref=$1 and status='wait' returning uid,amount) "
                    "update users set balance=balance+p.amount from p where users.id=p.uid returning users.id", arg)
            else:
                who = await db.fetchval("update payments set status='no' where ref=$1 and status='wait' returning uid", arg)
            if who:
                await send(who, "To‘lov tasdiqlandi, balans to‘ldi." if act == "ok" else "To‘lov rad etildi. Adminga murojaat qiling.")
            await send(admin, "Bajarildi." if who else "Bu chek allaqachon ko‘rilgan.")
        return True

    m = u.get("message")
    if not m or m["chat"]["type"] != "private":
        return False
    uid, text = m["from"]["id"], m.get("text", "").strip()
    if p := m.get("successful_payment"):
        await step(uid, None)
        if await credit(db, p["telegram_payment_charge_id"], uid, p["total_amount"] * STAR_RATE):
            await send(uid, "Stars qabul qilindi, balans to‘ldi.")
        return True
    if text == "Pul kiritish":
        await step(uid, None)
        ways = [b(n, f"pay:{k}") for n, k, on in (("Karta", "card", CARD), ("Stars", "stars", STAR_RATE),
                ("Gram", "gram", GRAM_WALLET and GRAM_RATE)) if on]
        await send(uid, "To‘lov usulini tanlang." if ways else "To‘lov hozircha sozlanmagan.", ways or None)
        return True
    state = await db.fetchval("select step from users where id=$1", uid) or ""
    if text in MENU or not (state in ("card", "stars", "gram") or state.startswith("chek:")):
        return False
    if state == "gram":
        try:
            gram = float(text.replace(",", "."))
        except ValueError:
            gram = 0
        if not GRAM_MIN <= gram <= GRAM_MAX:
            await send(uid, f"{GRAM_MIN:g} dan {GRAM_MAX:g} gacha son yozing.")
            return True
        await step(uid, None)
        nano = round(gram * 10**9)
        link = f"https://app.tonkeeper.com/transfer/{GRAM_WALLET}?amount={nano}&text=u{uid}"
        await tg("sendMessage", chat_id=uid, text=f"{gram:g} Gram = {int(gram * GRAM_RATE)} so‘m.\nTo‘lov tugmasini bosing, summa va izoh o‘zi yoziladi. "
                 f"Pul tushgach balans 1-2 daqiqada avtomatik to‘ladi.\n\nHamyon: {GRAM_WALLET}\nIzoh: u{uid}",
                 reply_markup={"inline_keyboard": [[{"text": "💎 To‘lov qilish", "url": link, "style": "success"}]]})
        return True
    number = int(text) if re.fullmatch(r"[1-9]\d{0,7}", text) else 0
    if state == "card" and number:
        await step(uid, f"chek:{number}")
        await send(uid, f"{number} so‘mni shu kartaga o‘tkazing:\n{CARD}\n\nKeyin chek rasmini yuboring.")
    elif state == "stars" and 0 < number <= 100000:
        await step(uid, None)
        await tg("sendInvoice", chat_id=uid, title="Balans to‘ldirish", description=f"{number * STAR_RATE} so‘m",
                 payload=f"topup:{uid}", currency="XTR", prices=[{"label": "Stars", "amount": number}])
    elif state.startswith("chek:") and (m.get("photo") or m.get("document")):
        ref, amount = "card-" + secrets.token_hex(8), int(state[5:])
        await db.execute("insert into payments values($1,$2,$3,'wait')", ref, uid, amount)
        await tg("copyMessage", chat_id=admin, from_chat_id=uid, message_id=m["message_id"])
        await send(admin, f"ID {uid}: {amount} so‘m. Kartaga tushganini bankdan tekshiring.",
                   [b("Tasdiqlash", f"ok:{ref}"), b("Rad etish", f"no:{ref}")])
        await step(uid, None)
        await send(uid, "Chek adminga yuborildi.")
    else:
        await send(uid, "Chek rasmini yuboring." if state.startswith("chek:") else "To‘g‘ri raqam yuboring.")
    return True

async def watch_gram(db, tg, http):
    while True:
        if not (GRAM_WALLET and GRAM_RATE):
            await asyncio.sleep(60)
            continue
        try:
            async with http.get("https://toncenter.com/api/v2/getTransactions",
                                params={"address": GRAM_WALLET, "limit": "100"}) as r:
                data = await r.json()
            for t in data.get("result", []):
                msg = t.get("in_msg") or {}
                x = re.fullmatch(r"u(\d{1,15})", (msg.get("message") or "").strip())
                if not x:
                    continue
                uid = int(x[1])
                amount = int(msg["value"]) * GRAM_RATE // 10**9
                # faqat botdagi mavjud foydalanuvchiga
                if amount > 0 and await db.fetchval("select 1 from users where id=$1", uid) \
                        and await credit(db, "gram-" + t["transaction_id"]["hash"], uid, amount):
                    await tg("sendMessage", chat_id=uid, text=f"Gram qabul qilindi: +{amount} so‘m")
        except Exception:
            logging.exception("Gram tekshiruvi xatosi")
        await asyncio.sleep(60)
