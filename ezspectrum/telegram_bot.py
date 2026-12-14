"""Telegram integration.

One bot, one poller — the same bot token the project already used.  The module
speaks the Bot API directly over ``requests`` (no second framework, no extra
dependency) so it can run inside the same process as the scheduler.

Safety properties that are enforced here:

* A chat must be linked (link code from the dashboard, or an allow-listed chat
  id) before it can read any academic data.
* Attendance submission requires two taps — "Submit" then "Confirm" — and goes
  through :class:`~ezspectrum.spectrum.attendance.AttendanceService`, which
  refuses to run without ``confirm=True``.
* Markdown/HTML from Spectrum is escaped before it reaches Telegram.
"""

from __future__ import annotations

import html
import json
import logging
import secrets
import sqlite3
import threading
import time
from datetime import timedelta
from typing import Any, Iterable

import requests

from . import db, events as event_store, notifications as notification_engine, services
from . import settings as settings_store
from .spectrum.attendance import AttendanceService
from .timeutil import human_delta, local, now_iso, parse_iso, to_iso, utcnow

logger = logging.getLogger(__name__)

MAX_MESSAGE = 3800
HELP_TEXT = (
    "<b>EzSpectrumEz</b> — your academic assistant.\n\n"
    "/today — today's classes, deadlines and attendance\n"
    "/week — the next seven days\n"
    "/deadlines — upcoming assignments, quizzes and exams\n"
    "/calendar — everything scheduled ahead\n"
    "/attendance — attendance sessions and your status\n"
    "/courses — enrolled courses\n"
    "/settings — notification preferences\n"
    "/help — this message"
)


class TelegramError(Exception):
    def __init__(self, message: str, *, code: int = 0, retry_after: int = 0):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


def _esc(text: Any) -> str:
    return html.escape(str(text or ""), quote=False)


def _fmt_when(value: Any, tz_name: str) -> str:
    dt = parse_iso(value)
    if not dt:
        return ""
    lt = local(dt, tz_name)
    return lt.strftime("%a %d %b, %H:%M")


class TelegramClient:
    def __init__(
        self,
        token: str,
        *,
        api_base: str = "https://api.telegram.org",
        timeout: int = 35,
        transport: Any = requests,
    ):
        self.token = token
        self.api_base = api_base.rstrip("/")
        self.timeout = timeout
        self.transport = transport

    @property
    def configured(self) -> bool:
        return bool(self.token)

    def call(self, method: str, **params: Any) -> Any:
        url = f"{self.api_base}/bot{self.token}/{method}"
        try:
            response = self.transport.post(url, json=params, timeout=self.timeout)
        except requests.RequestException as exc:
            raise TelegramError(f"network error: {exc}") from exc
        try:
            payload = response.json()
        except ValueError as exc:
            raise TelegramError(f"invalid response (HTTP {response.status_code})") from exc
        if not payload.get("ok"):
            description = payload.get("description") or f"HTTP {response.status_code}"
            retry_after = int((payload.get("parameters") or {}).get("retry_after") or 0)
            raise TelegramError(description, code=int(payload.get("error_code") or 0), retry_after=retry_after)
        return payload.get("result")

    def send(
        self,
        chat_id: str | int,
        text: str,
        *,
        keyboard: list[list[dict[str, str]]] | None = None,
        parse_mode: str | None = "HTML",
        disable_preview: bool = True,
    ) -> Any:
        chunks = _chunk(text, MAX_MESSAGE)
        result = None
        for index, chunk in enumerate(chunks):
            params: dict[str, Any] = {
                "chat_id": chat_id,
                "text": chunk,
                "disable_web_page_preview": disable_preview,
            }
            if parse_mode:
                params["parse_mode"] = parse_mode
            if keyboard and index == len(chunks) - 1:
                params["reply_markup"] = {"inline_keyboard": keyboard}
            try:
                result = self.call("sendMessage", **params)
            except TelegramError as exc:
                if exc.code == 400 and "parse" in str(exc).lower():
                    params.pop("parse_mode", None)
                    result = self.call("sendMessage", **params)
                else:
                    raise
        return result

    def get_updates(self, offset: int | None = None, timeout: int = 25) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
        if offset:
            params["offset"] = offset
        result = self.call("getUpdates", **params)
        return result or []

    def answer_callback(self, callback_id: str, text: str = "", alert: bool = False) -> None:
        try:
            self.call("answerCallbackQuery", callback_query_id=callback_id, text=text[:190], show_alert=alert)
        except TelegramError as exc:  # a stale callback id must not break the loop
            logger.debug("answerCallbackQuery failed: %s", exc)

    def edit_reply_markup(self, chat_id: str, message_id: int) -> None:
        try:
            self.call("editMessageReplyMarkup", chat_id=chat_id, message_id=message_id, reply_markup={})
        except TelegramError:
            pass

    def get_me(self) -> dict[str, Any]:
        return self.call("getMe")


