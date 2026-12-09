from __future__ import annotations

from ezspectrum import db, ics
from ezspectrum.timeutil import parse_iso

SAMPLE = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Moodle//Calendar//EN
BEGIN:VEVENT
UID:assign-2041@spectrum.um.edu.my
SUMMARY:Assignment: Lab 3 report
DESCRIPTION:Submit the PDF to Spectrum.\\nLate work is penalised.
DTSTART:20261215T000000Z
DTEND:20261218T155500Z
LOCATION:WIX1002 Data Structures
CATEGORIES:Assignment
END:VEVENT
BEGIN:VEVENT
UID:quiz-88@spectrum.um.edu.my
SUMMARY:Quiz 2 (10%)
DTSTART:20261220T020000Z
DTEND:20261220T030000Z
END:VEVENT
END:VCALENDAR
"""


def test_parse_ics(conn):
    items = ics.parse_ics(SAMPLE, "moodle.ics")
    assert len(items) == 2
    first = items[0]
    assert first["title"] == "Assignment: Lab 3 report"
    assert first["type"] == "assignment"
    assert first["course_name"] == "WIX1002 Data Structures"
    assert "Late work is penalised" in first["description"]
    assert parse_iso(first["due_at"]).hour == 15
    assert items[1]["type"] == "quiz"


def test_ingest_is_idempotent(conn):
    first = ics.ingest(conn, SAMPLE, "moodle.ics")
    assert first == {"parsed": 2, "created": 2, "updated": 0, "filename": "moodle.ics"}
    second = ics.ingest(conn, SAMPLE, "moodle.ics")
    assert second["created"] == 0
    assert conn.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"] == 2


def test_export_roundtrip(conn):
    ics.ingest(conn, SAMPLE, "moodle.ics")
    exported = ics.export(conn)
    assert exported.startswith("BEGIN:VCALENDAR")
    assert exported.count("BEGIN:VEVENT") == 2
    assert "UID:" in exported
    reparsed = ics.parse_ics(exported, "export.ics")
    assert len(reparsed) == 2
    titles = {item["title"] for item in reparsed}
    assert "Assignment: Lab 3 report" in titles


def test_rejects_oversized_payload():
    try:
        ics.parse_ics("BEGIN:VCALENDAR" + ("x" * (ics.MAX_BYTES + 10)), "big.ics")
    except ValueError as exc:
        assert "10 MB" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("oversized calendar was accepted")
