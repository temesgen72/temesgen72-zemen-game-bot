import asyncio
import os
import random
from contextlib import asynccontextmanager
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from supabase import Client, create_client
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.ext import Application, CommandHandler, ContextTypes

# =========================================================
# Environment Variables (configured on Render)
# =========================================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
SUPABASE_URL = os.getenv("SUPABASE_URL", "")
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "")
WEB_APP_URL = os.getenv("WEB_APP_URL", "https://temesgen72-zemen-game-bot.onrender.com")
ADMIN_TG_ID = os.getenv("ADMIN_TG_ID", "")

if not SUPABASE_URL or not SUPABASE_KEY:
    raise RuntimeError("SUPABASE_URL and SUPABASE_KEY must be set in Render environment variables.")

supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)
tg_app: Optional[Application] = None


def to_money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def get_or_create_user(telegram_id: str, name: str = "Zemen Player") -> dict:
    tg_id = str(telegram_id)
    res = supabase.table("users").select("*").eq("telegram_id", tg_id).execute()
    if res.data:
        return res.data[0]

    new_user = {
        "telegram_id": tg_id,
        "name": name or "Zemen Player",
        "balance": 15.00,
        "wager_left": 1500.00,
    }
    created = supabase.table("users").insert(new_user).execute()
    return created.data[0] if created.data else new_user


# =========================================================
# Telegram Bot Handlers
# =========================================================
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if user:
        get_or_create_user(str(user.id), user.first_name or "Zemen Player")
        url = f"{WEB_APP_URL}?uid={user.id}&name={user.first_name or 'Player'}"
    else:
        url = WEB_APP_URL

    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton("🎮 Open Zemen Bet", web_app=WebAppInfo(url=url))]]
    )
    await update.message.reply_text(
        "🎉 እንኳን ወደ ዘመን ጌም ቤት (Zemen Game Bet) በደህና መጡ!\n\n"
        "ለመጫወት ከታች ያለውን Open Zemen Bet ይጫኑ።",
        reply_markup=keyboard,
    )


async def balance_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user:
        return
    u = get_or_create_user(str(user.id), user.first_name or "Zemen Player")
    bal = float(to_money(u.get("balance", 0)))
    wager = float(to_money(u.get("wager_left", 0)))
    await update.message.reply_text(
        f"💰 Balance: {bal:.2f} ETB\n🎯 Wager Left: {wager:.2f} ETB"
    )


async def run_bot_polling():
    global tg_app
    if not BOT_TOKEN:
        return
    tg_app = Application.builder().token(BOT_TOKEN).build()
    tg_app.add_handler(CommandHandler("start", start_cmd))
    tg_app.add_handler(CommandHandler("balance", balance_cmd))
    await tg_app.initialize()
    await tg_app.start()
    await tg_app.updater.start_polling(drop_pending_updates=True)


async def stop_bot_polling():
    global tg_app
    if tg_app:
        await tg_app.updater.stop()
        await tg_app.stop()
        await tg_app.shutdown()
        tg_app = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    bot_task = None
    if BOT_TOKEN:
        bot_task = asyncio.create_task(run_bot_polling())
    try:
        yield
    finally:
        if bot_task:
            await stop_bot_polling()
            bot_task.cancel()


