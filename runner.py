"""Tayyor Python botlarni (polling) har bir token uchun alohida jarayonda ishlatadi."""
import asyncio, logging, os, shutil, sys, time
from pathlib import Path

ROOT = Path(__file__).parent.resolve()
ENTRY = {"konkurs": "bot.py", "mafia": "main.py", "guruh": "bot.py", "emoji": "green.py", "smm": "bot.py"}
KINDS = tuple(ENTRY)
LIMIT = int(os.environ.get("MAX_PROCS") or 3)   # Render free: 512 MB RAM
procs = {}      # bot_id -> (jarayon, token)
started = {}    # bot_id -> oxirgi ishga tushirilgan vaqt

def code_dir(kind):
    """Og'ir botlar bitta arxivda turadi, birinchi ishga tushishda ochiladi."""
    z = ROOT / "bots_py" / f"{kind}.zip"
    if not z.exists():
        return ROOT / "bots_py" / kind
    d = ROOT / "data" / "_code" / kind
    if not d.exists():
        tmp = d.with_name(kind + ".tmp")
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.unpack_archive(z, tmp)
        tmp.rename(d)
    return d

async def launch(app, row, port):
    bid, kind = row["id"], row["type"]
    home = ROOT / "data" / str(bid)
    code = code_dir(kind)
    # asosiy bot sirlari (DATABASE_URL, BOT_TOKEN) bolaga o'tmaydi
    env = {k: os.environ[k] for k in ("PATH", "LANG", "HOME", "SYSTEMROOT") if k in os.environ}
    env.update(BOT_TOKEN=row["token"], ADMIN_IDS=str(row["owner"]), OWNER_IDS=str(row["owner"]),
               DB_PATH=str(home / "bot.db"), PORT=str(port), PYTHONUNBUFFERED="1",
               ADMIN_ID=str(row["owner"]), DATA_DIR=str(home / "data"), OUTPUT_DIR=str(home / "output"),
               LOCK_PORT=str(port + 100), OWNER_ID=str(row["owner"]))
    home.mkdir(parents=True, exist_ok=True)
    if kind == "mafia":  # bazasi kod yonida turadi, shuning uchun nusxa olinadi
        shutil.copytree(code, home / "app", dirs_exist_ok=True, ignore=shutil.ignore_patterns("assets", "data"))
        if not (home / "app" / "assets").exists():
            (home / "app" / "assets").symlink_to(code / "assets")
        code = home / "app"
    await app.tg(row["token"], "deleteWebhook")
    cwd = home if kind in ("guruh", "smm") else code   # guruh bazasini joriy papkaga yozadi
    return await asyncio.create_subprocess_exec(sys.executable, str(code / ENTRY[kind]), cwd=cwd, env=env)

def stop(bid):
    proc, _ = procs.pop(bid)
    if proc.returncode is None:
        proc.terminate()

async def supervise(app):
    try:
        while True:
            try:
                rows = await app.db.fetch("select b.id,b.type,b.token,b.owner from bots b join users u on u.id=b.owner "
                                          "where b.type=any($1::text[]) and b.active and not b.banned "
                                          "order by coalesce(u.pro_until>now(),false) desc, b.created_at", list(KINDS))
                want = {r["id"]: r for r in rows[:LIMIT]}
                for bid, (proc, token) in list(procs.items()):
                    if bid not in want or want[bid]["token"] != token or proc.returncode is not None:
                        stop(bid)
                for n, (bid, row) in enumerate(want.items()):
                    if bid not in procs and time.time() - started.get(bid, 0) > 60:
                        started[bid] = time.time()
                        used = {10100 + i for i in range(LIMIT)}
                        procs[bid] = (await launch(app, row, sorted(used)[n]), row["token"])
            except Exception:
                logging.exception("Bot jarayonlarini boshqarishda xato")
            await asyncio.sleep(10)
    finally:
        for bid in list(procs):
            stop(bid)
