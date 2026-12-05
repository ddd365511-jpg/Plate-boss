import asyncio, hashlib, hmac, json, os, random, re, sqlite3, time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice,
                           MenuButtonWebApp, Message, PreCheckoutQuery, WebAppInfo)

TOKEN = os.environ["BOT_TOKEN"]
WEBAPP_URL = os.environ["WEBAPP_URL"]          # https://твой-домен
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))     # твой Telegram ID (для /refund)
PORT = int(os.getenv("PORT", "8080"))
DB = os.getenv("DB_PATH", "plateboss.db")
HERE = os.path.dirname(os.path.abspath(__file__))

FREE_SPINS, VIP_SPINS, HOUR = 50, 200, 3600
NICK_COST = 1000  # лавров за повторную смену ника

# ---------- товары за Stars (amount в XTR) ----------
PRODUCTS = {
    "l300":  {"title": "300 лавров",  "desc": "300 доп. прокруток", "stars": 50,  "laurels": 300},
    "l1000": {"title": "1000 лавров", "desc": "1000 доп. прокруток", "stars": 150, "laurels": 1000},
    "l4000": {"title": "4000 лавров", "desc": "4000 доп. прокруток", "stars": 500, "laurels": 4000},
    "vip30": {"title": "VIP 30 дней", "desc": "200 прокруток в час и бонусы", "stars": 150, "vip_days": 30},
    "luck1": {"title": "Буст удачи 1 час", "desc": "Шанс редких номеров x3", "stars": 75, "luck_hours": 1},
}

# ---------- логика номеров ----------
LETTERS = "АВЕКМНОРСТУХ"
REGIONS = ["77", "99", "177", "197", "199", "777", "78", "98", "178", "50", "90", "150", "190",
           "750", "52", "152", "16", "116", "72", "196", "66", "74", "174", "23", "93", "123",
           "24", "124", "54", "154", "63", "163", "61", "161", "02", "102", "34", "134"]
MYTHIC_D = ["777", "001", "007", "999"]
EPIC_D = ["111", "222", "333", "444", "555", "666", "888"]
RARE_D = ["100", "200", "300", "500", "700", "900", "101", "202", "123", "321"]
SPECIAL = set(MYTHIC_D + EPIC_D + RARE_D)


def make_plate(rarity):
    L = lambda: random.choice(LETTERS)
    if rarity == "mythic":
        x = L()
        return x + random.choice(MYTHIC_D) + x + x
    if rarity == "epic":
        return L() + random.choice(EPIC_D) + L() + L()
    if rarity == "rare":
        return L() + random.choice(RARE_D) + L() + L()
    while True:
        d = f"{random.randint(0, 999):03d}"
        if d not in SPECIAL and len(set(d)) > 1:
            return L() + d + L() + L()


def roll(luck):
    w = {"common": 86.0, "rare": 11.0, "epic": 2.5, "mythic": 0.5}
    if luck:
        for k in ("rare", "epic", "mythic"):
            w[k] *= 3
    return random.choices(list(w), weights=list(w.values()))[0]


# ---------- база ----------
def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c


