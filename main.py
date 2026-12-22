import os
import asyncio
import logging
from decimal import Decimal, InvalidOperation
from urllib.parse import quote
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from supabase import create_client, Client
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("zemen_bet")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
WEB_APP_URL = os.environ.get("WEB_APP_URL", "").strip().rstrip("/")
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip()
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "").strip()
ADMIN_IDS = {
    x.strip() for x in os.environ.get("ADMIN_TG_ID", "").split(",") if x.strip()
}

if not (BOT_TOKEN and SUPABASE_URL and SUPABASE_KEY):
    raise RuntimeError("Missing BOT_TOKEN, SUPABASE_URL, or SUPABASE_KEY")

supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)
tg_app = Application.builder().token(BOT_TOKEN).build()

def is_admin(user_id: int) -> bool:
    return str(user_id) in ADMIN_IDS

def to_money(val) -> Decimal:
    return Decimal(str(val)).quantize(Decimal("0.01"))

async def safe_dm(chat_id: int, text: str):
    try:
        await tg_app.bot.send_message(chat_id=chat_id, text=text)
    except Exception as exc:
        logger.warning("DM failed for %s: %s", chat_id, exc)

async def process_tx_action(tx_id: int, action: str) -> str:
    res = supabase.table("transactions").select("*").eq("id", tx_id).execute()
    if not res.data:
        return f"Transaction #{tx_id} not found."
    tx = res.data[0]
    if tx["status"] != "Pending":
        return f"Transaction #{tx_id} is already {tx['status']}."

    uid = str(tx["telegram_id"])
    amount = to_money(tx["amount"])
    user_res = supabase.table("users").select("*").eq("telegram_id", uid).execute()
    if not user_res.data:
        return f"User {uid} not found."

    user = user_res.data[0]
    bal = to_money(user["balance"])
    wager = to_money(user["wager_left"])
    new_status = "Approved" if action == "approve" else "Rejected"

    # Claim the transaction atomically so double-taps cannot re-process it
    claimed = (
        supabase.table("transactions")
        .update({"status": new_status})
        .eq("id", tx_id)
        .eq("status", "Pending")
        .execute()
    )
    if not claimed.data:
        return f"Transaction #{tx_id} was already handled."

    if action == "approve":
        if tx["tx_type"] == "Deposit":
            bonus = to_money(amount * Decimal("0.5")) if amount >= Decimal("100") else Decimal("0.00")
            new_bal = to_money(bal + amount + bonus)
            new_wager = to_money(wager + bonus * Decimal("100"))
            supabase.table("users").update({
                "balance": float(new_bal),
                "wager_left": float(new_wager),
            }).eq("telegram_id", uid).execute()
            await safe_dm(
                int(uid),
                f"Deposit Approved! +{amount} ETB (+{bonus} ETB bonus). New balance: {new_bal} ETB"
            )
        else:
            await safe_dm(
                int(uid),
                f"Withdrawal Paid! {amount} ETB via {tx['rail']} ({tx['account_number']})."
            )
        return f"APPROVED {tx['tx_type']} #{tx_id} — {amount} ETB ({uid})"

    if tx["tx_type"] == "Withdraw":
        new_bal = to_money(bal + amount)
        supabase.table("users").update({"balance": float(new_bal)}).eq("telegram_id", uid).execute()
        await safe_dm(int(uid), f"Withdrawal Rejected & refunded: {amount} ETB. Balance: {new_bal} ETB")
    else:
        await safe_dm(int(uid), f"Deposit Rejected: {amount} ETB (Ref: {tx.get('tx_ref') or 'N/A'}).")
    return f"REJECTED {tx['tx_type']} #{tx_id} — {amount} ETB ({uid})"
