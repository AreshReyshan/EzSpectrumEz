from __future__ import annotations

from datetime import timedelta, timezone

from ezspectrum import events as event_store, services
from ezspectrum.timeutil import local, to_iso, tz, utcnow

TZ = tz("Asia/Kuala_Lumpur")


def add(conn, **kwargs):
    payload = {
        "source": "spectrum",
        "type": "assignment",
        "ext_id": kwargs.pop("ext_id", None) or f"x-{kwargs['title']}",
        "course_id": "c1",
        "course_name": "Data Structures",
        "title": "Item",
    }
    payload.update(kwargs)
    return event_store.upsert_event(conn, payload)["event"]


def test_today_excludes_future_deadline_opened_today(conn):
    now = utcnow()
    add(conn, title="Final report", starts_at=to_iso(now - timedelta(hours=1)), due_at=to_iso(now + timedelta(days=30)))
    titles = [row["title"] for row in services.today(conn)]
    assert "Final report" not in titles


def test_today_includes_deadline_due_today(conn):
    now_local = local(utcnow(), "Asia/Kuala_Lumpur")
    assert now_local is not None
    now_local = now_local.replace(hour=23, minute=0, second=0, microsecond=0)
    add(conn, title="Due tonight", due_at=to_iso(now_local.astimezone(timezone.utc)))
    assert "Due tonight" in [row["title"] for row in services.today(conn)]


def test_upcoming_ignores_past_start_without_due_date(conn):
    add(conn, title="Opened in November", starts_at=to_iso(utcnow() - timedelta(days=30)))
    assert services.upcoming(conn, days=7) == []


def test_upcoming_includes_near_due(conn):
    add(conn, title="Due in two days", due_at=to_iso(utcnow() + timedelta(days=2)))
    assert "Due in two days" in [row["title"] for row in services.upcoming(conn, days=7)]


def test_attendance_read_model_closes_past_window(conn):
    conn.execute(
        """INSERT INTO attendance_sessions(uid, course_id, course_name, name, url, opens_at, closes_at,
               status, submission_status, first_seen_at, last_seen_at, raw)
           VALUES('a1','c1','Data','Week 3','http://x',?,?,'open','not_submitted',?,?, '{}')""",
        (
            to_iso(utcnow() - timedelta(hours=3)),
            to_iso(utcnow() - timedelta(hours=1)),
            to_iso(utcnow() - timedelta(hours=3)),
            to_iso(utcnow() - timedelta(hours=3)),
        ),
    )
    assert services.attendance_sessions(conn, include_closed=False) == []
    all_rows = services.attendance_sessions(conn, include_closed=True)
    assert all_rows[0]["status"] == "closed"


def test_workload_counts_due_items(conn):
    add(conn, title="Essay", due_at=to_iso(utcnow() + timedelta(days=2)))
    buckets = services.workload_by_day(conn, days=7)
    assert sum(b["count"] for b in buckets) == 1
