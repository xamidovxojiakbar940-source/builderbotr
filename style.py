"""Asosiy bot emoji rejimi: premium, oddiy yoki emojisiz."""
import re

mode, ids = "oddiy", {}   # ids: {"💸": "custom_emoji_id"}
BUTTONS = {"Bot yaratish": "🤖", "Kabinet": "🗂", "Pul kiritish": "💳", "Pul ishlash": "💸",
           "Murojaat": "💬", "Web ilova": "🌐"}
EMOJI = re.compile("(?:[\U0001F000-\U0001FAFF\u2300-\u23FF\u2600-\u27BF\u2B00-\u2BFF][\uFE0F\u200D]*)+ ?")

def clean(text):
    return EMOJI.sub("", text).strip()

def button(b):
    b = dict(b)
    name = clean(b["text"])
    found = EMOJI.match(b["text"])
    icon = found[0].strip() if found else BUTTONS.get(name)
    if mode == "yoq" or not icon:
        b["text"] = name if mode == "yoq" else b["text"]
    elif mode == "premium" and icon in ids:
        b["text"], b["icon_custom_emoji_id"] = name, ids[icon]
    else:
        b["text"] = f"{icon} {name}"
    return b

def apply(data):
    """Yuborilayotgan xabar matni va tugmalarini rejimga moslaydi."""
    data = dict(data)
    if markup := data.get("reply_markup"):
        data["reply_markup"] = {k: [[button(x) for x in row] for row in v] if k in ("keyboard", "inline_keyboard") else v
                                for k, v in markup.items()}
    text = data.get("text")
    if text and "entities" not in data:
        if mode == "yoq":
            data["text"] = EMOJI.sub("", text) or text
        elif mode == "premium" and ids:
            if data.get("parse_mode") != "HTML":
                text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                data["parse_mode"] = "HTML"
            for char, eid in ids.items():
                text = text.replace(char, f'<tg-emoji emoji-id="{eid}">{char}</tg-emoji>')
            data["text"] = text
    return data
