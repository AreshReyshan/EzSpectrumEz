from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from ezspectrum import notifications as engine, settings as settings_store
from ezspectrum.timeutil import local, now_iso, parse_iso, to_iso, tz, utcnow

TZ = tz("Asia/Kuala_Lumpur")


def add_deadline(conn, *, days=10, hour=9, title="Lab report", type_="assignment"):
    due = (datetime.now(TZ) + timedelta(days=days)).replace(hour=hour, minute=0, second=0, microsecond=0)
    conn.execute(
        """INSERT INTO events(uid, source, ext_id, course_id, course_name, type, title, description,
               url, starts_at, due_at, ends_at, all_day, status, revision, content_hash, raw,
               first_seen_at, last_seen_at, last_change_at)
           VALUES(?, 'spectrum', 'x', 'c1', 'Data Structures', ?, ?, '', '', NULL, ?, NULL, 0,
                  'open', 1, 'hash', '{}', ?, ?, ?)""",
        (f"uid-{title}-{days}", type_, title, to_iso(due), now_iso(), now_iso(), now_iso()),
    )
    return due


def add_chat(conn, chat_id="12345"):
    conn.execute(
        "INSERT INTO telegram_chats(chat_id, username, display_name, linked_at, active) VALUES(?, '', 'Student', ?, 1)",
        (chat_id, now_iso()),
    )


class FakeSender:
    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail

    def send(self, chat_id, text, keyboard=None):
        if self.fail:
            raise RuntimeError("telegram down")
        self.sent.append((chat_id, text, keyboard))


def test_plan_creates_three_reminders_and_is_idempotent(conn):
    add_deadline(conn, days=10)
    created = engine.plan(conn)
    assert created["due"] == 3
    due_rows = conn.execute("SELECT * FROM notifications WHERE category='due'").fetchall()
    assert len(due_rows) == 3
    assert engine.plan(conn)["due"] == 0
    assert conn.execute("SELECT COUNT(*) AS n FROM notifications WHERE category='due'").fetchone()["n"] == 3


def test_plan_respects_master_switch(conn):
    settings_store.update(conn, {"notifications_enabled": False})
    add_deadline(conn, days=10)
    assert engine.plan(conn)["due"] == 0
    assert conn.execute("SELECT COUNT(*) AS n FROM notifications").fetchone()["n"] == 0


def test_completed_event_is_not_scheduled(conn):
    add_deadline(conn, days=10)
    event = conn.execute("SELECT uid FROM events").fetchone()["uid"]
    conn.execute("UPDATE events SET completed_at=? WHERE uid=?", (now_iso(), event))
    assert engine.plan(conn)["due"] == 0


def test_quiet_hours_push_notification_to_the_morning(conn):
    settings_store.update(conn, {"quiet_hours_start": "23:00", "quiet_hours_end": "07:00"})
    # 23:30 local now, deadline 25h away -> 24h reminder lands at 00:30 local (quiet).
    now_local = datetime.now(TZ).replace(hour=23, minute=30, second=0, microsecond=0)
    now = now_local.astimezone(timezone.utc)
    due = (now_local + timedelta(hours=25)).astimezone(timezone.utc)
    conn.execute(
        """INSERT INTO events(uid, source, ext_id, course_id, course_name, type, title, description,
               url, starts_at, due_at, ends_at, all_day, status, revision, content_hash, raw,
               first_seen_at, last_seen_at, last_change_at)
           VALUES('quiet-1', 'spectrum', 'x', 'c1', 'Data Structures', 'assignment', 'Quiz prep', '',
                  '', NULL, ?, NULL, 0, 'open', 1, 'h', '{}', ?, ?, ?)""",
        (to_iso(due), now_iso(), now_iso(), now_iso()),
    )
    engine.plan(conn, now=now)
    rows = conn.execute("SELECT * FROM notifications WHERE category='due'").fetchall()
    assert rows
    for row in rows:
        lt = local(parse_iso(row["scheduled_for"]))
        assert not (lt.hour >= 23 or lt.hour < 7), f"{row['dedupe_key']} scheduled at {lt}"
    # the 24h reminder (1h from now) must have moved to 07:00 local
    assert any(local(parse_iso(row["scheduled_for"])).hour == 7 for row in rows)


