from __future__ import annotations

from datetime import datetime, timezone

from ezspectrum import db
from ezspectrum.spectrum.client import SpectrumClient
from ezspectrum.spectrum.scraper import SpectrumScraper, parse_human_datetime

EPOCH = int(datetime(2026, 12, 20, 15, 55, tzinfo=timezone.utc).timestamp())


def fake_rest(function, **params):
    if function == "core_webservice_get_site_info":
        return {"userid": 7, "sitename": "SPeCTRUM", "fullname": "Test Student"}
    if function == "core_enrol_get_users_courses":
        return [
            {
                "id": 101,
                "fullname": "Data Structures",
                "shortname": "WIX1002",
                "category": 3,
                "summary": "<p>Lists, trees, graphs</p>",
                "visible": 1,
            }
        ]
    if function == "mod_assign_get_assignments":
        return {
            "courses": [
                {
                    "id": 101,
                    "fullname": "Data Structures",
                    "assignments": [
                        {
                            "id": 2041,
                            "cmid": 900,
                            "course": 101,
                            "name": "Lab 3 report",
                            "intro": "<p>Submit the <strong>PDF</strong></p>",
                            "duedate": EPOCH,
                            "cutoffdate": 0,
                            "allowsubmissionsfromdate": 0,
                        }
                    ],
                }
            ]
        }
    if function == "mod_quiz_get_quizzes_by_courses":
        return {
            "quizzes": [
                {
                    "id": 88,
                    "coursemodule": 901,
                    "course": 101,
                    "name": "Quiz 2",
                    "intro": "",
                    "timeopen": EPOCH - 86400,
                    "timeclose": EPOCH,
                }
            ]
        }
    if function == "core_calendar_get_action_events_by_timesort":
        return {
            "events": [
                {
                    "id": 555,
                    "name": "Final Examination",
                    "description": "",
                    "timesort": EPOCH + 86400,
                    "courseid": 101,
                    "course": {"id": 101, "fullname": "Data Structures"},
                    "modulename": "quiz",
                    "instance": 999,
                    "eventtype": "due",
                },
                {
                    # Mirrors the quiz collected through mod_quiz; must not duplicate it.
                    "id": 556,
                    "name": "Quiz 2 is due",
                    "description": "",
                    "timesort": EPOCH,
                    "courseid": 101,
                    "course": {"id": 101, "fullname": "Data Structures"},
                    "modulename": "quiz",
                    "instance": 777,
                    "eventtype": "due",
                },
            ]
        }
    if function == "mod_forum_get_forums_by_courses":
        return [{"id": 5, "course": 101, "name": "Announcements", "type": "news"}]
    if function == "mod_forum_get_forum_discussions":
        return {
            "discussions": [
                {
                    "id": 77,
                    "discussion": 77,
                    "name": "Week 5 lecture moved online",
                    "message": "<p>Join the Zoom session.</p>",
                    "created": EPOCH - 7200,
                    "userfullname": "Dr Aisyah",
                }
            ]
        }
    if function == "core_course_get_contents":
        return [
            {
                "name": "Week 1",
                "modules": [
                    {
                        "id": 902,
                        "modname": "resource",
                        "name": "Lecture 1 slides",
                        "url": "https://spectrum.um.edu.my/mod/resource/view.php?id=902",
                        "contents": [
                            {
                                "filename": "lecture1.pdf",
                                "fileurl": "https://spectrum.um.edu.my/pluginfile.php/1/mod_resource/content/0/lecture1.pdf",
                            }
                        ],
                    },
                    {
                        "id": 903,
                        "modname": "attendance",
                        "name": "Attendance",
                        "url": "https://spectrum.um.edu.my/mod/attendance/view.php?id=903",
                    },
                ],
            }
        ]
    raise AssertionError(f"unexpected web service call: {function}")


def make_scraper(db_path):
    client = SpectrumClient(base_url="https://spectrum.um.edu.my", token="test-token", request_interval=0)
    client.rest = fake_rest  # type: ignore[assignment]
    scraper = SpectrumScraper(client, db_path)
    # Attendance needs a browser session; token mode has none, which the scraper reports.
    return scraper


