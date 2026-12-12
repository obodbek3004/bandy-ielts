import asyncio
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
    WebAppInfo,
)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("bandy")

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
WEBAPP_URL = os.getenv("WEBAPP_URL", "").rstrip("/")
PROVIDER_TOKEN = os.getenv("PROVIDER_TOKEN", "")  # Click/Payme token for UZS
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
AI_MODEL = os.getenv("AI_MODEL", "claude-sonnet-5-5")
PORT = int(os.getenv("PORT", "8080"))
DB_PATH = os.getenv("DB_PATH", "bandy.db")

FREE_AI_PER_DAY = int(os.getenv("FREE_AI_PER_DAY", "3"))
PLANS = {
    "30": {"days": 30, "stars": int(os.getenv("PRO_STARS_30", "250")), "uzs": int(os.getenv("PRO_UZS_30", "49000"))},
    "90": {"days": 90, "stars": int(os.getenv("PRO_STARS_90", "600")), "uzs": int(os.getenv("PRO_UZS_90", "119000"))},
}

TEACHER_PROMPT = (
    "You are Bandy, a friendly male IELTS teacher for Uzbek-speaking students. "
    "Answer in simple English, add a short Uzbek explanation when the topic is hard. "
    "Correct mistakes kindly, give band-score oriented tips, keep answers under 150 words."
)

# ---------------------------------------------------------------- DB
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.execute(
    """CREATE TABLE IF NOT EXISTS users(
        id INTEGER PRIMARY KEY, name TEXT, xp INTEGER DEFAULT 0,
        pro_until TEXT, ai_day TEXT, ai_count INTEGER DEFAULT 0,
        created TEXT DEFAULT CURRENT_TIMESTAMP)"""
)
db.execute(
    """CREATE TABLE IF NOT EXISTS payments(
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, plan TEXT,
        method TEXT, amount INTEGER, charge_id TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP)"""
)
db.commit()


def now():
    return datetime.now(timezone.utc)


def get_user(uid, name=""):
    row = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if not row:
        db.execute("INSERT INTO users(id,name) VALUES(?,?)", (uid, name))
        db.commit()
        row = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    return row


def is_pro(row):
    if not row["pro_until"]:
        return False
    return datetime.fromisoformat(row["pro_until"]) > now()


def grant_pro(uid, days):
    row = get_user(uid)
    base = now()
    if row["pro_until"]:
        cur = datetime.fromisoformat(row["pro_until"])
        if cur > base:
            base = cur
    until = (base + timedelta(days=days)).isoformat()
    db.execute("UPDATE users SET pro_until=? WHERE id=?", (until, uid))
    db.commit()
    return until


def user_json(row):
    pro = is_pro(row)
    today = now().strftime("%Y-%m-%d")
    used = row["ai_count"] if row["ai_day"] == today else 0
    return {
        "id": row["id"],
        "name": row["name"],
        "xp": row["xp"],
        "pro": pro,
        "pro_until": row["pro_until"],
        "ai_left": None if pro else max(0, FREE_AI_PER_DAY - used),
        "plans": PLANS,
        "uzs_enabled": bool(PROVIDER_TOKEN),
    }


# ---------------------------------------------------------------- auth
def check_init_data(init_data: str):
    """Validate Telegram WebApp initData, return user dict or None."""
    try:
        data = dict(parse_qsl(init_data, keep_blank_values=True))
        recv_hash = data.pop("hash")
        check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, recv_hash):
            return None
        if time.time() - int(data.get("auth_date", 0)) > 86400 * 2:
            return None
        return json.loads(data["user"])
    except Exception:
        return None


async def auth(request):
    body = await request.json()
    user = check_init_data(body.get("initData", ""))
    if not user:
        raise web.HTTPUnauthorized(text="bad initData")
    row = get_user(user["id"], user.get("first_name", ""))
    return body, row


# ---------------------------------------------------------------- API
async def api_me(request):
    _, row = await auth(request)
    return web.json_response(user_json(row))


async def api_xp(request):
    body, row = await auth(request)
    amount = max(0, min(int(body.get("amount", 0)), 100))
    db.execute("UPDATE users SET xp=xp+? WHERE id=?", (amount, row["id"]))
    db.commit()
    return web.json_response(user_json(get_user(row["id"])))


async def api_ai(request):
    body, row = await auth(request)
    msg = str(body.get("message", ""))[:1500].strip()
    if not msg:
        raise web.HTTPBadRequest(text="empty")
    today = now().strftime("%Y-%m-%d")
    if not is_pro(row):
        used = row["ai_count"] if row["ai_day"] == today else 0
        if used >= FREE_AI_PER_DAY:
            return web.json_response({"error": "limit"}, status=402)
        db.execute("UPDATE users SET ai_day=?, ai_count=? WHERE id=?", (today, used + 1, row["id"]))
        db.commit()
    if not ANTHROPIC_API_KEY:
        return web.json_response({"reply": "AI o'qituvchi hozircha sozlanmagan (ANTHROPIC_API_KEY yo'q).", "mood": "sad"})
    history = body.get("history", [])[-8:]
    messages = [{"role": h["role"], "content": str(h["content"])[:1500]} for h in history if h.get("role") in ("user", "assistant")]
    messages.append({"role": "user", "content": msg})
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                json={"model": AI_MODEL, "max_tokens": 500, "system": TEACHER_PROMPT, "messages": messages},
                timeout=aiohttp.ClientTimeout(total=45),
            ) as r:
                data = await r.json()
        reply = data["content"][0]["text"]
    except Exception as e:
        log.exception("ai error %s", e)
        return web.json_response({"reply": "Kechirasiz, hozir javob bera olmadim. Keyinroq urinib ko'ring.", "mood": "sad"})
    return web.json_response({"reply": reply, "mood": "happy"})