def test_dispatch_sends_and_logs(conn):
    settings_store.update(conn, {"quiet_hours_enabled": False})
    add_deadline(conn, days=1, hour=9)
    engine.plan(conn)
    add_chat(conn)
    conn.execute("UPDATE notifications SET scheduled_for=?", (to_iso(utcnow() - timedelta(minutes=1)),))
    sender = FakeSender()
    result = engine.dispatch(conn, sender)
    assert result["sent"] >= 1
    assert len(sender.sent) == result["sent"]
    assert conn.execute("SELECT COUNT(*) AS n FROM notification_log").fetchone()["n"] >= 1
    assert conn.execute("SELECT COUNT(*) AS n FROM notifications WHERE status='sent'").fetchone()["n"] == result["sent"]


def test_dispatch_without_chat_keeps_queue(conn):
    settings_store.update(conn, {"quiet_hours_enabled": False})
    add_deadline(conn, days=1)
    engine.plan(conn)
    conn.execute("UPDATE notifications SET scheduled_for=?", (to_iso(utcnow() - timedelta(minutes=1)),))
    result = engine.dispatch(conn, FakeSender())
    assert result == {"sent": 0, "failed": 0, "skipped": "no linked Telegram chat"}
    assert engine.pending_count(conn) > 0


def test_failed_delivery_retries_then_gives_up(conn):
    settings_store.update(conn, {"quiet_hours_enabled": False})
    add_deadline(conn, days=1)
    engine.plan(conn)
    add_chat(conn)
    conn.execute("UPDATE notifications SET scheduled_for=?", (to_iso(utcnow() - timedelta(minutes=1)),))
    for _ in range(engine.MAX_ATTEMPTS):
        engine.dispatch(conn, FakeSender(fail=True))
        conn.execute("UPDATE notifications SET next_attempt_at=NULL")
    rows = conn.execute("SELECT * FROM notifications").fetchall()
    assert all(row["status"] == "failed" for row in rows)
    assert all(row["attempts"] == engine.MAX_ATTEMPTS for row in rows)


def test_quiet_hours_block_dispatch(conn):
    settings_store.update(conn, {"quiet_hours_start": "00:00", "quiet_hours_end": "23:59"})
    add_deadline(conn, days=1)
    engine.plan(conn)
    add_chat(conn)
    conn.execute("UPDATE notifications SET scheduled_for=?", (to_iso(utcnow() - timedelta(minutes=1)),))
    result = engine.dispatch(conn, FakeSender())
    assert result["skipped"] == "quiet hours"


def test_digest_groups_messages(conn):
    settings_store.update(conn, {"delivery_mode": "digest", "quiet_hours_enabled": False})
    add_deadline(conn, days=2, title="Essay")
    add_deadline(conn, days=2, title="Quiz 4", type_="quiz")
    engine.plan(conn)
    add_chat(conn)
    conn.execute(
        "UPDATE notifications SET scheduled_for=?",
        (to_iso(utcnow() - timedelta(minutes=1)),),
    )
    sender = FakeSender()
    result = engine.dispatch(conn, sender)
    assert result.get("digest") is True
    assert len(sender.sent) == 1
    assert "summary" in sender.sent[0][1].lower()


def test_attendance_notifications_are_off_by_default(conn):
    conn.execute(
        """INSERT INTO attendance_sessions(uid, course_id, course_name, name, url, status,
               submission_status, first_seen_at, last_seen_at, raw)
           VALUES('att-1', 'c1', 'Data Structures', 'Week 5 lecture', 'http://x', 'open',
                  'not_submitted', ?, ?, '{}')""",
        (now_iso(), now_iso()),
    )
    assert engine.plan(conn).get("attendance", 0) == 0

    settings_store.update(conn, {"attendance_notify": True})
    created = engine.plan(conn)
    assert created.get("attendance") == 1
    assert conn.execute("SELECT category FROM notifications").fetchone()["category"] == "attendance"


