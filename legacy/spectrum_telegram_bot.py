"""SPeCTRUM Telegram Companion (local bot).

Setup:
1. Create a bot with BotFather on Telegram and copy the token.
2. Paste the token into BOT_TOKEN below or set the TELEGRAM_BOT_TOKEN env var.
3. Install dependencies if missing:
   pip install python-telegram-bot==22.8 flask
4. Run: python spectrum_telegram_bot.py
5. The bot serves a tiny local endpoint at http://localhost:8765/events
6. From the dashboard, use "Export for bot" to POST events directly.
7. Open Telegram, start a chat with your bot, and press Start.

Security:
- The bot and endpoint run locally on this machine only.
- Nothing is uploaded to a remote server.
- Use a strong bot token and do not share it.
- Attendance marking is gated behind your explicit confirmation.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from flask import Flask, request
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

# --------------- CONFIG -----------------
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") or "PASTE_BOT_TOKEN_HERE"
EVENTS_PATH = Path(__file__).with_name("events.json")
CHECK_INTERVAL_SECONDS = 60
LEAD_MINUTES_DEFAULT = 15
WEB_HOST = "127.0.0.1"
WEB_PORT = 8765
# -----------------------------------------

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)
web_app = Flask("spectrum_telegram_events")


@web_app.post("/events")
def receive_events() -> Any:
    payload = request.get_json(silent=True)
    if not isinstance(payload, list):
        return {"ok": False, "error": "expected a JSON array"}, 400
    try:
        EVENTS_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"ok": True, "saved": len(payload)}
    except Exception as exc:
        logger.error("Save failed: %s", exc)
        return {"ok": False, "error": str(exc)}, 500


def load_events() -> list[dict[str, Any]]:
    if not EVENTS_PATH.exists():
        return []
    try:
        data = json.loads(EVENTS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception as exc:
        logger.error("Could not read events: %s", exc)
        return []


def upcoming(within_minutes: int | None = None) -> list[dict[str, Any]]:
    now = datetime.now(timezone.utc)
    events = []
    for ev in load_events():
        start = ev.get("start_iso")
        if not start:
            continue
        try:
            st = datetime.fromisoformat(start)
        except ValueError:
            continue
        if st.tzinfo is None:
            st = st.replace(tzinfo=timezone.utc)
        if st < now:
            continue
        if within_minutes is not None:
            delta = (st - now).total_seconds() / 60.0
            if delta > within_minutes:
                continue
        events.append(ev)
    events.sort(key=lambda x: x.get("start_iso", ""))
    return events


def render_event(ev: dict[str, Any]) -> str:
    title = ev.get("title", "Untitled")
    start = ev.get("start_iso", "")
    kind = ev.get("type", "event")
    location = ev.get("location") or ev.get("course") or ""
    where = f" at {location}" if location else ""
    return f"*{kind.title()}*: {title}\nStarts: {start}{where}"


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    chat_id = update.effective_chat.id
    events = load_events()
    if events:
        for ev in events:
            ev["telegram_chat_id"] = str(chat_id)
        try:
            EVENTS_PATH.write_text(json.dumps(events, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:
            logger.error("Failed to save chat id: %s", exc)
    await update.message.reply_text(
        "SPeCTRUM companion is on.\nUse /upcoming to see what is coming soon."
    )


async def upcoming_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    events = upcoming(within_minutes=12 * 60)
    if not events:
        await update.message.reply_text("No upcoming events in the next 12 hours.")
        return
    chunks = []
    for ev in events[:20]:
        chunks.append(render_event(ev))
    text = "\n\n".join(chunks)
    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN)


async def notify_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    events = upcoming(within_minutes=LEAD_MINUTES_DEFAULT)
    if not events:
        return
    for ev in events:
        chat_id = ev.get("telegram_chat_id")
        if not chat_id:
            continue
        title = ev.get("title", "Class")
        kind = ev.get("type", "event")
        attendance_url = ev.get("attendance_url", "")
        keyboard = []
        if kind == "class" and attendance_url:
            keyboard.append(
                [
                    InlineKeyboardButton(
                        "I am in class", callback_data=f"attend:{attendance_url}"
                    )
                ]
            )
            keyboard.append(
                [InlineKeyboardButton("Skip this class", callback_data="skip")]
            )
        else:
            keyboard.append(
                [InlineKeyboardButton("Acknowledge", callback_data="ack")]
            )
        text = (
            f"{kind.title()} reminder: {title}\n"
            f"Starts in {LEAD_MINUTES_DEFAULT} minutes."
        )
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=text,
                reply_markup=InlineKeyboardMarkup(keyboard),
            )
        except Exception as exc:
            logger.error("Send failed for %s: %s", chat_id, exc)


async def button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    data = query.data
    if data == "ack":
        await query.answer(text="Acknowledged.")
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        return
    if data == "skip":
        await query.answer(text="Skipped.")
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        return
    if data.startswith("attend:"):
        url = data.split(":", 1)[1]
        await query.answer(text="Opening attendance activity.")
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        await query.message.reply_text(
            "Attendance is manual. Open the course attendance activity now:\n"
            + url
            + "\n\n"
            "If the course allows student self-recording, complete it there.\n"
            "This bot does not mark attendance for you automatically."
        )
        return
    await query.answer(text="Unknown action.")


def run_web() -> None:
    web_app.run(host=WEB_HOST, port=WEB_PORT, use_reloader=False, threaded=True)


def main() -> None:
    if not BOT_TOKEN or BOT_TOKEN == "PASTE_BOT_TOKEN_HERE":
        logger.error("Set TELEGRAM_BOT_TOKEN or edit BOT_TOKEN in this file.")
        raise SystemExit(1)
    threading.Thread(target=run_web, daemon=True).start()
    logger.info("Local event endpoint: http://%s:%s/events", WEB_HOST, WEB_PORT)
    application = ApplicationBuilder().token(BOT_TOKEN).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("upcoming", upcoming_cmd))
    application.add_handler(CallbackQueryHandler(button))
    application.job_queue.run_repeating(notify_job, interval=CHECK_INTERVAL_SECONDS, first=5)
    logger.info("Bot started. Events file: %s", EVENTS_PATH)
    application.run_polling()


if __name__ == "__main__":
    main()
