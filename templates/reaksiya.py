"""Avto reaksiya: bot kanalda admin bo'lsa, har bir postga o'zi reaksiya qo'yadi."""
import random

# Telegram botlarga ruxsat bergan reaksiyalar (😂 o'rniga 🤣 qo'yiladi)
ALLOWED = set("👍👎❤🔥🥰👏😁🤔🤯😱🤬😢🎉🤩🤮💩🙏👌🕊🤡🥱🥴😍🐳🌚🌭💯🤣⚡🍌🏆💔🤨😐🍓🍾💋🖕😈😴😭🤓👻👀🎃🙈😇😨🤝✍🤗🫡🎅🎄☃💅🤪🗿🆒💘🙉🦄😘💊🙊😎👾🤷😡")
ALIAS = {"😂": "🤣"}
DEFAULT = "❤🤣😎👍👎"
HELLO = "Men faolman ✅\nMeni kanalda admin qilsangiz, har bir postga avto reaksiya bosaman."
HELP = ("\n\nReaksiyalarni tanlash: /emoji ❤ 🔥 👍\nHozirgilari: /emojilar\nKanallar: /kanallar\n"
        "Eslatma: Telegram botga ko‘pincha bitta postga bitta reaksiya qo‘yishga ruxsat beradi, shunda ro‘yxatdan tasodifiy biri tanlanadi.")

def parse(text):
    chars = [ALIAS.get(c, c) for c in text if c not in " ,\ufe0f\u200d"]
    return [c for c in dict.fromkeys(chars) if c in ALLOWED], [c for c in dict.fromkeys(chars) if c not in ALLOWED]

async def handle(bot, update):
    if cm := update.get("my_chat_member"):
        chat = cm["chat"]
        if chat["type"] == "channel":
            if cm["new_chat_member"]["status"] == "administrator":
                await bot.set(f"ch:{chat['id']}", chat.get("title", "kanal"))
                await bot.tg("sendMessage", chat_id=bot.admin, text=f"Kanal ulandi: {chat.get('title', '')}")
            else:
                await bot.delete(f"ch:{chat['id']}")
        return
    if post := update.get("channel_post"):
        ch = post["chat"]["id"]
        group = post.get("media_group_id")
        if group and await bot.get(f"grp:{ch}") == group:   # albomning faqat birinchi rasmiga
            return
        if group:
            await bot.set(f"grp:{ch}", group)
        emojis = list(await bot.get("emoji") or DEFAULT)
        if await bot.get("multi") != "0":
            r = await bot.tg("setMessageReaction", chat_id=ch, message_id=post["message_id"],
                             reaction=[{"type": "emoji", "emoji": e} for e in emojis])
            if r["ok"]:
                return
            await bot.set("multi", "0")   # ko'p reaksiya ruxsat etilmadi, endi bittadan
        for e in random.sample(emojis, len(emojis)):   # kanal ba'zi emojilarni o'chirgan bo'lishi mumkin
            if (await bot.tg("setMessageReaction", chat_id=ch, message_id=post["message_id"],
                             reaction=[{"type": "emoji", "emoji": e}]))["ok"]:
                break
        return
    m = update.get("message")
    if not m or m["chat"]["type"] != "private":
        return
    chat, text = m["chat"]["id"], m.get("text", "")
    cmd, _, arg = text.partition(" ")
    if chat != bot.admin:
        reply = HELLO
    elif cmd == "/emoji":
        good, bad = parse(arg)
        if good:
            await bot.set("emoji", "".join(good)); await bot.set("multi", "1")
        reply = ("Saqlandi: " + " ".join(good) if good else "Ruxsat etilgan emoji topilmadi.") + \
                (f"\nRuxsat yo‘q: {' '.join(bad)}" if bad else "")
    elif cmd == "/emojilar":
        reply = "Hozirgi reaksiyalar: " + " ".join(await bot.get("emoji") or DEFAULT)
    elif cmd == "/kanallar":
        reply = "Kanallar:\n" + ("\n".join(await bot.list("ch:")) or "hali yo‘q")
    else:
        reply = HELLO + HELP
    await bot.tg("sendMessage", chat_id=chat, text=reply)