def test_change_notification_created_once(conn):
    from ezspectrum import events as event_store
    from ezspectrum.timeutil import to_iso

    first = event_store.upsert_event(
        conn,
        {
            "source": "spectrum",
            "type": "assignment",
            "ext_id": "assign:1",
            "course_id": "c1",
            "course_name": "Data Structures",
            "title": "Project",
            "due_at": to_iso(utcnow() + timedelta(days=5)),
        },
    )
    event_store.upsert_event(
        conn,
        {
            "source": "spectrum",
            "type": "assignment",
            "ext_id": "assign:1",
            "course_id": "c1",
            "course_name": "Data Structures",
            "title": "Project",
            "due_at": to_iso(utcnow() + timedelta(days=9)),
        },
    )
    assert engine.plan(conn)["change"] == 1
    assert engine.plan(conn)["change"] == 0


def test_near_deadline_gets_only_the_still_future_reminder(conn):
    """A deadline 2 days out must not replay the 7d/3d reminders it missed."""
    add_deadline(conn, days=2)
    created = engine.plan(conn)
    rows = conn.execute("SELECT * FROM notifications WHERE category='due'").fetchall()
    assert len(rows) == 1
    assert created["due"] == 1
    scheduled = parse_iso(rows[0]["scheduled_for"])
    assert scheduled > utcnow()
    assert rows[0]["dedupe_key"].startswith("due:")


def test_imminent_deadline_gets_one_soon_alert(conn):
    due = utcnow() + timedelta(hours=2)
    conn.execute(
        """INSERT INTO events(uid, source, ext_id, course_id, course_name, type, title, description,
               url, starts_at, due_at, ends_at, all_day, status, revision, content_hash, raw,
               first_seen_at, last_seen_at, last_change_at)
           VALUES('imminent-1', 'spectrum', 'x', 'c1', 'Data Structures', 'assignment', 'Submit journal', '',
                  '', NULL, ?, NULL, 0, 'open', 1, 'h', '{}', ?, ?, ?)""",
        (to_iso(due), now_iso(), now_iso(), now_iso()),
    )
    assert engine.plan(conn)["due"] == 1
    row = conn.execute("SELECT * FROM notifications WHERE category='due'").fetchone()
    assert row["dedupe_key"].startswith("soon:")


def test_first_import_does_not_notify_history(conn):
    """The first scrape of a course must not alert on every old announcement."""
    from ezspectrum.timeutil import to_iso, utcnow

    course_seen = utcnow() - timedelta(days=30)
    conn.execute(
        "INSERT INTO courses(id, fullname, shortname, first_seen_at, last_seen_at) VALUES('c1','Data','DS',?,?)",
        (to_iso(course_seen), to_iso(course_seen)),
    )
    conn.execute(
        """INSERT INTO announcements(uid, course_id, course_name, title, body, url, author, published_at, first_seen_at)
           VALUES('a1','c1','Data','Archived notice','body','','',?,?)""",
        (to_iso(utcnow()), to_iso(course_seen)),
    )
    assert engine.plan(conn)["announcement"] == 0

    conn.execute(
        """INSERT INTO announcements(uid, course_id, course_name, title, body, url, author, published_at, first_seen_at)
           VALUES('a2','c1','Data','New notice','body','','',?,?)""",
        (to_iso(utcnow() - timedelta(hours=1)), to_iso(utcnow())),
    )
    assert engine.plan(conn)["announcement"] == 1


def test_materials_are_summarised_per_course(conn):
    from ezspectrum.timeutil import to_iso, utcnow

    course_seen = utcnow() - timedelta(days=10)
    conn.execute(
        "INSERT INTO courses(id, fullname, shortname, first_seen_at, last_seen_at) VALUES('c1','Data','DS',?,?)",
        (to_iso(course_seen), to_iso(course_seen)),
    )
    for index in range(4):
        conn.execute(
            """INSERT INTO materials(uid, course_id, course_name, name, url, section, first_seen_at)
               VALUES(?, 'c1', 'Data', ?, ?, 'Week 6', ?)""",
            (f"m{index}", f"slide{index}.pdf", f"https://x/{index}", to_iso(utcnow())),
        )
    assert engine.plan(conn)["material"] == 1
    row = conn.execute("SELECT * FROM notifications WHERE category='material'").fetchone()
    assert "4 new materials" in row["body"]
    assert "slide0.pdf" in row["body"]