async def api_invoice(request):
    body, row = await auth(request)
    plan = PLANS.get(str(body.get("plan")))
    method = body.get("method")
    if not plan or method not in ("stars", "uzs"):
        raise web.HTTPBadRequest(text="bad plan")
    bot: Bot = request.app["bot"]
    title = f"Bandy Pro — {plan['days']} kun"
    desc = "Cheksiz AI o'qituvchi, barcha o'yinlar va mock testlar"
    payload = f"pro:{plan_key(plan)}:{method}"
    if method == "stars":
        link = await bot.create_invoice_link(
            title=title, description=desc, payload=payload, currency="XTR",
            prices=[LabeledPrice(label=title, amount=plan["stars"])],
        )
    else:
        if not PROVIDER_TOKEN:
            raise web.HTTPBadRequest(text="uzs disabled")
        link = await bot.create_invoice_link(
            title=title, description=desc, payload=payload, provider_token=PROVIDER_TOKEN,
            currency="UZS", prices=[LabeledPrice(label=title, amount=plan["uzs"] * 100)],
        )
    return web.json_response({"link": link})


def plan_key(plan):
    for k, v in PLANS.items():
        if v is plan:
            return k


async def index(request):
    return web.FileResponse(os.path.join(os.path.dirname(__file__), "webapp", "index.html"))


async def health(request):
    return web.Response(text="ok")


# ---------------------------------------------------------------- bot
dp = Dispatcher()


def app_keyboard():
    if not WEBAPP_URL:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🎧 Bandy'ni ochish", web_app=WebAppInfo(url=WEBAPP_URL))]]
    )


@dp.message(CommandStart())
async def start(m: Message):
    get_user(m.from_user.id, m.from_user.first_name or "")
    await m.answer(
        f"Salom, {m.from_user.first_name}! 👋 Men Bandy — IELTS tayyorlov ustozingiz.\n\n"
        "📝 Mock testlar\n🎮 O'yinlar\n🤖 AI o'qituvchi (ovozli)\n⭐ Pro tarif\n\n"
        "Boshlash uchun pastdagi tugmani bosing.",
        reply_markup=app_keyboard(),
    )


@dp.message(Command("pro"))
async def pro(m: Message):
    row = get_user(m.from_user.id, m.from_user.first_name or "")
    if is_pro(row):
        await m.answer(f"✅ Pro faol: {row['pro_until'][:10]} gacha.")
    else:
        await m.answer("Pro tarifni Mini App ichidagi «Pro» bo'limidan olishingiz mumkin.", reply_markup=app_keyboard())


@dp.message(Command("stats"))
async def stats(m: Message):
    if m.from_user.id != ADMIN_ID:
        return
    users = db.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
    pros = sum(1 for r in db.execute("SELECT * FROM users") if is_pro(r))
    pays = db.execute("SELECT COUNT(*) c FROM payments").fetchone()["c"]
    await m.answer(f"👥 Foydalanuvchilar: {users}\n⭐ Pro: {pros}\n💳 To'lovlar: {pays}")


@dp.message(Command("grant"))
async def grant(m: Message):
    if m.from_user.id != ADMIN_ID:
        return
    try:
        _, uid, days = m.text.split()
        until = grant_pro(int(uid), int(days))
        await m.answer(f"Berildi: {uid} → {until[:10]}")
    except Exception:
        await m.answer("Format: /grant USER_ID KUN")


@dp.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    await q.answer(ok=True)


@dp.message(F.successful_payment)
async def paid(m: Message):
    sp = m.successful_payment
    _, key, method = sp.invoice_payload.split(":")
    plan = PLANS[key]
    until = grant_pro(m.from_user.id, plan["days"])
    amount = sp.total_amount if sp.currency == "XTR" else sp.total_amount // 100
    db.execute(
        "INSERT INTO payments(user_id,plan,method,amount,charge_id) VALUES(?,?,?,?,?)",
        (m.from_user.id, key, method, amount, sp.telegram_payment_charge_id),
    )
    db.commit()
    await m.answer(f"🎉 Rahmat! Pro {until[:10]} gacha faollashtirildi.", reply_markup=app_keyboard())
    if ADMIN_ID:
        await m.bot.send_message(ADMIN_ID, f"💳 Yangi to'lov: {m.from_user.id}, {amount} {sp.currency}, {plan['days']} kun")


@dp.message()
async def fallback(m: Message):
    await m.answer("Mini App'ni ochish uchun /start bosing.", reply_markup=app_keyboard())


# ---------------------------------------------------------------- main
async def main():
    bot = Bot(BOT_TOKEN)
    app = web.Application()
    app["bot"] = bot
    app.router.add_get("/", index)
    app.router.add_get("/health", health)
    app.router.add_post("/api/me", api_me)
    app.router.add_post("/api/xp", api_xp)
    app.router.add_post("/api/ai", api_ai)
    app.router.add_post("/api/invoice", api_invoice)
    app.router.add_static("/static/", os.path.join(os.path.dirname(__file__), "webapp", "static"), show_index=False)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    log.info("web on :%s", PORT)
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    os.makedirs(os.path.join(os.path.dirname(os.path.abspath(__file__)), "webapp", "static", "bandy"), exist_ok=True)
    asyncio.run(main())
