"""Spectrum collection: courses, academic events, announcements, materials, attendance.

Design rules that matter here:

* Only documented Moodle web-service functions are called.  Attendance uses the
  Attendance plugin's web pages because no core web service exposes it; when the
  site's HTML differs from what we can parse the session is recorded with
  ``status: unknown`` rather than guessed.
* A failure in one collector never aborts the others, and a partially failed
  scrape never cancels existing events (``mark_missing`` is only applied to the
  kinds that were collected successfully).
* Change detection lives in :mod:`ezspectrum.events`; this module only reports
  what it saw.
"""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup

from .. import db, events as event_store
from ..timeutil import now_iso, parse_iso, to_iso, utcnow
from .client import AuthExpired, NotConfigured, SpectrumClient, SpectrumError

logger = logging.getLogger(__name__)

STATUS_WORDS = {
    "present": "present",
    "absent": "absent",
    "late": "late",
    "excused": "excused",
    "not submitted": "not_submitted",
    "submitted": "submitted",
}


@dataclass
class ScrapeResult:
    ok: bool = False
    skipped: str | None = None
    courses: int = 0
    events: int = 0
    announcements: int = 0
    materials: int = 0
    attendance: int = 0
    errors: list[str] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "skipped": self.skipped,
            "courses": self.courses,
            "events": self.events,
            "announcements": self.announcements,
            "materials": self.materials,
            "attendance": self.attendance,
            "errors": self.errors,
            "stats": self.stats,
        }


def strip_html(html: str | None) -> str:
    """Plain text from Moodle HTML, keeping paragraph breaks but not inline noise."""
    if not html:
        return ""
    soup = BeautifulSoup(str(html), "html.parser")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for tag in soup.find_all(["p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol"]):
        tag.append("\n")
    text = soup.get_text(" ")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{2,}", "\n", text)
    return text.strip()


_HUMAN_FORMATS = (
    "%A, %d %B %Y, %I:%M %p",
    "%A, %d %B %Y, %I:%M%p",
    "%a, %d %b %Y, %I:%M %p",
    "%d %B %Y, %I:%M %p",
    "%d %b %Y, %I:%M %p",
    "%d/%m/%Y %H:%M",
    "%d/%m/%Y",
    "%Y-%m-%d %H:%M",
)


def parse_human_datetime(text: str | None, tz_name: str | None = None) -> str | None:
    """Parse the date text the Attendance/Calendar pages render.  None if unsure."""
    if not text:
        return None
    cleaned = re.sub(r"\s+", " ", text).strip().rstrip(",")
    cleaned = re.sub(r"\(.*?\)", "", cleaned).strip()
    from ..timeutil import tz

    zone = tz(tz_name)
    for fmt in _HUMAN_FORMATS:
        try:
            dt = datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
        return to_iso(dt.replace(tzinfo=zone))
    return None


def _epoch(value: Any) -> str | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return to_iso(datetime.fromtimestamp(number, tz=timezone.utc))


def _uid(*parts: Any) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:32]


STALE_DAYS = 60


def _stale(*values: Any) -> bool:
    """True when every supplied date is older than STALE_DAYS.

    Spectrum returns every assignment ever created, including years-old ones;
    keeping them would bury the current semester in the overdue list.
    """
    cutoff = utcnow() - timedelta(days=STALE_DAYS)
    dates = [parse_iso(value) for value in values if value]
    dates = [d for d in dates if d is not None]
    if not dates:
        return False
    return all(d < cutoff for d in dates)


def _title_key(text: str) -> str:
    """Loose title comparison key: 'TUTORIAL 4 (OCC1) is due' == 'TUTORIAL 4 (OCC1)'."""
    lowered = re.sub(r"\bis due\b", " ", (text or "").lower())
    return re.sub(r"[^a-z0-9]+", "", lowered)


