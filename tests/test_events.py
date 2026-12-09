from __future__ import annotations

from datetime import timedelta

import pytest

from ezspectrum import events as event_store
from ezspectrum.timeutil import now_iso, parse_iso, to_iso, utcnow


def make_event(**overrides):
    payload = {
        "source": "spectrum",
        "type": "assignment",
        "ext_id": "assign:101",
        "course_id": "c1",
        "course_name": "Data Structures",
        "title": "Lab 3 report",
        "description": "Submit the report",
        "due_at": to_iso(utcnow() + timedelta(days=5)),
    }
    payload.update(overrides)
    return payload


def test_upsert_is_idempotent(conn):
    first = event_store.upsert_event(conn, make_event())
    assert first["created"] is True
    second = event_store.upsert_event(conn, make_event())
    assert second["created"] is False
    assert second["changed"] == []
    count = conn.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"]
    assert count == 1


def test_deadline_change_is_tracked(conn):
    event_store.upsert_event(conn, make_event())
    moved = event_store.upsert_event(conn, make_event(due_at=to_iso(utcnow() + timedelta(days=7))))
    assert "due_at" in moved["changed"]
    assert moved["event"]["revision"] == 2
    changes = conn.execute("SELECT * FROM event_changes").fetchall()
    assert len(changes) == 1
    assert changes[0]["field"] == "due_at"
    assert changes[0]["notified"] == 0


def test_completion_survives_rescrape(conn):
    first = event_store.upsert_event(conn, make_event())
    event_store.set_completed(conn, first["uid"], True)
    event_store.upsert_event(conn, make_event(due_at=to_iso(utcnow() + timedelta(days=6))))
    row = event_store.get(conn, first["uid"])
    assert row["completed_at"] is not None


def test_same_title_different_course_is_not_duplicated_by_ext_id_but_distinct_events(conn):
    event_store.upsert_event(conn, make_event(course_id="c1", course_name="Data Structures"))
    event_store.upsert_event(conn, make_event(course_id="c2", course_name="Algorithms"))
    assert conn.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"] == 2


def test_mark_missing_cancels_and_guards_empty_set(conn):
    first = event_store.upsert_event(conn, make_event())
    other = event_store.upsert_event(conn, make_event(ext_id="assign:102", title="Lab 4"))
    assert event_store.mark_missing(conn, "spectrum", []) == 0
    cancelled = event_store.mark_missing(conn, "spectrum", [other["uid"]], types=("assignment",))
    assert cancelled == 1
    assert event_store.get(conn, first["uid"])["status"] == "cancelled"
    assert event_store.get(conn, other["uid"])["status"] == "open"


def test_type_normalisation():
    assert event_store.normalise_type("assign") == "assignment"
    assert event_store.normalise_type("quiz") == "quiz"
    assert event_store.normalise_type("", "Final Examination") == "exam"
    assert event_store.normalise_type("", "Class Test 2") == "test"
    assert event_store.normalise_type("forum", "Week 3 notes") == "other"


def test_personal_task_lifecycle(conn):
    task = event_store.add_personal_task(conn, title="Print report", due_at=to_iso(utcnow() + timedelta(days=1)))
    assert task["source"] == "manual"
    assert task["type"] == "personal"
    completed = event_store.set_completed(conn, task["uid"], True)
    assert completed["status"] == "completed"
    assert event_store.delete(conn, task["uid"]) is True
    assert event_store.get(conn, task["uid"]) is None


def test_cannot_delete_spectrum_event(conn):
    row = event_store.upsert_event(conn, make_event())
    with pytest.raises(PermissionError):
        event_store.delete(conn, row["uid"])


def test_decorate_flags_overdue(conn):
    event = event_store.upsert_event(conn, make_event(due_at=to_iso(utcnow() - timedelta(days=2))))["event"]
    decorated = event_store.decorate(event)
    assert decorated["overdue"] is True
    assert decorated["minutes_left"] < 0
