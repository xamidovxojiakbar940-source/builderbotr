"""PHP botlar: har bir xabar uchun skript alohida ishga tushadi."""
import asyncio, json, logging, os, shutil
from pathlib import Path

ENTRY = {k: "index.php" for k in ("nomer", "anonim", "kino", "ref", "muzika")}
ROOT = Path(__file__).parent.resolve() / "bots_php"
fast, slow = asyncio.Semaphore(8), asyncio.Semaphore(2)
tasks = set()

def prepare(row):
    """Fayllarga yozadigan botlar uchun har biriga alohida ishchi papka."""
    app = ROOT.parent / "data" / str(row["id"]) / "app"
    if not (app / "index.php").exists():
        shutil.copytree(ROOT / row["type"], app, dirs_exist_ok=True)
        shutil.copy(ROOT / "db.php", app)
        for d in ("set", "games", "admin", "data", "step", "bot", "user", "tizim", "stat"):
            (app / d).mkdir(exist_ok=True)
    return app

async def cron(app):
    while True:
        try:
            for row in await app.db.fetch("select * from bots where type='ref' and active and not banned"):
                dispatch(row, {}, app.URL, cron="send")
        except Exception:
            logging.exception("PHP cron xatosi")
        await asyncio.sleep(60)

def dispatch(row, update, url, payhook=False, cron=""):
    task = asyncio.create_task(run(row, update, url, payhook, cron))
    tasks.add(task); task.add_done_callback(tasks.discard)

async def run(row, update, url, payhook, cron=""):
    # asosiy bot sirlari PHP'ga berilmaydi
    env = {k: os.environ[k] for k in ("PATH", "MYSQL_HOST", "MYSQL_PORT", "MYSQL_USER", "MYSQL_PASSWORD", "MYSQL_SSL")
           if k in os.environ}
    env.update(BOT_TOKEN=row["token"], ADMIN_ID=str(row["owner"]), MYSQL_DB=f"bot_{row['id']}",
               PAYHOOK_URL=f"{url}/child/{row['id']}?payhook=1", PAYHOOK="1" if payhook else "", CRON=cron)
    home = prepare(row)
    async with (fast if row.get("pro") else slow):
        p = await asyncio.create_subprocess_exec("php", ENTRY[row["type"]], cwd=home, env=env,
                                                 stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.STDOUT)
        try:
            out, _ = await asyncio.wait_for(p.communicate(json.dumps(update).encode()), 180)
            if p.returncode or b"rror" in out:
                logging.error("PHP bot %s: %s", row["id"], out[-600:].decode(errors="replace"))
        except asyncio.TimeoutError:
            p.kill()