class SpectrumScraper:
    def __init__(self, client: SpectrumClient, db_path=None):
        self.client = client
        self.db_path = db_path
        self.base = (client.base_url or "").rstrip("/")

    # ------------------------------------------------------------------ run
    def run(self, *, include_attendance: bool = True) -> ScrapeResult:
        result = ScrapeResult()
        started = now_iso()
        run_id = None
        with db.session(self.db_path) as conn:
            cur = conn.execute(
                "INSERT INTO scrape_runs(kind, started_at) VALUES('spectrum', ?)", (started,)
            )
            run_id = cur.lastrowid

        try:
            courses = self.collect_courses()
            result.courses = len(courses)
            result.stats["courses"] = len(courses)
            course_ids = [c["id"] for c in courses]

            payloads = self.collect_events(courses, result)
            attendance = self.collect_attendance(courses, result) if include_attendance else []
            announcements = self.collect_announcements(course_ids, result)
            materials = self.collect_materials(course_ids, result)

            with db.session(self.db_path) as conn:
                self.ingest(conn, courses, payloads, attendance, announcements, materials, result)
            result.ok = True
        except (AuthExpired, NotConfigured) as exc:
            result.errors.append(str(exc))
            result.skipped = str(exc)
        except SpectrumError as exc:
            result.errors.append(str(exc))
        except Exception as exc:  # never let a collector crash the scheduler
            logger.exception("Spectrum scrape failed")
            result.errors.append(f"{type(exc).__name__}: {exc}")
        finally:
            with db.session(self.db_path) as conn:
                conn.execute(
                    "UPDATE scrape_runs SET finished_at=?, ok=?, error=?, stats=? WHERE id=?",
                    (now_iso(), 1 if result.ok else 0, "; ".join(result.errors) or None, db.json_dumps(result.as_dict()), run_id),
                )
        return result

    # ------------------------------------------------------------- ingestion
    def ingest(
        self,
        conn: sqlite3.Connection,
        courses: list[dict[str, Any]],
        payloads: list[dict[str, Any]],
        attendance: list[dict[str, Any]],
        announcements: list[dict[str, Any]],
        materials: list[dict[str, Any]],
        result: ScrapeResult,
    ) -> None:
        stamp = now_iso()
        for course in courses:
            conn.execute(
                """INSERT INTO courses(id, fullname, shortname, category, summary, visible, first_seen_at, last_seen_at)
                   VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET fullname=excluded.fullname, shortname=excluded.shortname,
                       category=excluded.category, summary=excluded.summary, visible=excluded.visible,
                       last_seen_at=excluded.last_seen_at""",
                (
                    course["id"], course.get("fullname", ""), course.get("shortname", ""),
                    course.get("category", ""), course.get("summary", "")[:4000],
                    1 if course.get("visible", 1) else 0, stamp, stamp,
                ),
            )

        seen: list[str] = []
        for payload in payloads:
            res = event_store.upsert_event(conn, payload)
            seen.append(res["uid"])
            if res["created"]:
                result.events += 1

        kinds = result.stats.get("ok_kinds") or []
        for kind in kinds:
            event_store.mark_missing(conn, "spectrum", seen, types=(kind,))

        for session in attendance:
            self._upsert_attendance(conn, session)
        result.attendance = len(attendance)
        attendance_errors = [e for e in result.errors if e.startswith("attendance(")]
        if result.stats.get("attendance_ok") and not attendance_errors:
            self._mark_attendance_closed(conn, {s["uid"] for s in attendance})

        for item in announcements:
            conn.execute(
                """INSERT INTO announcements(uid, course_id, course_name, title, body, url, author, published_at, first_seen_at)
                   VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(uid) DO UPDATE SET title=excluded.title, body=excluded.body,
                       url=excluded.url, author=excluded.author, published_at=excluded.published_at""",
                (
                    item["uid"], item.get("course_id"), item.get("course_name", ""), item.get("title", ""),
                    item.get("body", ""), item.get("url", ""), item.get("author", ""),
                    item.get("published_at"), stamp,
                ),
            )
        result.announcements = len(announcements)

        for item in materials:
            conn.execute(
                """INSERT INTO materials(uid, course_id, course_name, name, url, section, first_seen_at)
                   VALUES(?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(uid) DO UPDATE SET name=excluded.name, url=excluded.url,
                       section=excluded.section, course_name=excluded.course_name""",
                (
                    item["uid"], item.get("course_id"), item.get("course_name", ""),
                    item.get("name", ""), item.get("url", ""), item.get("section", ""), stamp,
                ),
            )
        result.materials = len(materials)

    def _upsert_attendance(self, conn: sqlite3.Connection, session: dict[str, Any]) -> None:
        stamp = now_iso()
        conn.execute(
            """INSERT INTO attendance_sessions(uid, course_id, course_name, name, url, opens_at,
                   closes_at, status, submission_status, submission_message, submitted_at,
                   first_seen_at, last_seen_at, raw)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(uid) DO UPDATE SET
                   name=excluded.name, url=excluded.url,
                   opens_at=COALESCE(excluded.opens_at, attendance_sessions.opens_at),
                   closes_at=COALESCE(excluded.closes_at, attendance_sessions.closes_at),
                   status=excluded.status,
                   submission_status=CASE
                       WHEN attendance_sessions.submission_status IN ('submitted','present','late','excused')
                            THEN attendance_sessions.submission_status
                       ELSE excluded.submission_status END,
                   last_seen_at=excluded.last_seen_at, raw=excluded.raw""",
            (
                session["uid"], session.get("course_id"), session.get("course_name", ""),
                session.get("name", ""), session.get("url", ""), session.get("opens_at"),
                session.get("closes_at"), session.get("status", "unknown"),
                session.get("submission_status", "not_submitted"), session.get("submission_message"),
                session.get("submitted_at"), stamp, stamp, db.json_dumps(session.get("raw") or {}),
            ),
        )
        row = conn.execute("SELECT * FROM attendance_sessions WHERE uid=?", (session["uid"],)).fetchone()
        if row:
            event_store.contribute_attendance_event(conn, dict(row))

    def _mark_attendance_closed(self, conn: sqlite3.Connection, seen: set[str]) -> None:
        if not seen:
            return
        placeholders = ",".join("?" for _ in seen)
        conn.execute(
            f"UPDATE attendance_sessions SET status='closed', last_seen_at=? "
            f"WHERE status='open' AND uid NOT IN ({placeholders})",
            [now_iso(), *seen],
        )

    # ------------------------------------------------------------- collectors
    def collect_courses(self) -> list[dict[str, Any]]:
        if self.client.mode == "token":
            info = self.client.rest("core_webservice_get_site_info")
            userid = info.get("userid")
            data = self.client.rest("core_enrol_get_users_courses", userid=userid)
            return [
                {
                    "id": str(c.get("id")),
                    "fullname": c.get("fullname") or c.get("shortname") or "",
                    "shortname": c.get("shortname") or "",
                    "category": str(c.get("category") or ""),
                    "summary": strip_html(c.get("summary")),
                    "visible": c.get("visible", 1),
                }
                for c in data or []
            ]
        if self.client.mode == "cookie":
            soup = self.client.soup("/my/courses.php")
            found: dict[str, dict[str, Any]] = {}
            for link in soup.select('a[href*="/course/view.php?id="]'):
                href = link.get("href") or ""
                qs = parse_qs(urlparse(href).query)
                cid = (qs.get("id") or [""])[0]
                name = link.get_text(" ", strip=True)
                if cid and name and cid not in found:
                    found[cid] = {
                        "id": cid,
                        "fullname": name,
                        "shortname": name[:24],
                        "category": "",
                        "summary": "",
                        "visible": 1,
                    }
            return list(found.values())
        raise NotConfigured("No Spectrum credential configured")

    def collect_events(self, courses: list[dict[str, Any]], result: ScrapeResult) -> list[dict[str, Any]]:
        course_ids = [c["id"] for c in courses]
        names = {c["id"]: c["fullname"] for c in courses}
        payloads: list[dict[str, Any]] = []
        ok_kinds: list[str] = []

        if self.client.mode != "token":
            result.errors.append("Event scraping needs a web-service token; cookie mode only reads attendance")
            result.stats["ok_kinds"] = ok_kinds
            return payloads

        # Assignments -------------------------------------------------------
        try:
            data = self.client.rest("mod_assign_get_assignments", courseids=course_ids)
            for course in data.get("courses", []) if isinstance(data, dict) else []:
                for item in course.get("assignments", []):
                    title = item.get("name") or "Assignment"
                    due = _epoch(item.get("duedate"))
                    if _stale(due, _epoch(item.get("cutoffdate"))):
                        continue
                    payloads.append(
                        {
                            "source": "spectrum",
                            "type": event_store.normalise_type("assign", title),
                            "ext_id": f"assign:{item.get('id')}",
                            "course_id": str(item.get("course") or course.get("id")),
                            "course_name": names.get(str(item.get("course") or course.get("id")), course.get("fullname", "")),
                            "title": title,
                            "description": strip_html(item.get("intro") or item.get("description")),
                            "starts_at": _epoch(item.get("allowsubmissionsfromdate")),
                            "due_at": due,
                            "ends_at": _epoch(item.get("cutoffdate")),
                            "url": f"{self.base}/mod/assign/view.php?id={item.get('cmid')}",
                            "raw": {"module": "assign", "id": item.get("id")},
                        }
                    )
            ok_kinds.append("assignment")
        except SpectrumError as exc:
            result.errors.append(f"assignments: {exc}")

        # Quizzes -----------------------------------------------------------
        try:
            data = self.client.rest("mod_quiz_get_quizzes_by_courses", courseids=course_ids)
            for item in data.get("quizzes", []) if isinstance(data, dict) else []:
                title = item.get("name") or "Quiz"
                quiz_type = event_store.normalise_type("quiz", title)
                opens = _epoch(item.get("timeopen"))
                closes = _epoch(item.get("timeclose"))
                if _stale(closes, opens):
                    continue
                payloads.append(
                    {
                        "source": "spectrum",
                        "type": quiz_type,
                        "ext_id": f"quiz:{item.get('id')}",
                        "course_id": str(item.get("course")),
                        "course_name": names.get(str(item.get("course")), ""),
                        "title": title,
                        "description": strip_html(item.get("intro")),
                        "starts_at": opens,
                        "due_at": closes,
                        "ends_at": closes,
                        "url": f"{self.base}/mod/quiz/view.php?id={item.get('coursemodule')}",
                        "raw": {"module": "quiz", "id": item.get("id")},
                    }
                )
            ok_kinds.append(quiz_type if quiz_type in {"quiz", "test", "exam"} else "quiz")
        except SpectrumError as exc:
            result.errors.append(f"quizzes: {exc}")

        # Calendar fallback for anything else (custom events, exams, tests) --
        collected_keys = {(p.get("course_id") or "", _title_key(p.get("title") or "")) for p in payloads}
        try:
            start = int(utcnow().timestamp()) - 30 * 86400
            end = int(utcnow().timestamp()) + 365 * 86400
            covered = {p["ext_id"].split(":", 1)[1] for p in payloads if p.get("ext_id")}
            seen_calendar: set[str] = set()
            cursor = start
            calendar_events: list[dict[str, Any]] = []
            for _page in range(5):  # the endpoint caps limitnum at 50
                data = self.client.rest(
                    "core_calendar_get_action_events_by_timesort",
                    limitnum=50,
                    timesortfrom=cursor,
                    timesortto=end,
                )
                batch = list((data or {}).get("events", []) or [])
                fresh = [item for item in batch if str(item.get("id")) not in seen_calendar]
                for item in fresh:
                    seen_calendar.add(str(item.get("id")))
                    calendar_events.append(item)
                if len(batch) < 50 or not batch:
                    break
                cursor = max(int(item.get("timesort") or cursor) for item in batch) + 1
            for item in calendar_events:
                module = (item.get("modulename") or "").lower()
                instance = str(item.get("instance") or item.get("id"))
                title = item.get("name") or "Academic event"
                course_id = str((item.get("course") or {}).get("id") or item.get("courseid") or "")
                if module in {"assign", "quiz"} and instance in covered:
                    continue
                # Calendar "… is due" entries mirror an assignment/quiz we already
                # stored with richer fields. Match on course + title instead of
                # module name so genuine calendar-only items (e.g. an exam entry)
                # are still kept.
                if (course_id, _title_key(title)) in collected_keys:
                    continue
                if item.get("eventtype") not in {None, "due", "open", "close"}:
                    continue
                due = item.get("timesort")
                if _stale(_epoch(due)):
                    continue
                payloads.append(
                    {
                        "source": "spectrum",
                        "type": event_store.normalise_type(module, title),
                        "ext_id": f"cal:{item.get('id')}",
                        "course_id": course_id,
                        "course_name": (item.get("course") or {}).get("fullname", ""),
                        "title": title,
                        "description": strip_html(item.get("description")),
                        "starts_at": _epoch(due) if item.get("eventtype") in {"open", None} else None,
                        "due_at": _epoch(due) if item.get("eventtype") in {"due", "close", None} else None,
                        "url": item.get("url") or f"{self.base}/calendar/view.php",
                        "raw": {"module": module, "eventtype": item.get("eventtype")},
                    }
                )
            ok_kinds.append("other")
        except SpectrumError as exc:
            result.errors.append(f"calendar: {exc}")

        result.stats["ok_kinds"] = sorted(set(ok_kinds))
        return payloads

    def collect_announcements(self, course_ids: list[str], result: ScrapeResult) -> list[dict[str, Any]]:
        if self.client.mode != "token":
            return []
        items: list[dict[str, Any]] = []
        try:
            forums = self.client.rest("mod_forum_get_forums_by_courses", courseids=course_ids)
        except SpectrumError as exc:
            result.errors.append(f"forums: {exc}")
            return []
        names = {c["id"]: c.get("fullname", "") for c in self._course_cache()}
        for forum in forums or []:
            if not isinstance(forum, dict):
                continue
            label = f"{forum.get('name', '')} {forum.get('type', '')}".lower()
            if "news" not in label and "announce" not in label:
                continue
            try:
                data = self.client.rest(
                    "mod_forum_get_forum_discussions",
                    forumid=forum.get("id"),
                    page=0,
                    perpage=20,
                    sortorder=-1,
                )
            except SpectrumError as exc:
                result.errors.append(f"discussions({forum.get('id')}): {exc}")
                continue
            course_id = str(forum.get("course") or "")
            for disc in (data or {}).get("discussions", []):
                title = disc.get("name") or disc.get("subject") or "Announcement"
                items.append(
                    {
                        "uid": _uid("announcement", forum.get("id"), disc.get("id")),
                        "course_id": course_id,
                        "course_name": names.get(course_id, ""),
                        "title": title,
                        "body": strip_html(disc.get("message")),
                        "url": f"{self.base}/mod/forum/discuss.php?d={disc.get('discussion') or disc.get('id')}",
                        "author": (disc.get("userfullname") or ""),
                        "published_at": _epoch(disc.get("created")),
                    }
                )
        return items

    def collect_materials(self, course_ids: list[str], result: ScrapeResult) -> list[dict[str, Any]]:
        if self.client.mode != "token":
            return []
        items: list[dict[str, Any]] = []
        names = {c["id"]: c.get("fullname", "") for c in self._course_cache()}
        for course_id in course_ids:
            try:
                sections = self.client.rest("core_course_get_contents", courseid=course_id)
            except SpectrumError as exc:
                result.errors.append(f"contents({course_id}): {exc}")
                continue
            for section in sections or []:
                section_name = section.get("name") or ""
                for module in section.get("modules", []):
                    if module.get("modname") not in {"resource", "folder", "url", "page", "book", "file"}:
                        continue
                    module_name = module.get("name") or "Material"
                    url = module.get("url") or ""
                    for content in module.get("contents") or []:
                        file_url = content.get("fileurl") or url
                        if not file_url:
                            continue
                        name = content.get("filename") or module_name
                        items.append(
                            {
                                "uid": _uid("material", course_id, file_url),
                                "course_id": course_id,
                                "course_name": names.get(course_id, ""),
                                "name": name,
                                "url": file_url,
                                "section": section_name,
                            }
                        )
                    if not module.get("contents") and url:
                        items.append(
                            {
                                "uid": _uid("material", course_id, url),
                                "course_id": course_id,
                                "course_name": names.get(course_id, ""),
                                "name": module_name,
                                "url": url,
                                "section": section_name,
                            }
                        )
        return items

    def _course_cache(self) -> list[dict[str, Any]]:
        with db.session(self.db_path) as conn:
            rows = conn.execute("SELECT id, fullname FROM courses").fetchall()
        return [dict(r) for r in rows]

    def collect_attendance(self, courses: list[dict[str, Any]], result: ScrapeResult) -> list[dict[str, Any]]:
        """Read Attendance plugin sessions from the web UI (cookie mode only)."""
        if self.client.mode != "cookie":
            result.stats["attendance_note"] = (
                "Attendance plugin has no core web service; supply a session cookie to read it"
            )
            return []
        modules = self._attendance_modules(courses, result)
        sessions: list[dict[str, Any]] = []
        seen_ok = False
        for module in modules:
            try:
                soup = self.client.soup("/mod/attendance/view.php", id=module["cmid"])
            except AuthExpired:
                raise
            except SpectrumError as exc:
                result.errors.append(f"attendance({module['cmid']}): {exc}")
                continue
            seen_ok = True
            sessions.extend(self.parse_attendance_view(soup, module, self.base))
        result.stats["attendance_ok"] = seen_ok
        return sessions

    def _attendance_modules(self, courses: list[dict[str, Any]], result: ScrapeResult) -> list[dict[str, Any]]:
        modules: list[dict[str, Any]] = []
        if self.client.mode != "token":
            # Cookie mode: find attendance links on each course page.
            for course in courses:
                try:
                    soup = self.client.soup("/course/view.php", id=course["id"])
                except AuthExpired:
                    raise
                except SpectrumError as exc:
                    result.errors.append(f"course({course['id']}): {exc}")
                    continue
                for link in soup.select('a[href*="/mod/attendance/view.php"]'):
                    href = link.get("href") or ""
                    cmid = (parse_qs(urlparse(href).query).get("id") or [""])[0]
                    if not cmid:
                        continue
                    modules.append(
                        {
                            "cmid": cmid,
                            "course_id": course["id"],
                            "course_name": course.get("fullname", ""),
                            "name": link.get_text(" ", strip=True) or "Attendance",
                        }
                    )
            return modules
        for course in courses:
            try:
                sections = self.client.rest("core_course_get_contents", courseid=course["id"])
            except SpectrumError:
                continue
            for section in sections or []:
                for module in section.get("modules", []):
                    if module.get("modname") != "attendance":
                        continue
                    cmid = str(module.get("id"))
                    modules.append(
                        {
                            "cmid": cmid,
                            "course_id": course["id"],
                            "course_name": course.get("fullname", ""),
                            "name": module.get("name") or "Attendance",
                        }
                    )
        return modules

    # ---------------------------------------------------------------- parsing
    def parse_attendance_view(
        self, soup: BeautifulSoup, module: dict[str, Any], base_url: str
    ) -> list[dict[str, Any]]:
        """Extract the sessions a student can see on mod/attendance/view.php."""
        sessions: dict[str, dict[str, Any]] = {}
        for link in soup.select('a[href*="attendance.php"]'):
            href = link.get("href") or ""
            query = parse_qs(urlparse(href).query)
            sessid = (query.get("sessid") or [""])[0]
            if not sessid:
                continue
            row = link.find_parent("tr")
            cells = [c.get_text(" ", strip=True) for c in row.find_all(["td", "th"])] if row else []
            cells = [c for c in cells if c]
            opens = None
            for cell in cells:
                opens = parse_human_datetime(cell)
                if opens:
                    break
            status_text = " ".join(cells).lower()
            submission = "not_submitted"
            for word, mapped in STATUS_WORDS.items():
                if word in status_text:
                    submission = mapped
                    break
            description = ""
            for cell in cells:
                if parse_human_datetime(cell) or cell.lower() in STATUS_WORDS:
                    continue
                if len(cell) > len(description) and not cell.lower().startswith(("take", "submit", "edit")):
                    description = cell
            sessions[sessid] = {
                "uid": _uid("attendance", module["course_id"], module["cmid"], sessid),
                "course_id": module["course_id"],
                "course_name": module.get("course_name", ""),
                "name": description or module.get("name") or f"Attendance session {sessid}",
                "url": urljoin(base_url + "/", href),
                "opens_at": opens,
                "closes_at": None,
                "status": "open",
                "submission_status": submission,
                "raw": {"cmid": module["cmid"], "sessid": sessid, "cells": cells[:6]},
            }
        return list(sessions.values())


def latest_run(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM scrape_runs ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return None
    data = dict(row)
    data["stats"] = db.json_loads(data.get("stats"), {})
    return data
