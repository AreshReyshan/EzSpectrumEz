"""iCalendar import/export.

The original prototype parsed .ics files in the browser.  That parser now lives
on the server so imported calendars survive restarts, get de-duplicated against
Spectrum items, and feed the same notification engine as scraped data.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone

from . import db, events as event_store
from .timeutil import now_iso, tz, to_iso

MAX_BYTES = 10 * 1024 * 1024


def _unfold(text: str) -> str:
    return re.sub(r"\r?\n[ \t]", "", text)


def _unescape(value: str) -> str:
    return (
        value.replace("\\n", "\n")
        .replace("\\N", "\n")
        .replace("\\,", ",")
        .replace("\\;", ";")
        .replace("\\\\", "\\")
    )


def _properties(block: str) -> dict[str, list[tuple[str, dict[str, str]]]]:
    props: dict[str, list[tuple[str, dict[str, str]]]] = {}
    for line in block.splitlines():
        if ":" not in line:
            continue
        left, _, value = line.partition(":")
        head, *param_parts = left.split(";")
        params: dict[str, str] = {}
        for part in param_parts:
            if "=" in part:
                key, _, val = part.partition("=")
                params[key.upper()] = val.strip('"')
        props.setdefault(head.upper(), []).append((value, params))
    return props


def _date(value: str, params: dict[str, str]) -> str | None:
    value = (value or "").strip()
    tzid = params.get("TZID")
    zone = tz(tzid) if tzid else timezone.utc
    patterns = (
        (r"^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})?(Z)?$", True),
        (r"^(\d{4})(\d{2})(\d{2})$", False),
    )
    for pattern, has_time in patterns:
        match = re.match(pattern, value)
        if not match:
            continue
        year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
        if has_time:
            hour = int(match.group(4))
            minute = int(match.group(5))
            second = int(match.group(6) or 0)
            is_utc = len(match.groups()) >= 7 and match.group(7) == "Z"
            if is_utc:
                return to_iso(datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc))
            return to_iso(datetime(year, month, day, hour, minute, second, tzinfo=zone))
        return to_iso(datetime(year, month, day, 9, 0, tzinfo=zone))
    try:
        return to_iso(datetime.fromisoformat(value))
    except ValueError:
        return None


def parse_ics(text: str, filename: str = "imported.ics") -> list[dict]:
    if len(text.encode("utf-8", errors="ignore")) > MAX_BYTES:
        raise ValueError("Calendar file is larger than 10 MB")
    blocks = re.split(r"BEGIN:VEVENT", _unfold(text), flags=re.I)[1:]
    items: list[dict] = []
    for block in blocks:
        block = re.split(r"END:VEVENT", block, flags=re.I)[0]
        props = _properties(block)
        summary = _unescape(props.get("SUMMARY", [("", {})])[0][0]).strip() or "Untitled event"
        description = _unescape(props.get("DESCRIPTION", [("", {})])[0][0]).strip()
        location = _unescape(props.get("LOCATION", [("", {})])[0][0]).strip()
        categories = _unescape(props.get("CATEGORIES", [("", {})])[0][0]).strip()
        start = _date(*props.get("DTSTART", [("", {})])[0]) if "DTSTART" in props else None
        end = _date(*props.get("DTEND", [("", {})])[0]) if "DTEND" in props else None
        ext_uid = props.get("UID", [("", {})])[0][0].strip()
        kind = classify(summary, description, categories)
        course = location or ""
        items.append(
            {
                "source": "ics",
                "type": kind,
                "ext_id": ext_uid or None,
                "title": summary,
                "description": "\n".join(filter(None, [description, f"Location: {location}" if location else ""])),
                "course_name": course,
                "starts_at": start,
                "due_at": end or start,
                "ends_at": end,
                "url": "",
                "raw": {"filename": filename, "categories": categories},
            }
        )
    return [item for item in items if item["starts_at"] or item["due_at"]]


def classify(title: str, description: str = "", categories: str = "") -> str:
    haystack = f"{title} {description} {categories}".lower()
    if re.search(r"\bexam|examination|final\b", haystack):
        return "exam"
    if re.search(r"\bquiz\b", haystack):
        return "quiz"
    if re.search(r"\btest\b", haystack):
        return "test"
    if re.search(r"\b(assignment|deadline|submission|submit|coursework)\b", haystack):
        return "assignment"
    if re.search(r"\battendance\b", haystack):
        return "attendance"
    return "other"


def ingest(conn: sqlite3.Connection, text: str, filename: str = "imported.ics") -> dict:
    items = parse_ics(text, filename)
    created = updated = 0
    for item in items:
        res = event_store.upsert_event(conn, item)
        created += 1 if res["created"] else 0
        updated += 0 if res["created"] else 1
    return {"parsed": len(items), "created": created, "updated": updated, "filename": filename}


def export(conn: sqlite3.Connection, *, include_completed: bool = True) -> str:
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//EzSpectrumEz//Academic Calendar//EN",
        "CALSCALE:GREGORIAN",
    ]
    sql = "SELECT * FROM events WHERE status != 'cancelled'"
    if not include_completed:
        sql += " AND completed_at IS NULL"
    sql += " ORDER BY COALESCE(due_at, starts_at)"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for row in conn.execute(sql).fetchall():
        event = dict(row)
        start = event.get("starts_at") or event.get("due_at")
        end = event.get("due_at") or event.get("ends_at") or start
        if not start:
            continue

        def fmt(value: str) -> str:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

        summary = (event["title"] or "Event").replace("\n", " ")
        description = (event.get("description") or "").replace("\n", "\\n")[:1500]
        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:{event['uid']}@ezspectrum",
                f"DTSTAMP:{stamp}",
                f"DTSTART:{fmt(start)}",
                f"DTEND:{fmt(end)}",
                f"SUMMARY:{summary}",
                f"DESCRIPTION:{description}",
                f"CATEGORIES:{event_store.TYPE_LABELS.get(event['type'], 'Event')}",
                f"X-EZSPECTRUM-COURSE:{event.get('course_name') or ''}",
            ]
        )
        if event.get("status") == "completed":
            lines.append("STATUS:CONFIRMED")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"