def _chunk(text: str, size: int) -> list[str]:
    if len(text) <= size:
        return [text]
    chunks, current = [], ""
    for line in text.splitlines(keepends=True):
        if len(current) + len(line) > size:
            chunks.append(current)
            current = ""
        current += line
    if current:
        chunks.append(current)
    return chunks or [text[:size]]


# --------------------------------------------------------------------- linking
def create_link_code(db_path=None, ttl_minutes: int = 15) -> str:
    code = secrets.token_hex(3).upper()
    with db.session(db_path) as conn:
        conn.execute(
            "INSERT INTO telegram_link_codes(code, created_at) VALUES(?, ?)", (code, now_iso())
        )
    return code


def consume_link_code(conn: sqlite3.Connection, code: str, ttl_minutes: int = 15) -> bool:
    row = conn.execute("SELECT * FROM telegram_link_codes WHERE code=?", (code.upper().strip(),)).fetchone()
    if not row or row["used_at"]:
        return False
    created = parse_iso(row["created_at"])
    if created and (utcnow() - created) > timedelta(minutes=ttl_minutes):
        return False
    conn.execute("UPDATE telegram_link_codes SET used_at=? WHERE code=?", (now_iso(), code.upper().strip()))
    return True


def register_chat(conn: sqlite3.Connection, chat: dict[str, Any], *, suppress_backlog: bool = True) -> None:
    chat_id = str(chat.get("id"))
    name = " ".join(
        part for part in [chat.get("first_name"), chat.get("last_name")] if part
    ) or chat.get("title") or ""
    conn.execute(
        """INSERT INTO telegram_chats(chat_id, username, display_name, linked_at, last_seen_at, active)
           VALUES(?, ?, ?, ?, ?, 1)
           ON CONFLICT(chat_id) DO UPDATE SET username=excluded.username,
               display_name=excluded.display_name, last_seen_at=excluded.last_seen_at, active=1""",
        (chat_id, chat.get("username") or "", name, now_iso(), now_iso()),
    )
    if suppress_backlog:
        # A chat that just linked must not receive every reminder that piled up
        # while nobody was listening. Anything already due is history.
        conn.execute(
            "UPDATE notifications SET status='expired', last_error='backlog at link time' "
            "WHERE status='pending' AND scheduled_for <= ?",
            (now_iso(),),
        )


def linked_chats(conn: sqlite3.Connection) -> list[str]:
    return [r["chat_id"] for r in conn.execute("SELECT chat_id FROM telegram_chats WHERE active=1")]


