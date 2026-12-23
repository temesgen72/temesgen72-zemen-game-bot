import asyncio
import logging
import os
from contextlib import asynccontextmanager
from decimal import Decimal, InvalidOperation
from typing import Literal, Optional
from urllib.parse import quote

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from supabase import Client, create_client
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("zemen_bet")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
WEB_APP_URL = os.environ.get("WEB_APP_URL", "").strip().rstrip("/")
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "").strip()

ADMIN_IDS = {
    x.strip()
    for x in os.environ.get("ADMIN_TG_ID", "").split(",")
    if x.strip()
}

if not (BOT_TOKEN and SUPABASE_URL and SUPABASE_KEY):
    raise RuntimeError(
        "Missing BOT_TOKEN, SUPABASE_URL, or SUPABASE_KEY in environment variables."
    )

supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)
tg_app: Application = Application.builder().token(BOT_TOKEN).build()


def is_admin(user_id: int | str) -> bool:
    return str(user_id) in ADMIN_IDS


def to_money(val) -> Decimal:
    try:
        return Decimal(str(val)).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid money value: {val}") from exc


async def safe_dm(chat_id: int, text: str, reply_markup=None) -> None:
    try:
        await tg_app.bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=reply_markup,
        )
    except Exception as exc:
        logger.warning("DM failed for %s: %s", chat_id, exc)


def get_or_create_user(telegram_id: int, username: Optional[str] = None) -> dict:
    uid = str(telegram_id)
    res = supabase.table("users").select("*").eq("telegram_id", uid).execute()
    if res.data:
        user = res.data[0]
        if username and user.get("username") != username:
            supabase.table("users").update({"username": username}).eq(
                "telegram_id", uid
            ).execute()
            user["username"] = username
        return user

    payload = {
        "telegram_id": uid,
        "username": username or "",
        "balance": 0.0,
        "wager_left": 0.0,
    }
    created = supabase.table("users").insert(payload).execute()
    if created.data:
        return created.data[0]
    return payload


async def process_tx_action(tx_id: int, action: Literal["approve", "reject"]) -> str:
    res = supabase.table("transactions").select("*").eq("id", tx_id).execute()
    if not res.data:
        return f"Transaction #{tx_id} not found."

    tx = res.data[0]
    if tx.get("status") != "Pending":
        return f"Transaction #{tx_id} is already {tx.get('status')}."

    uid = str(tx["telegram_id"])
    amount = to_money(tx.get("amount", 0))
    tx_type = tx.get("tx_type", "Deposit")

    user_res = supabase.table("users").select("*").eq("telegram_id", uid).execute()
    user = user_res.data[0] if user_res.data else {"balance": 0, "wager_left": 0}
    bal = to_money(user.get("balance", 0))
    wager = to_money(user.get("wager_left", 0))

    if action == "approve":
        if tx_type == "Deposit":
            bonus = to_money(amount * Decimal("0.10"))
            new_bal = to_money(bal + amount + bonus)
            new_wager = to_money(wager + bonus * Decimal("3"))
            supabase.table("users").update(
                {
                    "balance": float(new_bal),
                    "wager_left": float(new_wager),
                }
            ).eq("telegram_id", uid).execute()
            supabase.table("transactions").update({"status": "Approved"}).eq(
                "id", tx_id
            ).execute()
            await safe_dm(
                int(uid),
                f"Deposit Approved! +{amount} ETB (Bonus: +{bonus} ETB). New balance: {new_bal} ETB.",
            )
        else:
            supabase.table("transactions").update({"status": "Approved"}).eq(
                "id", tx_id
            ).execute()
            await safe_dm(int(uid), f"Withdrawal Paid! {amount} ETB.")
        return f"APPROVED {tx_type} #{tx_id} for {uid}"

    # action == "reject"
    if tx_type == "Withdraw":
        new_bal = to_money(bal + amount)
        supabase.table("users").update({"balance": float(new_bal)}).eq(
            "telegram_id", uid
        ).execute()
        supabase.table("transactions").update({"status": "Rejected"}).eq(
            "id", tx_id
        ).execute()
        await safe_dm(
            int(uid),
            f"Withdrawal Rejected. {amount} ETB refunded. Balance: {new_bal} ETB.",
        )
    else:
        supabase.table("transactions").update({"status": "Rejected"}).eq(
            "id", tx_id
        ).execute()
        await safe_dm(int(uid), f"Deposit Rejected for #{tx_id}.")
    return f"REJECTED {tx_type} #{tx_id} for {uid}"


# --- Telegram Bot Handlers ---
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    user = update.effective_user
    db_user = get_or_create_user(user.id, user.username)
    bal = to_money(db_user.get("balance", 0))

    buttons = []
    if WEB_APP_URL.startswith("https://"):
        safe_url = f"{WEB_APP_URL}?tg_id={quote(str(user.id))}"
        buttons.append(
            [InlineKeyboardButton("Open Zemen Bet", web_app=WebAppInfo(url=safe_url))]
        )

    reply_markup = InlineKeyboardMarkup(buttons) if buttons else None
    await update.message.reply_text(
        f"Welcome to Zemen Bet!\nID: {user.id}\nBalance: {bal} ETB",
        reply_markup=reply_markup,
    )


