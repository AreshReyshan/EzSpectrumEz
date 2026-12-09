"""Populate a throwaway database with demo academic data — development only.

This is NOT used by the application at runtime and never touches a production
database unless you point it there yourself.  It exists so the dashboard can be
reviewed (and screenshotted) without a live Spectrum account.

    python tools/seed_demo.py --yes-i-know

Set EZSPECTRUM_DB to target a specific database file.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ezspectrum import db, events as event_store, settings as settings_store
from ezspectrum.config import Config
from ezspectrum.timeutil import now_iso, to_iso, tz

TZ = tz("Asia/Kuala_Lumpur")
NOW = datetime.now(timezone.utc)

COURSES = [
    ("101", "Data Structures", "WIX1002"),
    ("102", "Algorithm Design", "WIA1002"),
    ("103", "Software Engineering", "WIB1001"),
    ("104", "Professional Ethics", "WIX2001"),
]


def at(days: int, hour: int = 23, minute: int = 55) -> str:
    base = (NOW + timedelta(days=days)).astimezone(TZ)
    base = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return to_iso(base)


EVENTS = [
    ("101", "Data Structures", "assignment", "Assignment: Lab 3 report", "Submit the PDF through Spectrum. Late submissions lose 10% per day.", at(4)),
    ("101", "Data Structures", "quiz", "Quiz 2 (10%)", "Covers trees and hashing.", at(6, 10)),
    ("101", "Data Structures", "exam", "Final Examination", "Venue to be announced by the faculty.", at(13, 9)),
    ("102", "Algorithm Design", "test", "Class Test 2", "Open book, 90 minutes.", at(8, 9)),
    ("102", "Algorithm Design", "quiz", "Quiz 3", "", at(9, 10)),
    ("103", "Software Engineering", "assignment", "Assignment: Group project proposal", "One page proposal, one per group.", at(10)),
    ("103", "Software Engineering", "assignment", "Assignment: Usability test report", "", at(11)),
    ("104", "Professional Ethics", "assignment", "Assignment: Ethics reflection essay", "", at(-1)),
]

ANNOUNCEMENTS = [
    ("101", "Data Structures", "Week 6 lecture moved to Zoom", "This week's lecture is online. The link is posted in the course page.", -1),
    ("103", "Software Engineering", "Project groups published", "Check the group list on Spectrum before Friday.", -2),
    ("102", "Algorithm Design", "Lab 4 released", "Lab 4 is available. Bring your laptop.", -3),
]

MATERIALS = [
    ("101", "Data Structures", "Lecture 6 — Trees.pdf", "Week 6"),
    ("101", "Data Structures", "Tutorial 5.pdf", "Week 5"),
    ("102", "Algorithm Design", "Dynamic programming notes.pdf", "Week 6"),
]


def main() -> int:
    parser = argparse.ArgumentParser(description="Seed demo data (development only)")
    parser.add_argument("--yes-i-know", action="store_true", help="required confirmation")
    args = parser.parse_args()
    if not args.yes_i_know:
        print("Refusing to write demo data without --yes-i-know", file=sys.stderr)
        return 2

    cfg = Config()
    db.init_db(cfg.db_path)
    stamp = now_iso()
    with db.session(cfg.db_path) as conn:
        for cid, fullname, shortname in COURSES:
            conn.execute(
                """INSERT INTO courses(id, fullname, shortname, category, summary, visible, first_seen_at, last_seen_at)
                   VALUES(?, ?, ?, '', '', 1, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET fullname=excluded.fullname, last_seen_at=excluded.last_seen_at""",
                (cid, fullname, shortname, stamp, stamp),
            )
        for cid, course_name, kind, title, description, due in EVENTS:
            event_store.upsert_event(
                conn,
                {
                    "source": "spectrum",
                    "type": kind,
                    "ext_id": f"demo-{title}",
                    "course_id": cid,
                    "course_name": course_name,
                    "title": title,
                    "description": description,
                    "due_at": due,
                    "url": f"https://spectrum.um.edu.my/course/view.php?id={cid}",
                    "raw": {"demo": True},
                },
            )
        # One deadline that moved, to exercise change tracking.
        event_store.upsert_event(
            conn,
            {
                "source": "spectrum",
                "type": "assignment",
                "ext_id": "demo-Assignment: Lab 3 report",
                "course_id": "101",
                "course_name": "Data Structures",
                "title": "Assignment: Lab 3 report",
                "description": "Submit the PDF through Spectrum. Late submissions lose 10% per day.",
                "due_at": at(5),
                "url": "https://spectrum.um.edu.my/course/view.php?id=101",
            },
        )
        for cid, course_name, title, body, days in ANNOUNCEMENTS:
            conn.execute(
                """INSERT OR IGNORE INTO announcements(uid, course_id, course_name, title, body, url, author, published_at, first_seen_at)
                   VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    f"demo-ann-{title}",
                    cid,
                    course_name,
                    title,
                    body,
                    f"https://spectrum.um.edu.my/course/view.php?id={cid}",
                    "Course lecturer",
                    at(days, 8),
                    at(days, 8),
                ),
            )
        for cid, course_name, name, section in MATERIALS:
            conn.execute(
                """INSERT OR IGNORE INTO materials(uid, course_id, course_name, name, url, section, first_seen_at)
                   VALUES(?, ?, ?, ?, ?, ?, ?)""",
                (
                    f"demo-mat-{name}",
                    cid,
                    course_name,
                    name,
                    "https://spectrum.um.edu.my/mod/resource/view.php?id=1",
                    section,
                    stamp,
                ),
            )
        conn.execute(
            """INSERT OR REPLACE INTO attendance_sessions(uid, course_id, course_name, name, url, opens_at,
                   closes_at, status, submission_status, first_seen_at, last_seen_at, raw)
               VALUES('demo-att-1', '101', 'Data Structures', 'Week 6 lecture', ?, ?, ?, 'open',
                      'not_submitted', ?, ?, '{}')""",
            (
                "https://spectrum.um.edu.my/mod/attendance/view.php?id=903",
                to_iso(NOW - timedelta(hours=1)),
                to_iso(NOW + timedelta(hours=3)),
                stamp,
                stamp,
            ),
        )
        settings_store.update(conn, {"notifications_enabled": True})
    print(f"seeded demo data into {cfg.db_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