# ---------------------------------------------------------------------- router
class BotRouter:
    def __init__(
        self,
        client: TelegramClient,
        *,
        db_path=None,
        attendance: AttendanceService | None = None,
        allowed_chat_ids: Iterable[str] = (),
    ):
        self.client = client
        self.db_path = db_path
        self.attendance = attendance
        self.allowed = {str(c) for c in allowed_chat_ids if str(c).strip()}
        self.timezone = "Asia/Kuala_Lumpur"

    # -- entry points ---------------------------------------------------
    def handle_update(self, update: dict[str, Any]) -> None:
        try:
            if "message" in update:
                self.handle_message(update["message"])
            elif "callback_query" in update:
                self.handle_callback(update["callback_query"])
        except Exception:  # a bad update must never kill the poller
            logger.exception("Failed to handle Telegram update")

    def handle_message(self, message: dict[str, Any]) -> None:
        chat = message.get("chat") or {}
        chat_id = str(chat.get("id"))
        text = (message.get("text") or "").strip()
        if not text.startswith("/"):
            return
        command, _, payload = text[1:].partition(" ")
        command = command.split("@")[0].lower()
        with db.session(self.db_path) as conn:
            self.timezone = settings_store.get(conn, "timezone")
            authorised = self._authorise(conn, chat, command, payload)
        if not authorised:
            return
        handler = getattr(self, f"cmd_{command}", None)
        if handler is None:
            self._send(chat_id, "Unknown command. Try /help.")
            return
        with db.session(self.db_path) as conn:
            self.timezone = settings_store.get(conn, "timezone")
            handler(conn, chat_id, payload)

    def handle_callback(self, query: dict[str, Any]) -> None:
        data = query.get("data") or ""
        message = query.get("message") or {}
        chat_id = str((message.get("chat") or {}).get("id") or (query.get("from") or {}).get("id"))
        callback_id = query.get("id") or ""
        with db.session(self.db_path) as conn:
            self.timezone = settings_store.get(conn, "timezone")
            if not self._is_linked(conn, chat_id):
                self.client.answer_callback(callback_id, "Link this chat first", alert=True)
                return
            action, _, arg = data.partition(":")
            if action == "done" and arg:
                event = event_store.set_completed(conn, arg, True)
                if event:
                    notification_engine.cancel_for_event(conn, arg)
                    self.client.answer_callback(callback_id, "Marked as done")
                    self._send(chat_id, f"✅ Marked <b>{_esc(event['title'])}</b> as done.")
                else:
                    self.client.answer_callback(callback_id, "Task no longer exists", alert=True)
            elif action == "ack":
                self.client.answer_callback(callback_id, "Acknowledged")
            elif action == "skip":
                self.client.answer_callback(callback_id, "Skipped")
            elif action == "attend":
                self._attendance_confirm(conn, chat_id, callback_id, arg)
            elif action == "attend_yes":
                self._attendance_submit(conn, chat_id, callback_id, arg)
            elif action == "toggle":
                self._toggle(conn, chat_id, callback_id, arg)
            elif action == "open":
                self.client.answer_callback(callback_id, "Open the dashboard on your computer")
            else:
                self.client.answer_callback(callback_id, "Unknown action")

    # -- auth -----------------------------------------------------------
    def _is_linked(self, conn: sqlite3.Connection, chat_id: str) -> bool:
        if str(chat_id) in self.allowed:
            return True
        row = conn.execute(
            "SELECT 1 FROM telegram_chats WHERE chat_id=? AND active=1", (str(chat_id),)
        ).fetchone()
        return bool(row)

    def _authorise(self, conn: sqlite3.Connection, chat: dict[str, Any], command: str, payload: str) -> bool:
        chat_id = str(chat.get("id"))
        if self._is_linked(conn, chat_id):
            register_chat(conn, chat)
            return True
        if command != "start":
            self._send(chat_id, "This chat is not linked to EzSpectrumEz yet.\n"
                               "Open the dashboard → Settings → Telegram, generate a link code, "
                               "then send <code>/start CODE</code> here.")
            return False
        if payload.strip() and consume_link_code(conn, payload.strip()):
            register_chat(conn, chat)
            self._send(
                chat_id,
                "✅ Linked to <b>EzSpectrumEz</b>.\n\n" + HELP_TEXT,
            )
            return False  # /start already answered
        self._send(
            chat_id,
            "Send <code>/start CODE</code> with the code from the dashboard "
            "(Settings → Telegram → Generate link code).",
        )
        return False

    # -- helpers --------------------------------------------------------
    def _send(self, chat_id: str, text: str, keyboard=None) -> None:
        try:
            self.client.send(chat_id, text, keyboard=keyboard)
        except TelegramError as exc:
            logger.warning("Telegram send failed: %s", exc)

    def _event_line(self, event: dict[str, Any]) -> str:
        when = _fmt_when(event.get("due_at"), self.timezone)
        label = event_store.TYPE_LABELS.get(event.get("type"), "Item")
        extra = f" · {human_delta(event.get('due_at'))}" if event.get("due_at") else ""
        return f"• <b>{_esc(event.get('title'))}</b>\n  {label} · {_esc(event.get('course_name'))}{extra}" + (
            f"\n  Due {_esc(when)}" if when else ""
        )

    # -- commands -------------------------------------------------------
    def cmd_start(self, conn, chat_id, payload):
        self._send(chat_id, "EzSpectrumEz is connected.\n\n" + HELP_TEXT)

    def cmd_help(self, conn, chat_id, payload):
        self._send(chat_id, HELP_TEXT)

    def cmd_today(self, conn, chat_id, payload):
        rows = services.today(conn, self.timezone)
        if not rows:
            self._send(chat_id, "Nothing scheduled today. 🌿")
            return
        body = "\n\n".join(self._event_line(r) for r in rows[:12])
        self._send(chat_id, f"<b>Today</b>\n\n{body}")

    def cmd_week(self, conn, chat_id, payload):
        rows = services.week(conn, self.timezone)
        if not rows:
            self._send(chat_id, "The next seven days are clear.")
            return
        days: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            key = local(parse_iso(row.get("due_at") or row.get("starts_at")), self.timezone)
            label = key.strftime("%a %d %b") if key else "No date"
            days.setdefault(label, []).append(row)
        lines = ["<b>Next seven days</b>"]
        for label, items in days.items():
            lines.append(f"\n<b>{label}</b>")
            for item in items[:8]:
                lines.append(self._event_line(item))
        self._send(chat_id, "\n".join(lines))

    def cmd_deadlines(self, conn, chat_id, payload):
        rows = services.upcoming(conn, days=21, limit=15)
        if not rows:
            self._send(chat_id, "No upcoming deadlines in the next three weeks.")
            return
        lines = ["<b>Upcoming deadlines</b>"]
        for item in rows:
            lines.append(self._event_line(item))
        self._send(chat_id, "\n\n".join(lines))

    def cmd_upcoming(self, conn, chat_id, payload):
        """Backwards-compatible alias for the original bot command."""
        self.cmd_deadlines(conn, chat_id, payload)

    def cmd_calendar(self, conn, chat_id, payload):
        rows = services.upcoming(conn, days=30, limit=25)
        if not rows:
            self._send(chat_id, "The calendar is empty. Run a Spectrum sync from the dashboard.")
            return
        blocks = []
        for row in rows:
            when = _fmt_when(row.get("due_at") or row.get("starts_at"), self.timezone)
            blocks.append(
                f"<b>{_esc(when)}</b>\n{_esc(event_store.TYPE_LABELS.get(row.get('type'), 'Item'))}: "
                f"{_esc(row.get('title'))}\n{_esc(row.get('course_name'))}"
            )
        self._send(chat_id, "<b>Calendar</b>\n\n" + "\n\n".join(blocks))

    def cmd_courses(self, conn, chat_id, payload):
        rows = services.courses(conn)
        if not rows:
            self._send(chat_id, "No courses stored yet. Connect Spectrum or import a calendar.")
            return
        lines = ["<b>Your courses</b>"]
        for course in rows:
            lines.append(
                f"• <b>{_esc(course['fullname'])}</b>\n  {course['open_items']} open"
                + (f" · {course['overdue']} overdue" if course["overdue"] else "")
                + (f" · {course['attendance_open']} attendance open" if course["attendance_open"] else "")
            )
        self._send(chat_id, "\n".join(lines))

    def cmd_attendance(self, conn, chat_id, payload):
        rows = services.attendance_sessions(conn, include_closed=False)
        history = services.attendance_sessions(conn, include_closed=True)[:5]
        if not rows and not history:
            self._send(
                chat_id,
                "No attendance sessions recorded.\n"
                "Attendance monitoring is "
                + ("on" if settings_store.get(conn, "attendance_monitor") else "off")
                + "; sessions appear after the next Spectrum check.",
            )
            return
        lines = ["<b>Attendance</b>"]
        keyboard = []
        for session in rows[:8]:
            closes = session.get("closes_in_minutes")
            window = f" · closes in {closes} min" if closes and closes > 0 else ""
            lines.append(
                f"• <b>{_esc(session['name'])}</b>\n  {_esc(session.get('course_name'))}{window}\n"
                f"  Status: {_esc(session.get('submission_status'))}"
            )
            if self.attendance and session.get("status") == "open":
                keyboard.append(
                    [{"text": f"Submit: {session['name'][:24]}", "callback_data": f"attend:{session['id']}"}]
                )
        if history:
            lines.append("\n<b>Recent</b>")
            for session in history:
                lines.append(
                    f"• {_esc(session['name'])} — {_esc(session.get('submission_status'))} "
                    f"({_esc(_fmt_when(session.get('opens_at') or session.get('first_seen_at'), self.timezone))})"
                )
        self._send(chat_id, "\n\n".join(lines), keyboard=keyboard or None)

    def cmd_settings(self, conn, chat_id, payload):
        prefs = settings_store.get_all(conn)
        keyboard = []
        for key, label in (
            ("notifications_enabled", "All notifications"),
            ("notify.assignment", "Assignments"),
            ("notify.quiz", "Quizzes"),
            ("notify.exam", "Exams"),
            ("notify.announcement", "Announcements"),
            ("notify.material", "Materials"),
            ("attendance_notify", "Attendance alerts"),
            ("attendance_monitor", "Attendance monitoring"),
        ):
            state = "✅" if prefs.get(key) else "⬜"
            keyboard.append([{"text": f"{state} {label}", "callback_data": f"toggle:{key}"}])
        text = (
            "<b>Notification settings</b>\n"
            f"Deadline reminders: <code>{settings_store.describe_offsets(prefs['reminder_offsets'])}</code>\n"
            f"Delivery: {prefs['delivery_mode']} · Quiet hours "
            f"{prefs['quiet_hours_start']}–{prefs['quiet_hours_end']} ({prefs['timezone']})\n"
            "Tap a row to toggle it. Attendance alerts are off by default."
        )
        self._send(chat_id, text, keyboard=keyboard)

    # -- callbacks ------------------------------------------------------
    def _toggle(self, conn, chat_id, callback_id, key):
        if key not in settings_store.DEFAULTS or not isinstance(settings_store.DEFAULTS[key], bool):
            self.client.answer_callback(callback_id, "Not editable here")
            return
        new_value = not bool(settings_store.get(conn, key))
        settings_store.update(conn, {key: new_value})
        self.client.answer_callback(callback_id, f"{key} → {'on' if new_value else 'off'}")
        prefs = settings_store.get_all(conn)
        keyboard = []
        for k, label in (
            ("notifications_enabled", "All notifications"),
            ("notify.assignment", "Assignments"),
            ("notify.quiz", "Quizzes"),
            ("notify.exam", "Exams"),
            ("notify.announcement", "Announcements"),
            ("notify.material", "Materials"),
            ("attendance_notify", "Attendance alerts"),
            ("attendance_monitor", "Attendance monitoring"),
        ):
            state = "✅" if prefs.get(k) else "⬜"
            keyboard.append([{"text": f"{state} {label}", "callback_data": f"toggle:{k}"}])
        self._send(chat_id, "<i>Settings updated.</i>", keyboard=keyboard)

    def _attendance_confirm(self, conn, chat_id, callback_id, session_id):
        session = conn.execute("SELECT * FROM attendance_sessions WHERE id=?", (int(session_id or 0),)).fetchone()
        if not session:
            self.client.answer_callback(callback_id, "Session not found", alert=True)
            return
        if session["status"] != "open":
            self.client.answer_callback(callback_id, "Session is closed", alert=True)
            return
        self.client.answer_callback(callback_id, "Confirm below")
        self._send(
            chat_id,
            f"<b>Submit attendance?</b>\n{_esc(session['name'])}\n{_esc(session['course_name'])}\n\n"
            "Only confirm if you are actually attending this class right now. "
            "EzSpectrumEz cannot verify your presence.",
            keyboard=[[{"text": "✅ I am in class — submit", "callback_data": f"attend_yes:{session_id}"}],
                      [{"text": "Cancel", "callback_data": "skip"}]],
        )

    def _attendance_submit(self, conn, chat_id, callback_id, session_id):
        if self.attendance is None:
            self.client.answer_callback(callback_id, "Attendance is not configured", alert=True)
            return
        session = conn.execute("SELECT * FROM attendance_sessions WHERE id=?", (int(session_id or 0),)).fetchone()
        if not session:
            self.client.answer_callback(callback_id, "Session not found", alert=True)
            return
        result = self.attendance.submit(dict(session), confirm=True)
        self.client.answer_callback(callback_id, result.message[:180], alert=not result.ok)
        icon = "✅" if result.ok else "⚠️"
        self._send(chat_id, f"{icon} {_esc(result.message)}")


