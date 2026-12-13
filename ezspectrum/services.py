"""Read models shared by the JSON API and the Telegram bot.

Keeping these in one place means the dashboard and the bot can never disagree
about what is due today.
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta
from typing import Any, Iterable

from . import db, events as event_store, settings as settings_store
from .timeutil import day_bounds_utc, local, local_date, now_iso, parse_iso, to_iso, utcnow

OPEN_TYPES = ("assignment", "quiz", "test", "exam", "personal", "other")


def _rows(conn: sqlite3.Connection, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]


def list_events(
    conn: sqlite3.Connection,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
    types: Iterable[str] | None = None,
    course_id: str | None = None,
    include_completed: bool = True,
    include_cancelled: bool = False,
    limit: int = 500,
) -> list[dict[str, Any]]:
    clauses = ["1=1"]
    params: list[Any] = []
    if start:
        clauses.append("COALESCE(due_at, starts_at) >= ?")
        params.append(to_iso(start))
    if end:
        # Same expression as the lower bound, otherwise an activity that opened
        # today but is due next month lands in "today".
        clauses.append("COALESCE(due_at, starts_at) <= ?")
        params.append(to_iso(end))
    if types:
        type_list = list(types)
        clauses.append(f"type IN ({','.join('?' for _ in type_list)})")
        params.extend(type_list)
    if course_id:
        clauses.append("course_id = ?")
        params.append(course_id)
    if not include_completed:
        clauses.append("completed_at IS NULL")
    if not include_cancelled:
        clauses.append("status != 'cancelled'")
    sql = (
        "SELECT * FROM events WHERE "
        + " AND ".join(clauses)
        + " ORDER BY COALESCE(due_at, starts_at, '9999') ASC LIMIT ?"
    )
    params.append(limit)
    ref = utcnow()
    return [event_store.decorate(row, ref) for row in _rows(conn, sql, params)]


def upcoming(
    conn: sqlite3.Connection,
    *,
    days: int = 7,
    course_id: str | None = None,
    include_overdue: bool = False,
    limit: int = 20,
) -> list[dict[str, Any]]:
    ref = utcnow()
    end = ref + timedelta(days=days)
    if include_overdue:
        start = ref - timedelta(days=30)
        rows = list_events(conn, start=start, end=end, course_id=course_id, include_completed=False, limit=limit)
    else:
        rows = [
            row
            for row in list_events(conn, end=end, course_id=course_id, include_completed=False, limit=limit * 3)
            if (parse_iso(row.get("due_at")) or parse_iso(row.get("starts_at")) or ref) >= ref
        ][:limit]
    return rows


def overdue(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    ref = to_iso(utcnow())
    rows = _rows(
        conn,
        "SELECT * FROM events WHERE status='open' AND completed_at IS NULL AND due_at IS NOT NULL "
        "AND due_at < ? ORDER BY due_at ASC LIMIT 50",
        (ref,),
    )
    return [event_store.decorate(r) for r in rows]


def today(conn: sqlite3.Connection, tz_name: str | None = None) -> list[dict[str, Any]]:
    prefs_tz = tz_name or settings_store.get(conn, "timezone")
    day = local(utcnow(), prefs_tz).date()
    start, end = day_bounds_utc(day, prefs_tz)
    return list_events(conn, start=start, end=end, limit=100)


def week(conn: sqlite3.Connection, tz_name: str | None = None) -> list[dict[str, Any]]:
    prefs_tz = tz_name or settings_store.get(conn, "timezone")
    ref = utcnow()
    start, _ = day_bounds_utc(local(ref, prefs_tz).date(), prefs_tz)
    return list_events(conn, start=start, end=start + timedelta(days=7), limit=200)


def attendance_sessions(conn: sqlite3.Connection, include_closed: bool = True) -> list[dict[str, Any]]:
    rows = _rows(
        conn,
        "SELECT * FROM attendance_sessions "
        "ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END, COALESCE(closes_at, opens_at, first_seen_at) ASC",
    )
    out = []
    ref = utcnow()
    for row in rows:
        item = dict(row)
        closes = parse_iso(item.get("closes_at"))
        item["closes_in_minutes"] = int((closes - ref).total_seconds() // 60) if closes else None
        # A published closing time in the past means the window is over, even if
        # the last scrape still saw it open.
        if item.get("status") == "open" and closes and closes <= ref:
            item["status"] = "closed"
        if include_closed or item["status"] == "open":
            out.append(item)
    return out


def announcements(conn: sqlite3.Connection, limit: int = 20) -> list[dict[str, Any]]:
    rows = _rows(
        conn,
        "SELECT * FROM announcements ORDER BY COALESCE(published_at, first_seen_at) DESC LIMIT ?",
        (limit,),
    )
    return rows


def materials(conn: sqlite3.Connection, course_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    if course_id:
        return _rows(
            conn,
            "SELECT * FROM materials WHERE course_id=? ORDER BY section, name LIMIT ?",
            (course_id, limit),
        )
    return _rows(conn, "SELECT * FROM materials ORDER BY first_seen_at DESC LIMIT ?", (limit,))


def courses(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = _rows(conn, "SELECT * FROM courses ORDER BY fullname")
    ref = utcnow()
    out = []
    for course in rows:
        cid = course["id"]
        stats = conn.execute(
            """SELECT
                 SUM(CASE WHEN status='open' AND completed_at IS NULL AND due_at IS NOT NULL THEN 1 ELSE 0 END) AS open_items,
                 SUM(CASE WHEN status='open' AND completed_at IS NULL AND due_at IS NOT NULL AND due_at < ? THEN 1 ELSE 0 END) AS overdue,
                 MIN(CASE WHEN status='open' AND completed_at IS NULL AND due_at >= ? THEN due_at END) AS next_due
               FROM events WHERE course_id=?""",
            (to_iso(ref), to_iso(ref), cid),
        ).fetchone()
        course.update(
            {
                "open_items": int(stats["open_items"] or 0),
                "overdue": int(stats["overdue"] or 0),
                "next_due": stats["next_due"],
                "announcements": conn.execute(
                    "SELECT COUNT(*) AS n FROM announcements WHERE course_id=?", (cid,)
                ).fetchone()["n"],
                "materials": conn.execute(
                    "SELECT COUNT(*) AS n FROM materials WHERE course_id=?", (cid,)
                ).fetchone()["n"],
                "attendance_open": conn.execute(
                    "SELECT COUNT(*) AS n FROM attendance_sessions WHERE course_id=? AND status='open'", (cid,)
                ).fetchone()["n"],
            }
        )
        out.append(course)
    return out


def course_detail(conn: sqlite3.Connection, course_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM courses WHERE id=?", (course_id,)).fetchone()
    if not row:
        return None
    course = dict(row)
    course["events"] = list_events(conn, course_id=course_id, limit=100)
    course["announcements"] = _rows(
        conn, "SELECT * FROM announcements WHERE course_id=? ORDER BY published_at DESC LIMIT 10", (course_id,)
    )
    course["materials"] = materials(conn, course_id=course_id, limit=40)
    course["attendance"] = _rows(
        conn,
        "SELECT * FROM attendance_sessions WHERE course_id=? ORDER BY COALESCE(opens_at, first_seen_at) DESC LIMIT 20",
        (course_id,),
    )
    course["overrides"] = settings_store.course_overrides(conn, course_id)
    return course


def overview(conn: sqlite3.Connection) -> dict[str, Any]:
    ref = utcnow()
    prefs = settings_store.get_all(conn)
    tz_name = prefs["timezone"]
    week_end = ref + timedelta(days=7)
    due_7d = conn.execute(
        "SELECT COUNT(*) AS n FROM events WHERE status='open' AND completed_at IS NULL "
        "AND due_at IS NOT NULL AND due_at BETWEEN ? AND ?",
        (to_iso(ref), to_iso(week_end)),
    ).fetchone()["n"]
    overdue_rows = overdue(conn)
    open_attendance = attendance_sessions(conn, include_closed=False)
    recent_announcements = announcements(conn, limit=6)
    changes = _rows(
        conn,
        "SELECT c.*, e.title, e.course_name FROM event_changes c "
        "LEFT JOIN events e ON e.uid = c.event_uid "
        "ORDER BY c.id DESC LIMIT 6",
    )
    for change in changes:
        change["detected_local"] = (
            local(parse_iso(change["detected_at"]), tz_name).strftime("%d %b %H:%M")
            if change.get("detected_at")
            else ""
        )
    today_rows = today(conn, tz_name)
    upcoming_rows = upcoming(conn, days=7, limit=8)
    counts = {
        "due_7d": int(due_7d or 0),
        "overdue": len(overdue_rows),
        "open_attendance": len(open_attendance),
        "announcements": len(recent_announcements),
        "courses": conn.execute("SELECT COUNT(*) AS n FROM courses").fetchone()["n"],
        "completed": conn.execute(
            "SELECT COUNT(*) AS n FROM events WHERE completed_at IS NOT NULL"
        ).fetchone()["n"],
        "pending_notifications": conn.execute(
            "SELECT COUNT(*) AS n FROM notifications WHERE status='pending'"
        ).fetchone()["n"],
    }
    workload = workload_by_day(conn, days=7, tz_name=tz_name)
    return {
        "generated_at": now_iso(),
        "counts": counts,
        "today": today_rows,
        "upcoming": upcoming_rows,
        "overdue": overdue_rows[:6],
        "attendance": open_attendance[:5],
        "announcements": recent_announcements,
        "changes": changes,
        "workload": workload,
        "timezone": tz_name,
        "settings": {
            "attendance_monitor": prefs["attendance_monitor"],
            "attendance_notify": prefs["attendance_notify"],
            "notifications_enabled": prefs["notifications_enabled"],
            "delivery_mode": prefs["delivery_mode"],
        },
    }


def workload_by_day(conn: sqlite3.Connection, days: int = 7, tz_name: str | None = None) -> list[dict[str, Any]]:
    prefs_tz = tz_name or settings_store.get(conn, "timezone")
    ref = utcnow()
    start_day = local(ref, prefs_tz).date()
    buckets = [(start_day + timedelta(days=i)) for i in range(days)]
    counts = {d.isoformat(): 0 for d in buckets}
    rows = conn.execute(
        "SELECT due_at FROM events WHERE status='open' AND completed_at IS NULL AND due_at IS NOT NULL "
        "AND due_at BETWEEN ? AND ?",
        (to_iso(ref - timedelta(days=1)), to_iso(ref + timedelta(days=days + 1))),
    ).fetchall()
    for row in rows:
        d = local_date(parse_iso(row["due_at"]), prefs_tz)
        if d and d.isoformat() in counts:
            counts[d.isoformat()] += 1
    return [{"date": d.isoformat(), "count": counts[d.isoformat()]} for d in buckets]


def changes(conn: sqlite3.Connection, limit: int = 30) -> list[dict[str, Any]]:
    return _rows(
        conn,
        "SELECT c.*, e.title, e.course_name, e.url FROM event_changes c "
        "LEFT JOIN events e ON e.uid=c.event_uid ORDER BY c.id DESC LIMIT ?",
        (limit,),
    )


def stats(conn: sqlite3.Connection) -> dict[str, Any]:
    def count(sql: str, params: Iterable[Any] = ()) -> int:
        row = conn.execute(sql, tuple(params)).fetchone()
        return int(row[0] or 0) if row else 0

    return {
        "events": count("SELECT COUNT(*) FROM events"),
        "open_events": count("SELECT COUNT(*) FROM events WHERE status='open'"),
        "courses": count("SELECT COUNT(*) FROM courses"),
        "attendance": count("SELECT COUNT(*) FROM attendance_sessions"),
        "announcements": count("SELECT COUNT(*) FROM announcements"),
        "materials": count("SELECT COUNT(*) FROM materials"),
        "notifications_pending": count("SELECT COUNT(*) FROM notifications WHERE status='pending'"),
        "notifications_sent": count("SELECT COUNT(*) FROM notifications WHERE status='sent'"),
        "chats": count("SELECT COUNT(*) FROM telegram_chats WHERE active=1"),
    }