def test_full_scrape_populates_every_store(db_path):
    result = make_scraper(db_path).run()
    assert result.ok is True, result.errors
    assert result.courses == 1
    assert result.announcements == 1
    assert result.materials == 1
    with db.session(db_path) as conn:
        events = {row["title"]: dict(row) for row in conn.execute("SELECT * FROM events")}
        assert "Lab 3 report" in events
        assert events["Lab 3 report"]["type"] == "assignment"
        assert events["Lab 3 report"]["due_at"].startswith("2026-12-20T15:55")
        assert events["Lab 3 report"]["course_name"] == "Data Structures"
        assert "Submit the PDF" in events["Lab 3 report"]["description"]
        assert "Quiz 2" in events
        assert events["Quiz 2"]["type"] == "quiz"
        assert "Final Examination" in events
        assert events["Final Examination"]["type"] == "exam"
        assert "Quiz 2 is due" not in events, "calendar mirror of a collected quiz must be skipped"
        assert conn.execute("SELECT COUNT(*) AS n FROM courses").fetchone()["n"] == 1
        ann = conn.execute("SELECT * FROM announcements").fetchone()
        assert ann["title"] == "Week 5 lecture moved online"
        assert ann["author"] == "Dr Aisyah"
        material = conn.execute("SELECT * FROM materials").fetchone()
        assert material["name"] == "lecture1.pdf"
        run = conn.execute("SELECT * FROM scrape_runs").fetchone()
        assert run["ok"] == 1


def test_second_scrape_does_not_duplicate(db_path):
    scraper = make_scraper(db_path)
    scraper.run()
    with db.session(db_path) as conn:
        first = conn.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"]
    scraper.run()
    with db.session(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"] == first
        assert first == 3


def test_disappearing_activity_is_cancelled(db_path):
    scraper = make_scraper(db_path)
    scraper.run()

    def without_assignment(function, **params):
        if function == "mod_assign_get_assignments":
            return {"courses": [{"id": 101, "fullname": "Data Structures", "assignments": []}]}
        return fake_rest(function, **params)

    scraper.client.rest = without_assignment  # type: ignore[assignment]
    scraper.run()
    with db.session(db_path) as conn:
        row = conn.execute("SELECT * FROM events WHERE title='Lab 3 report'").fetchone()
    assert row["status"] == "cancelled"
    # quizzes were still returned, so they stay open
    with db.session(db_path) as conn:
        quiz = conn.execute("SELECT * FROM events WHERE title='Quiz 2'").fetchone()
    assert quiz["status"] == "open"


def test_attendance_ingestion_creates_calendar_items(db_path):
    scraper = make_scraper(db_path)
    scraper.run()
    payload = [
        {
            "uid": "att-uid-1",
            "course_id": "101",
            "course_name": "Data Structures",
            "name": "Week 5 lecture",
            "url": "https://spectrum.um.edu.my/mod/attendance/attendance.php?id=903&sessid=1",
            "opens_at": "2026-12-10T06:00:00+00:00",
            "closes_at": None,
            "status": "open",
            "submission_status": "not_submitted",
            "raw": {},
        }
    ]
    with db.session(db_path) as conn:
        for session in payload:
            scraper._upsert_attendance(conn, session)
    with db.session(db_path) as conn:
        row = conn.execute("SELECT * FROM attendance_sessions").fetchone()
        assert row["name"] == "Week 5 lecture"
        mirrored = conn.execute("SELECT * FROM events WHERE type='attendance'").fetchone()
        assert mirrored["title"].startswith("Attendance:")


def test_human_datetime_parsing():
    assert parse_human_datetime("Wednesday, 10 December 2026, 2:00 PM") == "2026-12-10T06:00:00+00:00"
    assert parse_human_datetime("2:00 PM") is None


def test_stale_filter_drops_last_year_but_keeps_recent_and_undated():
    from ezspectrum.spectrum.scraper import _stale
    from ezspectrum.timeutil import to_iso, utcnow
    from datetime import timedelta

    assert _stale(to_iso(utcnow() - timedelta(days=400))) is True
    assert _stale(to_iso(utcnow() - timedelta(days=3))) is False
    assert _stale(None) is False
    assert _stale(None, to_iso(utcnow() - timedelta(days=400))) is True
    assert _stale(to_iso(utcnow() + timedelta(days=30))) is False