async def cmd_balance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    user = update.effective_user
    db_user = get_or_create_user(user.id, user.username)
    await update.message.reply_text(
        f"Balance: {to_money(db_user.get('balance', 0))} ETB\n"
        f"Wager left: {to_money(db_user.get('wager_left', 0))} ETB"
    )


async def on_admin_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if not query or not query.from_user:
        return
    if not is_admin(query.from_user.id):
        await query.answer("Admin only.", show_alert=True)
        return

    data = query.data or ""
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "tx":
        await query.answer("Invalid action.", show_alert=True)
        return

    action = parts[1]
    if action not in ("approve", "reject"):
        await query.answer("Unknown action.", show_alert=True)
        return

    tx_id = int(parts[2])
    result = await process_tx_action(tx_id, action)  # type: ignore[arg-type]
    await query.answer("Done")
    if query.message:
        await query.message.reply_text(result)


tg_app.add_handler(CommandHandler("start", cmd_start))
tg_app.add_handler(CommandHandler("balance", cmd_balance))
tg_app.add_handler(CallbackQueryHandler(on_admin_callback, pattern=r"^tx:"))


# --- FastAPI Lifespan (Polling Bot + Web API) ---
@asynccontextmanager
async def lifespan(app: FastAPI):
    polling_task = None
    await tg_app.initialize()
    await tg_app.start()
    try:
        await tg_app.bot.delete_webhook(drop_pending_updates=False)
        polling_task = asyncio.create_task(
            tg_app.updater.start_polling(drop_pending_updates=False)
        )
        logger.info("Telegram bot polling started.")
        yield
    finally:
        if tg_app.updater and tg_app.updater.running:
            await tg_app.updater.stop()
        if polling_task and not polling_task.done():
            polling_task.cancel()
        await tg_app.stop()
        await tg_app.shutdown()
        logger.info("Telegram bot stopped.")


app = FastAPI(title="Zemen Bet", lifespan=lifespan)


class TxRequest(BaseModel):
    telegram_id: int
    username: Optional[str] = None
    tx_type: Literal["Deposit", "Withdraw"]
    amount: float = Field(..., gt=0)
    reference: Optional[str] = None


class AdminTxAction(BaseModel):
    admin_tg_id: int
    tx_id: int
    action: Literal["approve", "reject"]


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/")
def serve_index():
    index_path = os.path.join(os.path.dirname(__file__), "index.html")
    if os.path.exists(index_path):
        return FileResponse(index_path)
    return {"status": "ok", "message": "Zemen Bet backend running"}


@app.get("/api/user/{telegram_id}")
def get_user(telegram_id: int, username: Optional[str] = None):
    user = get_or_create_user(telegram_id, username)
    return {
        "telegram_id": str(telegram_id),
        "balance": float(to_money(user.get("balance", 0))),
        "wager_left": float(to_money(user.get("wager_left", 0))),
    }


@app.post("/api/transaction")
async def create_transaction(req: TxRequest):
    amount = to_money(req.amount)
    user = get_or_create_user(req.telegram_id, req.username)
    bal = to_money(user.get("balance", 0))

    if req.tx_type == "Withdraw":
        if bal < amount:
            raise HTTPException(status_code=400, detail="Insufficient balance")
        new_bal = to_money(bal - amount)
        supabase.table("users").update({"balance": float(new_bal)}).eq(
            "telegram_id", str(req.telegram_id)
        ).execute()

    insert_res = (
        supabase.table("transactions")
        .insert(
            {
                "telegram_id": str(req.telegram_id),
                "tx_type": req.tx_type,
                "amount": float(amount),
                "reference": req.reference or "",
                "status": "Pending",
            }
        )
        .execute()
    )
    tx_row = insert_res.data[0] if insert_res.data else {}
    tx_id = tx_row.get("id")

    if tx_id is not None:
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "Approve", callback_data=f"tx:approve:{tx_id}"
                    ),
                    InlineKeyboardButton(
                        "Reject", callback_data=f"tx:reject:{tx_id}"
                    ),
                ]
            ]
        )
        for admin_id in ADMIN_IDS:
            await safe_dm(
                int(admin_id),
                f"New {req.tx_type} #{tx_id}\nUser: {req.telegram_id}\nAmount: {amount} ETB\nRef: {req.reference or '-'}",
                reply_markup=kb,
            )

    return {"status": "Pending", "transaction": tx_row}


@app.post("/api/admin/transaction")
async def admin_transaction(req: AdminTxAction):
    if not is_admin(req.admin_tg_id):
        raise HTTPException(status_code=403, detail="Forbidden")
    result = await process_tx_action(req.tx_id, req.action)
    return {"result": result}
