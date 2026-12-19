# Builder bot (Python)

Telegram'da bot yaratish xizmati: bot, web ilova, admin web ilova (`/adm`), to'lovlar (karta, Stars, Gram).

## Ishga tushirish
1. **Supabase**: yangi loyiha, `Connect` -> `Session pooler` manzilini oling (`DATABASE_URL`).
2. **GitHub**: shu fayllarni yangi *private* repoga yuklang.
3. **Render**: `New` -> `Web Service` -> repo. Yengil to'plam: Language **Python**
   (Build `pip install -r requirements.txt`, Start `python main.py`). To'liq to'plam: Language **Docker**.
4. **Environment**: `BOT_TOKEN`, `ADMIN_ID`, `DATABASE_URL`.
   Ixtiyoriy: `CARD`, `STAR_RATE`, `GRAM_WALLET`, `GRAM_RATE`, `LOG_CHANNEL`, `REF_BONUS`.
5. UptimeRobot bilan `https://<app>.onrender.com/health` ni har 5 daqiqada tekshirtiring (bepul tarifda uxlab qolmasligi uchun).

Admin: botga `/admin` yozing.
