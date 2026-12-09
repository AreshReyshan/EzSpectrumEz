"""Unified academic event store with duplicate detection and change tracking.

Every academic item — Spectrum assignment, quiz, test, exam, attendance
session, announcement, or a student's own task — lands in one ``events`` table
with a stable ``uid``.  Re-scraping the same item updates it in place instead of
creating a duplicate, and any change to its title or dates is recorded in
``event_changes`` so the notification layer can tell the student what moved.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from typing import Any, Iterable

from . import db
from .timeutil import now_iso, parse_iso, to_iso, utcnow

# Moodle activity/module names -> unified event types.
MOODLE_TYPE_MAP = {
    "assign": "assignment",
    "assignment": "assignment",
    "quiz": "quiz",
    "test": "test",
    "exam": "exam",
    "attendance": "attendance",
    "forum": "other",
    "resource": "other",
    "url": "other",
    "folder": "other",
    "page": "other",
    "book": "other",
    "label": "other",
    "lesson": "other",
    "workshop": "other",
    "feedback": "other",
    "choice": "other",
}

TYPE_LABELS = {
    "assignment": "Assignment",
    "quiz": "Quiz",
    "test": "Test",
    "exam": "Examination",
    "attendance": "Attendance",
    "personal": "Personal task",
    "other": "Other",
}

TRACKED_FIELDS = ("title", "due_at", "starts_at", "ends_at", "type", "url")
NOTIFY_FIELDS = {"title", "due_at", "starts_at", "ends_at"}


def normalise_type(value: str | None, title: str = "") -> str:
    """Map a Moodle module name (or free text) onto a unified event type."""
    text = (value or "").strip().lower()
    title_text = (title or "").lower()
    # A title that names an exam outranks a generic module name like "quiz".
    if re.search(r"\b(exam|examination|final assessment)\b", title_text):
        return "exam"
    if text in {"assignment", "quiz", "test", "exam", "attendance", "personal", "other"}:
        return text
    mapped = MOODLE_TYPE_MAP.get(text)
    if mapped and mapped != "other":
        return mapped
    haystack = f"{text} {title_text}"
    if re.search(r"\bquiz", haystack):
        return "quiz"
    if re.search(r"\btest\b", haystack):
        return "test"
    if re.search(r"\bassignment|\bcoursework\b", haystack):
        return "assignment"
    if re.search(r"\battendance\b", haystack):
        return "attendance"
    return "other"


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:60]


def make_uid(
    *,
    source: str,
    type: str,
    course_id: str | None,
    ext_id: str | None = None,
    title: str = "",
    due_at: Any = None,
) -> str:
    parts = [source or "manual", type or "other", str(course_id or "")]
    if ext_id not in (None, ""):
        parts.append(f"id:{ext_id}")
    else:
        parts.append(f"t:{_slug(title)}")
        parts.append(f"d:{(to_iso(parse_iso(due_at)) or '')[:16]}")
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:32]


def _content_hash(payload: dict[str, Any]) -> str:
    bits = [str(payload.get(field) or "") for field in TRACKED_FIELDS]
    bits.append(str(payload.get("description") or "")[:2000])
    return hashlib.sha256("|".join(bits).encode("utf-8")).hexdigest()


def upsert_event(conn: sqlite3.Connection, event: dict[str, Any]) -> dict[str, Any]:
    """Insert or update one event, returning uid/created/changed fields.

    ``event`` keys: source, type, title, course_id, course_name, ext_id, url,
    description, starts_at, due_at, ends_at, all_day, raw.
    """
    now = now_iso()
    etype = normalise_type(event.get("type"), event.get("title", ""))
    course_id = str(event.get("course_id") or "") or None
    uid = event.get("uid") or make_uid(
        source=event.get("source", "spectrum"),
        type=etype,
        course_id=course_id,
        ext_id=event.get("ext_id"),
        title=event.get("title", ""),
        due_at=event.get("due_at"),
    )
    record = {
        "uid": uid,
        "source": event.get("source") or "spectrum",
        "ext_id": str(event.get("ext_id") or "") or None,
        "course_id": course_id,
        "course_name": str(event.get("course_name") or ""),
        "type": etype,
        "title": str(event.get("title") or "Untitled").strip(),
        "description": str(event.get("description") or ""),
        "url": str(event.get("url") or ""),
        "starts_at": to_iso(parse_iso(event.get("starts_at"))),
        "due_at": to_iso(parse_iso(event.get("due_at"))),
        "ends_at": to_iso(parse_iso(event.get("ends_at"))),
        "all_day": 1 if event.get("all_day") else 0,
        "raw": db.json_dumps(event.get("raw") or {}),
    }
    record["content_hash"] = _content_hash(record)

    existing = conn.execute("SELECT * FROM events WHERE uid=?", (uid,)).fetchone()
    if existing is None:
        conn.execute(
            """INSERT INTO events(uid, source, ext_id, course_id, course_name, type, title,
                   description, url, starts_at, due_at, ends_at, all_day, status,
                   revision, content_hash, raw, first_seen_at, last_seen_at, last_change_at)
               VALUES(:uid, :source, :ext_id, :course_id, :course_name, :type, :title,
                   :description, :url, :starts_at, :due_at, :ends_at, :all_day, 'open',
                   1, :content_hash, :raw, :now, :now, :now)""",
            {**record, "now": now},
        )
        return {"uid": uid, "created": True, "changed": [], "event": get(conn, uid)}

    if existing["content_hash"] == record["content_hash"]:
        conn.execute("UPDATE events SET last_seen_at=? WHERE uid=?", (now, uid))
        return {"uid": uid, "created": False, "changed": [], "event": get(conn, uid)}

    changed: list[str] = []
    for field in TRACKED_FIELDS:
        old, new = existing[field], record[field]
        if str(old or "") != str(new or ""):
            changed.append(field)
            conn.execute(
                "INSERT INTO event_changes(event_uid, field, old_value, new_value, detected_at, notified) "
                "VALUES(?, ?, ?, ?, ?, 0)",
                (uid, field, str(old or ""), str(new or ""), now),
            )
    conn.execute(
        """UPDATE events SET source=:source, ext_id=:ext_id, course_id=:course_id,
               course_name=:course_name, type=:type, title=:title, description=:description,
               url=:url, starts_at=:starts_at, due_at=:due_at, ends_at=:ends_at,
               all_day=:all_day, content_hash=:content_hash, raw=:raw,
               last_seen_at=:now, last_change_at=:now, revision=revision+1,
               status=CASE WHEN status='cancelled' THEN 'open' ELSE status END
           WHERE uid=:uid""",
        {**record, "now": now},
    )
    return {"uid": uid, "created": False, "changed": changed, "event": get(conn, uid)}


def get(conn: sqlite3.Connection, uid: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM events WHERE uid=?", (uid,)).fetchone()
    return dict(row) if row else None


def contribute_attendance_event(conn: sqlite3.Connection, session_row: dict[str, Any]) -> None:
    """Mirror an attendance session into the calendar without duplicating it."""
    upsert_event(
        conn,
        {
            "source": "spectrum_attendance",
            "type": "attendance",
            "ext_id": session_row.get("uid"),
            "course_id": session_row.get("course_id"),
            "course_name": session_row.get("course_name"),
            "title": f"Attendance: {session_row.get('name') or 'session'}",
            "url": session_row.get("url"),
            "starts_at": session_row.get("opens_at"),
            "due_at": session_row.get("closes_at"),
            "raw": {"attendance": True},
        },
    )


def mark_missing(
    conn: sqlite3.Connection, source: str, seen_uids: Iterable[str], *, types: Iterable[str] | None = None
) -> int:
    """Cancel open events of ``source`` that were not present in the latest scrape.

    Guarded by a non-empty seen set so a failed/partial scrape can never wipe the
    calendar.
    """
    seen = [u for u in seen_uids if u]
    if not seen:
        return 0
    params: list[Any] = [now_iso(), source]
    sql = "UPDATE events SET status='cancelled', last_seen_at=? WHERE source=? AND status='open'"
    if types:
        type_list = list(types)
        sql += f" AND type IN ({','.join('?' for _ in type_list)})"
        params.extend(type_list)
    placeholders = ",".join("?" for _ in seen)
    sql += f" AND uid NOT IN ({placeholders})"
    params.extend(seen)
    cur = conn.execute(sql, params)
    return cur.rowcount or 0


def set_completed(conn: sqlite3.Connection, uid: str, completed: bool = True) -> dict[str, Any] | None:
    event = get(conn, uid)
    if not event:
        return None
    stamp = now_iso() if completed else None
    conn.execute(
        "UPDATE events SET completed_at=?, status=? WHERE uid=?",
        (stamp, "completed" if completed else "open", uid),
    )
    return get(conn, uid)


def delete(conn: sqlite3.Connection, uid: str) -> bool:
    row = conn.execute("SELECT source FROM events WHERE uid=?", (uid,)).fetchone()
    if not row:
        return False
    if row["source"] not in {"manual", "personal"}:
        raise PermissionError("only personal tasks can be deleted; Spectrum events are refreshed automatically")
    conn.execute("DELETE FROM events WHERE uid=?", (uid,))
    conn.execute("UPDATE notifications SET status='cancelled' WHERE event_uid=? AND status='pending'", (uid,))
    return True


def add_personal_task(
    conn: sqlite3.Connection,
    *,
    title: str,
    due_at: str | None = None,
    notes: str = "",
    course_id: str | None = None,
    course_name: str = "",
) -> dict[str, Any]:
    uid = "personal-" + hashlib.sha256(f"{title}|{due_at}|{now_iso()}".encode()).hexdigest()[:16]
    result = upsert_event(
        conn,
        {
            "source": "manual",
            "type": "personal",
            "title": title.strip() or "Untitled task",
            "description": notes or "",
            "due_at": due_at,
            "course_id": course_id,
            "course_name": course_name or "Personal",
            "uid": uid,
        },
    )
    return result["event"]


def decorate(row: dict[str, Any], now=None) -> dict[str, Any]:
    """Add derived fields the frontend and Telegram messages both need."""
    ref = now or utcnow()
    due = parse_iso(row.get("due_at"))
    out = dict(row)
    out["type_label"] = TYPE_LABELS.get(row.get("type", "other"), "Other")
    out["completed"] = bool(row.get("completed_at"))
    out["overdue"] = bool(due and due < ref and not out["completed"] and row.get("status") != "cancelled")
    out["minutes_left"] = int((due - ref).total_seconds() // 60) if due else None
    out["due_in"] = ""
    if due:
        delta = (due - ref).total_seconds()
        if out["completed"]:
            out["due_in"] = "completed"
        elif delta < 0:
            out["due_in"] = "overdue"
        elif delta < 3600:
            out["due_in"] = f"{max(1, int(delta // 60))} min"
        elif delta < 86400:
            out["due_in"] = f"{int(delta // 3600)} h"
        else:
            out["due_in"] = f"{int(delta // 86400)} d"
    return out