# =========================================================
# FastAPI App
# =========================================================
app = FastAPI(title="Zemen Game Bet", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# =========================================================
# Pydantic Models
# =========================================================
class BetRequest(BaseModel):
    telegram_id: str | int
    delta: float
    wager_used: float = Field(default=0, ge=0)


class GamePlayRequest(BaseModel):
    telegram_id: str | int
    game: Literal["aviator", "chicken_road", "keno", "plinko"]
    bet: float = Field(..., gt=0)
    picks: Optional[list[int]] = None
    target_multiplier: Optional[float] = Field(default=1.5, gt=1.0)


class TransactionRequest(BaseModel):
    telegram_id: str | int
    type: Literal["deposit", "withdraw"]
    method: str
    amount: float = Field(..., gt=0)
    reference: str


class AdminTxAction(BaseModel):
    tx_id: str | int
    action: Literal["approve", "reject"]


# =========================================================
# Core Routes
# =========================================================
@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/")
def serve_index():
    index_path = Path(__file__).parent / "index.html"
    if not index_path.exists():
        return JSONResponse({"error": "index.html not found"}, status_code=404)
    return FileResponse(index_path)


@app.get("/api/user/{telegram_id}")
def api_get_user(telegram_id: str, name: str = Query(default="Zemen Player")):
    user = get_or_create_user(telegram_id, name)
    tx_res = (
        supabase.table("transactions")
        .select("*")
        .eq("telegram_id", str(telegram_id))
        .order("id", desc=True)
        .limit(10)
        .execute()
    )
    return {
        "user": user,
        "transactions": tx_res.data or [],
    }


@app.post("/api/bet")
def api_bet(req: BetRequest):
    tg_id = str(req.telegram_id)
    user = get_or_create_user(tg_id)

    cur_bal = to_money(user.get("balance", 0))
    cur_wager = to_money(user.get("wager_left", 0))
    delta = to_money(req.delta)
    wager_used = to_money(req.wager_used)

    new_bal = to_money(cur_bal + delta)
    if new_bal < Decimal("0.00"):
        raise HTTPException(status_code=400, detail="Insufficient balance")

    new_wager = max(Decimal("0.00"), to_money(cur_wager - wager_used))

    supabase.table("users").update(
        {
            "balance": float(new_bal),
            "wager_left": float(new_wager),
        }
    ).eq("telegram_id", tg_id).execute()

    return {
        "ok": True,
        "balance": float(new_bal),
        "wager_left": float(new_wager),
    }


@app.post("/api/game/play")
def api_play_game(req: GamePlayRequest):
    tg_id = str(req.telegram_id)
    bet = to_money(req.bet)
    user = get_or_create_user(tg_id)
    bal = to_money(user.get("balance", 0))
    wager_left = to_money(user.get("wager_left", 0))

    if bal < bet:
        raise HTTPException(status_code=400, detail="Insufficient balance")

    bal_after_bet = to_money(bal - bet)
    drawn: list[int] | list[float] = []
    hits = 0
    multiplier = Decimal("0.00")

    if req.game == "keno":
        picks = req.picks or []
        if not (1 <= len(picks) <= 5):
            raise HTTPException(status_code=400, detail="Pick 1 to 5 numbers")
        drawn = sorted(random.sample(range(1, 25), 5))
        hits = len(set(picks) & set(drawn))
        payout_table = {0: "0.00", 1: "0.50", 2: "1.50", 3: "3.00", 4: "6.00", 5: "15.00"}
        multiplier = Decimal(payout_table[hits])
    elif req.game == "plinko":
        multiplier = random.choice(
            [Decimal("0.50"), Decimal("1.20"), Decimal("3.00"), Decimal("1.20"), Decimal("0.50")]
        )
    else:
        crash_point = Decimal(str(round(random.uniform(1.05, 4.50), 2)))
        target = Decimal(str(req.target_multiplier or 1.5))
        if crash_point >= target:
            multiplier = target
        drawn = [float(crash_point)]

    payout = to_money(bet * multiplier)
    new_bal = to_money(bal_after_bet + payout)
    new_wager = max(Decimal("0.00"), to_money(wager_left - bet))

    supabase.table("users").update(
        {
            "balance": float(new_bal),
            "wager_left": float(new_wager),
        }
    ).eq("telegram_id", tg_id).execute()

    return {
        "ok": True,
        "game": req.game,
        "bet": float(bet),
        "multiplier": float(multiplier),
        "payout": float(payout),
        "balance": float(new_bal),
        "wager_left": float(new_wager),
        "drawn": drawn,
        "hits": hits,
    }


@app.post("/api/transaction")
async def api_create_transaction(req: TransactionRequest):
    tg_id = str(req.telegram_id)
    user = get_or_create_user(tg_id)
    amt = to_money(req.amount)

    if req.type == "withdraw" and to_money(user.get("balance", 0)) < amt:
        raise HTTPException(status_code=400, detail="Insufficient balance")

    tx_data = {
        "telegram_id": tg_id,
        "type": req.type,
        "method": req.method,
        "amount": float(amt),
        "reference": req.reference,
        "status": "pending",
    }
    res = supabase.table("transactions").insert(tx_data).execute()
    tx = res.data[0] if res.data else tx_data

    # Notify admin on Telegram if configured
    if tg_app and ADMIN_TG_ID:
        try:
            await tg_app.bot.send_message(
                chat_id=int(ADMIN_TG_ID),
                text=(
                    f"🔔 New {req.type.upper()} Request\n"
                    f"User ID: {tg_id}\n"
                    f"Method: {req.method}\n"
                    f"Amount: {float(amt):.2f} ETB\n"
                    f"Ref: {req.reference}\n"
                    f"Status: pending"
                ),
            )
        except Exception:
            pass

    return {"ok": True, "transaction": tx}


@app.post("/api/admin/transaction")
def api_admin_transaction(req: AdminTxAction):
    tx_res = supabase.table("transactions").select("*").eq("id", req.tx_id).execute()
    if not tx_res.data:
        raise HTTPException(status_code=404, detail="Transaction not found")

    tx = tx_res.data[0]
    if tx.get("status") != "pending":
        raise HTTPException(status_code=400, detail="Transaction already processed")

    new_status = "approved" if req.action == "approve" else "rejected"
    supabase.table("transactions").update({"status": new_status}).eq("id", req.tx_id).execute()

    if req.action == "approve":
        tg_id = str(tx["telegram_id"])
        user = get_or_create_user(tg_id)
        bal = to_money(user.get("balance", 0))
        amt = to_money(tx["amount"])
        if tx["type"] == "deposit":
            new_bal = to_money(bal + amt)
        else:
            new_bal = max(Decimal("0.00"), to_money(bal - amt))
        supabase.table("users").update({"balance": float(new_bal)}).eq("telegram_id", tg_id).execute()

    return {"ok": True, "status": new_status}