def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY, nick TEXT UNIQUE COLLATE NOCASE,
            laurels INTEGER DEFAULT 0, vip_until INTEGER DEFAULT 0, luck_until INTEGER DEFAULT 0,
            win_start INTEGER DEFAULT 0, used INTEGER DEFAULT 0,
            streak INTEGER DEFAULT 0, last_claim TEXT DEFAULT '', current TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS plates(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, plate TEXT, region TEXT,
            rarity TEXT, ts INTEGER);
        CREATE TABLE IF NOT EXISTS payments(
            charge_id TEXT PRIMARY KEY, user_id INTEGER, product TEXT, stars INTEGER, ts INTEGER);
        """)


def get(c, uid):
    c.execute("INSERT OR IGNORE INTO users(id) VALUES(?)", (uid,))
    return c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()


def window(u, now):
    if u["win_start"] and now - u["win_start"] >= HOUR:
        return 0, 0
    return u["used"], u["win_start"]


def state(c, uid):
    u = get(c, uid)
    now = int(time.time())
    vip = u["vip_until"] > now
    lim = VIP_SPINS if vip else FREE_SPINS
    used, ws = window(u, now)
    today = datetime.now(timezone.utc).date().isoformat()
    return {
        "nick": u["nick"], "laurels": u["laurels"], "vip": vip, "vip_left": max(0, u["vip_until"] - now),
        "luck_left": max(0, u["luck_until"] - now), "limit": lim, "left": max(0, lim - used),
        "reset": max(0, HOUR - (now - ws)) if ws else 0, "streak": u["streak"],
        "can_claim": u["last_claim"] != today, "current": json.loads(u["current"]) if u["current"] else None,
        "nick_cost": NICK_COST if u["nick"] else 0,
        "products": [{"key": k, "title": p["title"], "desc": p["desc"], "stars": p["stars"]}
                     for k, p in PRODUCTS.items()],
    }


def grant(c, uid, key):
    p, now = PRODUCTS[key], int(time.time())
    u = get(c, uid)
    if "laurels" in p:
        c.execute("UPDATE users SET laurels=laurels+? WHERE id=?", (p["laurels"], uid))
    if "vip_days" in p:
        c.execute("UPDATE users SET vip_until=? WHERE id=?",
                  (max(now, u["vip_until"]) + p["vip_days"] * 86400, uid))
    if "luck_hours" in p:
        c.execute("UPDATE users SET luck_until=? WHERE id=?",
                  (max(now, u["luck_until"]) + p["luck_hours"] * 3600, uid))


# ---------- авторизация мини-приложения ----------
def check_init(init_data):
    try:
        d = dict(parse_qsl(init_data, keep_blank_values=True))
        h = d.pop("hash", None)
        s = "\n".join(f"{k}={v}" for k, v in sorted(d.items()))
        key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(key, s.encode(), hashlib.sha256).hexdigest()
        if not h or not hmac.compare_digest(calc, h):
            return None
        if time.time() - int(d.get("auth_date", 0)) > 86400:
            return None
        return int(json.loads(d["user"])["id"])
    except Exception:
        return None


# ---------- API ----------
def me(c, uid, b):
    return state(c, uid)


def spin(c, uid, b):
    u = get(c, uid)
    now = int(time.time())
    used, ws = window(u, now)
    lim = VIP_SPINS if u["vip_until"] > now else FREE_SPINS
    laurels = u["laurels"]
    if used < lim:
        used += 1
        ws = ws or now
    elif laurels >= 1:
        laurels -= 1
    else:
        return {"error": "no_spins"}
    r = roll(u["luck_until"] > now)
    cur = json.dumps({"plate": make_plate(r), "region": random.choice(REGIONS), "rarity": r})
    c.execute("UPDATE users SET used=?, win_start=?, laurels=?, current=? WHERE id=?",
              (used, ws, laurels, cur, uid))
    return state(c, uid)


def keep(c, uid, b):
    u = get(c, uid)
    if not u["current"]:
        return {"error": "nothing"}
    p = json.loads(u["current"])
    c.execute("INSERT INTO plates(user_id,plate,region,rarity,ts) VALUES(?,?,?,?,?)",
              (uid, p["plate"], p["region"], p["rarity"], int(time.time())))
    c.execute("UPDATE users SET current='' WHERE id=?", (uid,))
    return state(c, uid)


def inventory(c, uid, b):
    rows = c.execute("SELECT plate,region,rarity FROM plates WHERE user_id=? ORDER BY id DESC LIMIT 200",
                     (uid,)).fetchall()
    return {"items": [dict(r) for r in rows]}


def claim(c, uid, b):
    u = get(c, uid)
    today = datetime.now(timezone.utc).date()
    if u["last_claim"] == today.isoformat():
        return {"error": "already"}
    yest = (today - timedelta(days=1)).isoformat()
    streak = u["streak"] + 1 if u["last_claim"] == yest else 1
    reward = 60 if streak % 30 == 0 else 19 if streak % 7 == 0 else 4
    c.execute("UPDATE users SET laurels=laurels+?, streak=?, last_claim=? WHERE id=?",
              (reward, streak, today.isoformat(), uid))
    return state(c, uid)


def set_nick(c, uid, b):
    n = str(b.get("nick", "")).strip()
    ok = re.fullmatch(r"[A-Za-z0-9_]{4,10}", n) and n.count("_") <= 1 and not re.fullmatch(r"[0-9_]+", n)
    if not ok:
        return {"error": "bad_nick"}
    u = get(c, uid)
    if u["nick"] and u["nick"].lower() == n.lower():
        return {"error": "same"}
    cost = NICK_COST if u["nick"] else 0
    if u["laurels"] < cost:
        return {"error": "no_laurels"}
    try:
        c.execute("UPDATE users SET nick=?, laurels=laurels-? WHERE id=?", (n, cost, uid))
    except sqlite3.IntegrityError:
        return {"error": "taken"}
    return state(c, uid)


async def invoice(c, uid, b):
    key = b.get("product")
    p = PRODUCTS.get(key)
    if not p:
        return {"error": "bad_product"}
    link = await bot.create_invoice_link(
        title=p["title"], description=p["desc"], payload=f"{uid}:{key}", currency="XTR",
        prices=[LabeledPrice(label=p["title"], amount=p["stars"])])
    return {"link": link}


def api(fn):
    async def handler(req):
        try:
            body = await req.json()
        except Exception:
            body = {}
        uid = check_init(body.get("initData", ""))
        if not uid:
            return web.json_response({"error": "auth"}, status=401)
        with db() as c:
            res = fn(c, uid, body)
            if asyncio.iscoroutine(res):
                res = await res
        return web.json_response(res)
    return handler


# ---------- бот ----------
bot = Bot(TOKEN)
dp = Dispatcher()


@dp.message(CommandStart())
async def start(m: Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🎰 Крутить номера", web_app=WebAppInfo(url=WEBAPP_URL))]])
    await m.answer(
        "👑 Добро пожаловать в Plate Boss!\n\n"
        "Крути автономера, собирай редкие и мифические, "
        "забирай ежедневные бонусы и становись боссом.\n\n"
        "Жми кнопку ниже, чтобы открыть игру 👇", reply_markup=kb)


@dp.message(Command("paysupport"))
async def paysupport(m: Message):
    await m.answer("Вопросы по платежам: напишите сюда @ТВОЙ_АККАУНТ и приложите ID платежа.")


@dp.message(Command("refund"))
async def refund(m: Message):
    if m.from_user.id != ADMIN_ID:
        return
    try:
        _, charge_id = m.text.split(maxsplit=1)
        with db() as c:
            row = c.execute("SELECT user_id FROM payments WHERE charge_id=?", (charge_id,)).fetchone()
        await bot.refund_star_payment(user_id=row["user_id"], telegram_payment_charge_id=charge_id)
        await m.answer("Возврат выполнен")
    except Exception as e:
        await m.answer(f"Ошибка: {e}")


@dp.pre_checkout_query()
async def pre(q: PreCheckoutQuery):
    try:
        uid, key = q.invoice_payload.split(":")
        ok = int(uid) == q.from_user.id and key in PRODUCTS
    except Exception:
        ok = False
    await q.answer(ok=ok, error_message=None if ok else "Товар недоступен")


@dp.message(F.successful_payment)
async def paid(m: Message):
    sp = m.successful_payment
    uid, key = sp.invoice_payload.split(":")
    with db() as c:
        cur = c.execute("INSERT OR IGNORE INTO payments VALUES(?,?,?,?,?)",
                        (sp.telegram_payment_charge_id, int(uid), key, sp.total_amount, int(time.time())))
        if cur.rowcount:
            grant(c, int(uid), key)
    await m.answer("Оплата прошла ✅ Товар уже в игре.")


async def index(_):
    return web.FileResponse(os.path.join(HERE, "index.html"))


async def main():
    init_db()
    # кнопка «Играть» рядом с полем ввода и список команд ставятся автоматически
    await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
        text="🎰 Играть", web_app=WebAppInfo(url=WEBAPP_URL)))
    await bot.set_my_commands([BotCommand(command="start", description="Открыть игру"),
                               BotCommand(command="paysupport", description="Помощь по платежам")])
    app = web.Application()
    app.router.add_get("/", index)
    for name, fn in [("me", me), ("spin", spin), ("keep", keep), ("inventory", inventory),
                     ("claim", claim), ("nick", set_nick), ("invoice", invoice)]:
        app.router.add_post(f"/api/{name}", api(fn))
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
