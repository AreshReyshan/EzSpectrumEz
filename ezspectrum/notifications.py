"""Notification engine: planning, quiet hours, de-duplication, delivery, retries.

Two phases, both idempotent so they can run after any restart:

``plan``     walks the current academic data and inserts missing notifications
             with a stable ``dedupe_key`` (``INSERT OR IGNORE`` guarantees one
             notification per event/offset/category, ever).
``dispatch`` takes everything that is due, honours quiet hours, sends it through
             the Telegram sender, and records the attempt.  Failures stay pending
             with exponential backoff instead of vanishing.

Notifications are always built from real stored events — there is no sample data
or placeholder copy in production paths.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

from . import db, events as event_store, settings as settings_store
from .timeutil import (
    human_delta,
    in_quiet_hours,
    local,
    minutes_until,
    now_iso,
    parse_iso,
    quiet_hours_end,
    to_iso,
    utcnow,
)

logger = logging.getLogger(__name__)

CATEGORY_LABELS = {
    "due": "Deadline",
    "change": "Schedule change",
    "new_event": "New activity",
    "announcement": "Announcement",
    "material": "New material",
    "attendance": "Attendance",
    "digest": "Summary",
}

DEADLINE_TYPES = ("assignment", "quiz", "test", "exam", "personal")
MAX_ATTEMPTS = 5
CATCHUP_DAYS = 3
NOTIFICATION_POLICY = "5"
NEW_EVENT_GRACE_MINUTES = 10


def _offset_key(minutes: int) -> str:
    if minutes % 1440 == 0:
        return f"{minutes // 1440}d"
    if minutes % 60 == 0:
        return f"{minutes // 60}h"
    return f"{minutes}m"


def _next_digest_time(target: datetime, prefs: dict[str, Any]) -> datetime:
    """Move a notification into the student's chosen daily summary slot."""
    from .timeutil import parse_hhmm, tz as get_tz

    zone = get_tz(prefs.get("timezone"))
    hh, mm = parse_hhmm(prefs.get("digest_time"), (8, 0))
    lt = target.astimezone(zone)
    candidate = lt.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if candidate < lt:
        candidate += timedelta(days=1)
    return candidate.astimezone(timezone.utc)


def _fmt_local(value: str | None, tz_name: str) -> str:
    dt = parse_iso(value)
    if not dt:
        return "no date"
    return local(dt, tz_name).strftime("%a %d %b, %H:%M")


def build_deadline_message(event: dict[str, Any], offset_minutes: int, tz_name: str) -> str:
    title = event.get("title") or "Untitled"
    course = event.get("course_name") or "Personal"
    due = event.get("due_at")
    when = _fmt_local(due, tz_name)
    delta = human_delta(due)
    if offset_minutes % 1440 == 0:
        lead = f"in {offset_minutes // 1440} day{'s' if offset_minutes != 1440 else ''}"
    elif offset_minutes % 60 == 0:
        lead = f"in {offset_minutes // 60} hours"
    else:
        lead = f"in {offset_minutes} minutes"
    return (
        f"⏰ {event_store.TYPE_LABELS.get(event['type'], 'Task')} {lead}\n"
        f"*{title}*\n"
        f"{course}\n"
        f"Due {when} ({delta})"
    )


def build_change_message(event: dict[str, Any], old: str, new: str, field: str, tz_name: str) -> str:
    label = {
        "due_at": "Deadline moved",
        "starts_at": "Start time changed",
        "ends_at": "Closing time changed",
        "title": "Title changed",
    }.get(field, "Updated")
    old_text = _fmt_local(old, tz_name) if field != "title" else (old or "—")
    new_text = _fmt_local(new, tz_name) if field != "title" else (new or "—")
    return (
        f"🔔 {label}\n*{event.get('title') or 'Activity'}*\n"
        f"{event.get('course_name') or ''}\n"
        f"{old_text} → {new_text}"
    )


