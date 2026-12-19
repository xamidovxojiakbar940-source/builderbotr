async def handle(bot, update):
    m = update.get("message")
    if not m or m["chat"]["type"] != "private":
        return
    chat, mid = m["chat"]["id"], m["message_id"]
    if m.get("text") == "/start":
        await bot.tg("sendMessage", chat_id=chat, text=f"{bot.name} botiga xush kelibsiz! Xabaringizni yozing.")
    elif chat == bot.admin and m.get("text") == "/stat":
        n = await bot.count("user:")
        await bot.tg("sendMessage", chat_id=chat, text=f"Foydalanuvchilar: {n}\nBloklanganlar: {await bot.count('ban:', '1')}")
    elif chat == bot.admin:
        to = await bot.get(f"map:{m.get('reply_to_message', {}).get('message_id')}")
        if to and m.get("text") in ("/ban", "/unban"):
            banned = m["text"] == "/ban"
            await bot.set(f"ban:{to}", "1" if banned else "0")
            await bot.tg("sendMessage", chat_id=chat, text="Bloklandi." if banned else "Blokdan chiqarildi.")
        elif to:
            await bot.tg("copyMessage", chat_id=int(to), from_chat_id=chat, message_id=mid)
    elif await bot.get(f"ban:{chat}") != "1":
        r = await bot.tg("forwardMessage", chat_id=bot.admin, from_chat_id=chat, message_id=mid)
        if r["ok"]:
            await bot.set(f"map:{r['result']['message_id']}", str(chat))