# ---------------------------------------------------------------------- poller
class TelegramPoller(threading.Thread):
    def __init__(self, router: BotRouter, client: TelegramClient, *, db_path=None):
        super().__init__(name="telegram-poller", daemon=True)
        self.router = router
        self.client = client
        self.db_path = db_path
        self.stop_event = threading.Event()
        self.conflict_logged = False

    def _offset(self) -> int | None:
        with db.session(self.db_path) as conn:
            row = conn.execute("SELECT value FROM telegram_state WHERE key='update_offset'").fetchone()
        return int(row["value"]) if row else None

    def _save_offset(self, offset: int) -> None:
        with db.session(self.db_path) as conn:
            conn.execute(
                "INSERT INTO telegram_state(key, value) VALUES('update_offset', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(offset),),
            )

    def run(self) -> None:  # pragma: no cover - exercised live, not in unit tests
        logger.info("Telegram poller started")
        while not self.stop_event.is_set():
            try:
                updates = self.client.get_updates(self._offset(), timeout=25)
                for update in updates:
                    self._save_offset(int(update["update_id"]) + 1)
                    self.router.handle_update(update)
                self.conflict_logged = False
            except TelegramError as exc:
                if exc.code == 409:
                    if not self.conflict_logged:
                        logger.error(
                            "Telegram 409 conflict: another process is polling this bot token. "
                            "Stop the old bot (or the Hermes gateway) before running EzSpectrumEz."
                        )
                        self.conflict_logged = True
                    self.stop_event.wait(30)
                else:
                    logger.warning("Telegram poll error: %s", exc)
                    self.stop_event.wait(min(60, max(5, exc.retry_after or 5)))
            except Exception:
                logger.exception("Telegram poller crashed; retrying")
                self.stop_event.wait(15)
        logger.info("Telegram poller stopped")

    def stop(self) -> None:
        self.stop_event.set()