# --------------------------------------------------------------------- planning
def plan(conn: sqlite3.Connection, now: datetime | None = None) -> dict[str, int]:
    ref = now or utcnow()
    prefs = settings_store.get_all(conn)
    tz_name = prefs["timezone"]
    created = {"due": 0, "change": 0, "new_event": 0, "announcement": 0, "material": 0}
    if not prefs.get("notifications_enabled"):
        return created

    offsets = prefs.get("reminder_offsets") or []
    digest_mode = prefs.get("delivery_mode") == "digest"

    # One-time policy migration: earlier builds queued every reminder whose
    # scheduled time had already passed, which floods a freshly linked chat.
    if db.get_meta(conn, "notification_policy") != NOTIFICATION_POLICY:
        # Unsent queue entries are safe to drop: they were never delivered and
        # their dedupe keys would otherwise block the corrected schedule.
        conn.execute(
            "DELETE FROM notifications WHERE sent_at IS NULL AND attempts=0 "
            "AND category IN ('due','new_event','announcement','material')"
        )
        db.set_meta(conn, "notification_policy", NOTIFICATION_POLICY)

    # Anything that has been waiting for a week is no longer news.
    conn.execute(
        "UPDATE notifications SET status='expired', last_error='stale' "
        "WHERE status='pending' AND scheduled_for < ?",
        ((ref - timedelta(days=7)).isoformat(timespec="seconds"),),
    )

    # 1. Deadline reminders ------------------------------------------------
    rows = conn.execute(
        """SELECT * FROM events
           WHERE status='open' AND completed_at IS NULL AND due_at IS NOT NULL
             AND type IN ({})""".format(",".join("?" for _ in DEADLINE_TYPES)),
        DEADLINE_TYPES,
    ).fetchall()
    for row in rows:
        event = dict(row)
        due = parse_iso(event["due_at"])
        if due is None or due <= ref:
            continue
        if not settings_store.category_enabled(conn, event["type"], event.get("course_id")):
            continue
        if digest_mode:
            horizon = timedelta(minutes=max(offsets or [1440]))
            if due - ref <= horizon:
                key = f"digest:{event['uid']}:{local(due, tz_name).date().isoformat()}"
                remaining = max(1, int((due - ref).total_seconds() // 60))
                body = build_deadline_message(event, remaining, tz_name)
                created["due"] += _insert(conn, key, "due", event, body, ref, prefs=prefs, digest=True)
            continue
        future = 0
        for offset in offsets:
            scheduled = due - timedelta(minutes=offset)
            if scheduled <= ref:
                # The window for this reminder already passed (app was offline,
                # or the activity was published late). Do not replay it; the
                # catch-up below decides whether a single "due soon" is useful.
                continue
            key = f"due:{event['uid']}:{_offset_key(offset)}:r{event['revision']}"
            body = build_deadline_message(event, offset, tz_name)
            created["due"] += _insert(
                conn, key, "due", event, body, scheduled, prefs=prefs, digest=digest_mode
            )
            future += 1

        if future == 0 and due - ref <= timedelta(days=1):
            remaining = max(1, int((due - ref).total_seconds() // 60))
            key = f"soon:{event['uid']}:r{event['revision']}"
            body = build_deadline_message(event, remaining, tz_name)
            created["due"] += _insert(conn, key, "due", event, body, ref, prefs=prefs, digest=digest_mode)

    # 2. Schedule changes --------------------------------------------------
    if settings_store.get(conn, "notify.changes"):
        changes = conn.execute(
            "SELECT * FROM event_changes WHERE notified=0 AND field IN ('due_at','starts_at','ends_at','title') "
            "ORDER BY id LIMIT 100"
        ).fetchall()
        for change in changes:
            event = event_store.get(conn, change["event_uid"])
            conn.execute("UPDATE event_changes SET notified=1 WHERE id=?", (change["id"],))
            if not event or event["status"] == "cancelled":
                continue
            if not settings_store.category_enabled(conn, event["type"], event.get("course_id")):
                continue
            key = f"change:{change['id']}"
            body = build_change_message(
                event, change["old_value"], change["new_value"], change["field"], tz_name
            )
            created["change"] += _insert(conn, key, "change", event, body, ref)

    # 3. Newly published activities ---------------------------------------
    if settings_store.get(conn, "notify.new_events"):
        fresh = conn.execute(
            """SELECT e.*, c.first_seen_at AS course_first_seen
               FROM events e LEFT JOIN courses c ON c.id = e.course_id
               WHERE e.status='open' AND e.source IN ('spectrum')
               ORDER BY e.first_seen_at DESC LIMIT 60"""
        ).fetchall()
        for row in fresh:
            event = dict(row)
            if not _is_new_activity(event):
                continue
            if not settings_store.category_enabled(conn, event["type"], event.get("course_id")):
                continue
            key = f"new:{event['uid']}"
            body = (
                f"🆕 New {event_store.TYPE_LABELS.get(event['type'], 'activity').lower()}\n"
                f"*{event['title']}*\n{event.get('course_name') or ''}"
                + (f"\nDue {_fmt_local(event['due_at'], tz_name)}" if event.get("due_at") else "")
            )
            created["new_event"] += _insert(conn, key, "new_event", event, body, ref)

    # 4. Announcements -----------------------------------------------------
    if settings_store.get(conn, "notify.announcement"):
        for row in conn.execute(
            """SELECT a.*, c.first_seen_at AS course_first_seen
               FROM announcements a LEFT JOIN courses c ON c.id = a.course_id
               WHERE a.first_seen_at >= ? ORDER BY a.id DESC LIMIT 30""",
            ((ref - timedelta(days=CATCHUP_DAYS)).isoformat(timespec="seconds"),),
        ).fetchall():
            item = dict(row)
            if not _is_new_item(item.get("first_seen_at"), item.get("course_first_seen")):
                continue
            published = parse_iso(item.get("published_at"))
            if published and (ref - published) > timedelta(days=14):
                continue
            key = f"announce:{item['uid']}"
            body = (
                f"📣 Announcement — {item.get('course_name') or 'Course'}\n"
                f"*{item['title']}*\n"
                + (item.get("body") or "")[:600]
            )
            created["announcement"] += _insert(
                conn, key, "announcement", {"uid": item["uid"], "course_id": item.get("course_id")}, body, ref
            )

    # 5. Learning materials ------------------------------------------------
    # One summary per course per day: a bulk upload or a first crawl can expose
    # dozens of files at once, and one message per file is unusable.
    if settings_store.get(conn, "notify.material"):
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in conn.execute(
            """SELECT m.*, c.first_seen_at AS course_first_seen
               FROM materials m LEFT JOIN courses c ON c.id = m.course_id
               WHERE m.first_seen_at >= ? ORDER BY m.id DESC LIMIT 300""",
            ((ref - timedelta(days=1)).isoformat(timespec="seconds"),),
        ).fetchall():
            item = dict(row)
            if not _is_new_item(item.get("first_seen_at"), item.get("course_first_seen")):
                continue
            grouped.setdefault(item.get("course_id") or "", []).append(item)
        day = (local(ref, tz_name) or ref).date().isoformat()
        for course_id, items in grouped.items():
            key = f"material:{course_id or 'none'}:{day}"
            names = [item.get("name") or "file" for item in items[:5]]
            extra = f"\n…and {len(items) - 5} more" if len(items) > 5 else ""
            body = (
                f"📄 {len(items)} new material{'s' if len(items) > 1 else ''} — "
                f"{items[0].get('course_name') or 'Course'}\n"
                + "\n".join(f"• {name}" for name in names)
                + extra
            )
            created["material"] += _insert(
                conn,
                key,
                "material",
                {"uid": key, "course_id": course_id, "title": items[0].get("course_name") or "Course"},
                body,
                ref,
                prefs=prefs,
                digest=digest_mode,
            )

    # 6. Attendance sessions (OFF unless the student enables it) ----------
    if prefs.get("attendance_notify"):
        sessions = conn.execute(
            "SELECT * FROM attendance_sessions WHERE status='open' AND first_seen_at >= ? "
            "ORDER BY first_seen_at DESC LIMIT 10",
            ((ref - timedelta(days=2)).isoformat(timespec="seconds"),),
        ).fetchall()
        created.setdefault("attendance", 0)
        for row in sessions:
            session = dict(row)
            key = f"attendance:{session['uid']}"
            window = ""
            if session.get("closes_at"):
                window = f"\nCloses {_fmt_local(session['closes_at'], tz_name)} ({human_delta(session['closes_at'])})"
            body = (
                f"📍 Attendance is open\n*{session.get('name') or 'Session'}*\n"
                f"{session.get('course_name') or ''}{window}"
            )
            created["attendance"] += _insert(
                conn,
                key,
                "attendance",
                {"uid": session["uid"], "course_id": session.get("course_id"), "title": session.get("name")},
                body,
                ref,
                prefs=prefs,
            )

    return created


def _is_new_item(first_seen_at: Any, course_first_seen_at: Any) -> bool:
    """True when an item appeared after its course was already known.

    The first sync of a course must not blast every historical announcement or
    file into Telegram; only later additions are worth an interruption.
    """
    seen = parse_iso(first_seen_at)
    if seen is None:
        return False
    course_seen = parse_iso(course_first_seen_at)
    if course_seen and (seen - course_seen).total_seconds() < NEW_EVENT_GRACE_MINUTES * 60:
        return False
    return True


def _is_new_activity(event: dict[str, Any]) -> bool:
    first_seen = parse_iso(event.get("first_seen_at"))
    if first_seen is None:
        return False
    if (utcnow() - first_seen).total_seconds() > 3 * 86400:
        return False
    course_seen = parse_iso(event.get("course_first_seen"))
    if course_seen and (first_seen - course_seen).total_seconds() < NEW_EVENT_GRACE_MINUTES * 60:
        return False  # first import of a course: do not flood the student
    return True


def _insert(
    conn: sqlite3.Connection,
    key: str,
    category: str,
    event: dict[str, Any],
    body: str,
    scheduled_for: datetime,
    *,
    prefs: dict[str, Any] | None = None,
    digest: bool = False,
) -> int:
    prefs = prefs or settings_store.get_all(conn)
    if digest and category in {"due", "new_event", "announcement", "material", "change"}:
        scheduled_for = _next_digest_time(scheduled_for, prefs)
    if prefs.get("quiet_hours_enabled") and in_quiet_hours(
        scheduled_for, prefs["quiet_hours_start"], prefs["quiet_hours_end"], prefs["timezone"]
    ):
        scheduled_for = quiet_hours_end(scheduled_for, prefs["quiet_hours_end"], prefs["timezone"])
    cur = conn.execute(
        """INSERT OR IGNORE INTO notifications(dedupe_key, category, event_uid, course_id, title, body,
               scheduled_for, status, created_at)
           VALUES(?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
        (
            key,
            category,
            event.get("uid"),
            event.get("course_id") or "",
            event.get("title") or "",
            body,
            to_iso(scheduled_for),
            now_iso(),
        ),
    )
    return 1 if cur.rowcount else 0


def cancel_for_event(conn: sqlite3.Connection, uid: str) -> int:
    cur = conn.execute(
        "UPDATE notifications SET status='cancelled' WHERE event_uid=? AND status='pending'", (uid,)
    )
    return cur.rowcount or 0


# -------------------------------------------------------------------- dispatch
Sender = Callable[..., None]


def pending_count(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) AS n FROM notifications WHERE status='pending'").fetchone()
    return int(row["n"]) if row else 0


def due_notifications(conn: sqlite3.Connection, now: datetime | None = None, limit: int = 25) -> list[dict[str, Any]]:
    ref = to_iso(now or utcnow())
    rows = conn.execute(
        """SELECT * FROM notifications
           WHERE status='pending' AND scheduled_for <= ?
             AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
           ORDER BY scheduled_for ASC LIMIT ?""",
        (ref, ref, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def dispatch(
    conn: sqlite3.Connection,
    sender: Any,
    *,
    now: datetime | None = None,
    limit: int = 25,
    chats: list[str] | None = None,
) -> dict[str, Any]:
    """Send everything that is due.  ``sender`` may be None when nothing is linked."""
    ref = now or utcnow()
    prefs = settings_store.get_all(conn)
    if not prefs.get("notifications_enabled"):
        return {"sent": 0, "failed": 0, "skipped": "notifications disabled"}

    recipients = chats if chats is not None else active_chats(conn)
    if not recipients:
        return {"sent": 0, "failed": 0, "skipped": "no linked Telegram chat"}

    if prefs.get("quiet_hours_enabled") and in_quiet_hours(
        ref, prefs["quiet_hours_start"], prefs["quiet_hours_end"], prefs["timezone"]
    ):
        return {"sent": 0, "failed": 0, "skipped": "quiet hours"}

    if sender is None:
        return {"sent": 0, "failed": 0, "skipped": "no Telegram sender configured"}

    rows = due_notifications(conn, ref, limit)
    if prefs.get("delivery_mode") == "digest" and rows:
        rows = [r for r in rows if r["category"] != "attendance"]
        if rows:
            return _dispatch_digest(conn, sender, recipients, rows, ref)
    sent = failed = 0
    for row in rows:
        if row["category"] == "attendance" and not prefs.get("attendance_notify"):
            conn.execute("UPDATE notifications SET status='cancelled' WHERE id=?", (row["id"],))
            continue
        ok_any = False
        last_error = ""
        for chat_id in recipients:
            try:
                sender.send(chat_id, row["body"], keyboard=_keyboard_for(row))
                ok_any = True
                _log(conn, row, chat_id, True, None)
            except Exception as exc:  # transport errors are recorded, not raised
                last_error = f"{type(exc).__name__}: {exc}"
                _log(conn, row, chat_id, False, last_error)
        if ok_any:
            conn.execute(
                "UPDATE notifications SET status='sent', sent_at=?, attempts=attempts+1, last_error=? WHERE id=?",
                (now_iso(), last_error or None, row["id"]),
            )
            sent += 1
        else:
            failed += 1
            attempts = int(row["attempts"]) + 1
            status = "failed" if attempts >= MAX_ATTEMPTS else "pending"
            backoff = min(2 ** attempts, 60)
            conn.execute(
                """UPDATE notifications SET attempts=?, status=?, last_error=?,
                       next_attempt_at=? WHERE id=?""",
                (
                    attempts,
                    status,
                    last_error[:500],
                    to_iso(ref + timedelta(minutes=backoff)),
                    row["id"],
                ),
            )
    return {"sent": sent, "failed": failed, "pending": pending_count(conn)}


def _dispatch_digest(
    conn: sqlite3.Connection,
    sender: Any,
    recipients: list[str],
    rows: list[dict[str, Any]],
    ref: datetime,
) -> dict[str, Any]:
    """One combined summary message instead of a burst of individual pings."""
    buckets: dict[str, list[str]] = {}
    for row in rows:
        buckets.setdefault(CATEGORY_LABELS.get(row["category"], "Update"), []).append(row)
    lines = ["🗓 *EzSpectrumEz — your academic summary*", ""]
    for label, items in buckets.items():
        lines.append(f"*{label}*")
        for item in items[:6]:
            first = (item.get("body") or "").splitlines()
            headline = next((l for l in first if l.strip() and not l.startswith(("⏰", "🔔", "🆕", "📣", "📄"))), "")
            headline = headline.replace("*", "").strip() or (item.get("title") or "Update")
            lines.append(f"• {headline}")
        if len(items) > 6:
            lines.append(f"• …and {len(items) - 6} more")
        lines.append("")
    text = "\n".join(lines).strip()
    sent = 0
    errors = []
    for chat_id in recipients:
        try:
            sender.send(chat_id, text)
            for row in rows:
                _log(conn, row, chat_id, True, None)
            sent += 1
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc}")
    if sent:
        for row in rows:
            conn.execute(
                "UPDATE notifications SET status='sent', sent_at=?, attempts=attempts+1 WHERE id=?",
                (now_iso(), row["id"]),
            )
        return {"sent": len(rows), "failed": 0, "digest": True, "messages": sent}
    for row in rows:
        conn.execute(
            "UPDATE notifications SET attempts=attempts+1, last_error=?, next_attempt_at=? WHERE id=?",
            ("; ".join(errors)[:500], to_iso(ref + timedelta(minutes=15)), row["id"]),
        )
    return {"sent": 0, "failed": len(rows), "digest": True, "errors": errors}


def _keyboard_for(row: dict[str, Any]) -> list[list[dict[str, str]]] | None:
    uid = row.get("event_uid")
    if not uid:
        return None
    if row["category"] in {"due", "new_event"}:
        return [[{"text": "✅ Mark done", "callback_data": f"done:{uid}"}]]
    if row["category"] == "change":
        return [[{"text": "Open dashboard", "callback_data": "open:dashboard"}]]
    return None


def _log(conn: sqlite3.Connection, row: dict[str, Any], chat_id: str, ok: bool, error: str | None) -> None:
    conn.execute(
        "INSERT INTO notification_log(dedupe_key, category, chat_id, ok, error, preview, created_at) "
        "VALUES(?, ?, ?, ?, ?, ?, ?)",
        (
            row.get("dedupe_key"),
            row.get("category"),
            chat_id,
            1 if ok else 0,
            (error or "")[:500] or None,
            (row.get("body") or "")[:200],
            now_iso(),
        ),
    )


def active_chats(conn: sqlite3.Connection) -> list[str]:
    return [r["chat_id"] for r in conn.execute("SELECT chat_id FROM telegram_chats WHERE active=1")]


def history(conn: sqlite3.Connection, limit: int = 50) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT l.*, n.body FROM notification_log l
           LEFT JOIN notifications n ON n.dedupe_key = l.dedupe_key
           ORDER BY l.id DESC LIMIT ?""",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def resume(conn: sqlite3.Connection) -> int:
    """Called at startup: anything stuck mid-send returns to the queue."""
    cur = conn.execute(
        "UPDATE notifications SET status='pending', next_attempt_at=NULL WHERE status='sending'"
    )
    return cur.rowcount or 0
