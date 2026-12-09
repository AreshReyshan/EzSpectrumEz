"""Student preferences with sane defaults and validation.

Defaults match the brief: attendance monitoring ON, attendance notifications OFF.
Preferences are stored in SQLite so they survive restarts, and every value is
coerced/validated on the way in — a bad API payload can never wedge the
scheduler.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from . import db
from .timeutil import DEFAULT_TZ, now_iso

DEFAULTS: dict[str, Any] = {
    "timezone": DEFAULT_TZ,
    "notifications_enabled": True,
    "notify.assignment": True,
    "notify.quiz": True,
    "notify.test": True,
    "notify.exam": True,
    "notify.attendance": False,
    "notify.announcement": True,
    "notify.material": True,
    "notify.changes": True,
    "notify.new_events": True,
    "reminder_offsets": [10080, 4320, 1440],
    "quiet_hours_enabled": True,
    "quiet_hours_start": "23:00",
    "quiet_hours_end": "07:00",
    "delivery_mode": "immediate",
    "digest_time": "08:00",
    "attendance_monitor": True,
    "attendance_notify": False,
    "attendance_visibility": True,
    "monitor_interval_minutes": 10,
    "scraper_enabled": True,
    "week_starts_on": "monday",
}

MAX_OFFSETS = [60 * 24 * 30, 60 * 24 * 14, 60 * 24 * 7, 60 * 24 * 3, 60 * 24, 60 * 2]
VALID_TYPES = {"assignment", "quiz", "test", "exam", "attendance", "personal", "other"}

CATEGORY_KEYS = {
    "assignment": "notify.assignment",
    "quiz": "notify.quiz",
    "test": "notify.test",
    "exam": "notify.exam",
    "attendance": "notify.attendance",
    "announcement": "notify.announcement",
    "material": "notify.material",
}


def _coerce(key: str, value: Any) -> Any:
    if key == "reminder_offsets":
        if isinstance(value, str):
            value = [v for v in value.replace(";", ",").split(",") if v.strip()]
        try:
            offsets = sorted({int(v) for v in value if int(v) > 0}, reverse=True)
        except (TypeError, ValueError):
            return list(DEFAULTS[key])
        allowed = [o for o in offsets if o <= MAX_OFFSETS[0]]
        return allowed or list(DEFAULTS[key])
    if key in {"quiet_hours_start", "quiet_hours_end", "digest_time"}:
        text = str(value or "").strip()
        if len(text) == 5 and text[2] == ":" and text[:2].isdigit() and text[3:].isdigit():
            hh, mm = int(text[:2]), int(text[3:])
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                return f"{hh:02d}:{mm:02d}"
        return DEFAULTS[key]
    if key == "monitor_interval_minutes":
        try:
            return max(2, min(120, int(value)))
        except (TypeError, ValueError):
            return DEFAULTS[key]
    if key == "delivery_mode":
        return value if value in {"immediate", "digest"} else DEFAULTS[key]
    if key == "week_starts_on":
        return value if value in {"monday", "sunday"} else DEFAULTS[key]
    if key == "timezone":
        return str(value or DEFAULT_TZ)
    if isinstance(DEFAULTS[key], bool):
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)
    return value


def get_all(conn: sqlite3.Connection) -> dict[str, Any]:
    values = dict(DEFAULTS)
    for row in conn.execute("SELECT key, value FROM settings").fetchall():
        if row["key"] in DEFAULTS:
            values[row["key"]] = _coerce(row["key"], db.json_loads(row["value"], DEFAULTS[row["key"]]))
    return values


def get(conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
    if key in DEFAULTS:
        default = DEFAULTS[key]
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    if not row:
        return default
    value = db.json_loads(row["value"], default)
    return _coerce(key, value) if key in DEFAULTS else value


def update(conn: sqlite3.Connection, patch: dict[str, Any]) -> dict[str, Any]:
    stamp = now_iso()
    for key, raw in patch.items():
        if key not in DEFAULTS:
            continue
        value = _coerce(key, raw)
        conn.execute(
            "INSERT INTO settings(key, value, updated_at) VALUES(?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, db.json_dumps(value), stamp),
        )
    return get_all(conn)


def category_enabled(conn: sqlite3.Connection, category: str, course_id: str | None = None) -> bool:
    key = CATEGORY_KEYS.get(category)
    if key is None:
        return True
    if not get(conn, "notifications_enabled"):
        return False
    override = course_override(conn, course_id, key)
    if override is not None:
        return bool(override)
    return bool(get(conn, key))


def course_override(conn: sqlite3.Connection, course_id: str | None, key: str) -> Any | None:
    if not course_id:
        return None
    row = conn.execute(
        "SELECT value FROM course_settings WHERE course_id=? AND key=?", (course_id, key)
    ).fetchone()
    if not row:
        return None
    return db.json_loads(row["value"])


def set_course_override(conn: sqlite3.Connection, course_id: str, key: str, value: Any) -> None:
    if value is None:
        conn.execute("DELETE FROM course_settings WHERE course_id=? AND key=?", (course_id, key))
        return
    conn.execute(
        "INSERT INTO course_settings(course_id, key, value) VALUES(?, ?, ?) "
        "ON CONFLICT(course_id, key) DO UPDATE SET value=excluded.value",
        (course_id, key, db.json_dumps(value)),
    )


def course_overrides(conn: sqlite3.Connection, course_id: str) -> dict[str, Any]:
    rows = conn.execute("SELECT key, value FROM course_settings WHERE course_id=?", (course_id,))
    return {row["key"]: db.json_loads(row["value"]) for row in rows.fetchall()}


def describe_offsets(offsets: list[int]) -> str:
    labels = []
    for minutes in offsets:
        if minutes % 1440 == 0:
            days = minutes // 1440
            labels.append(f"{days}d")
        elif minutes % 60 == 0:
            labels.append(f"{minutes // 60}h")
        else:
            labels.append(f"{minutes}m")
    return ", ".join(labels)
