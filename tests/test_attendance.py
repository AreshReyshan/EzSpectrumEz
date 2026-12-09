from __future__ import annotations

from bs4 import BeautifulSoup

from ezspectrum import db
from ezspectrum.spectrum.attendance import AttendanceService, parse_session_form
from ezspectrum.spectrum.client import SpectrumClient
from ezspectrum.spectrum.scraper import SpectrumScraper

VIEW_HTML = """
<html><body>
<table class="generaltable">
  <thead><tr><th>Date</th><th>Description</th><th>Status</th><th>Action</th></tr></thead>
  <tbody>
    <tr>
      <td>Wednesday, 10 December 2026, 2:00 PM</td>
      <td>Week 5 lecture</td>
      <td>Present</td>
      <td><a href="/mod/attendance/attendance.php?id=42&amp;sessid=17">Submit</a></td>
    </tr>
    <tr>
      <td>Friday, 12 December 2026, 9:00 AM</td>
      <td>Week 5 tutorial</td>
      <td></td>
      <td><a href="/mod/attendance/attendance.php?id=42&amp;sessid=18">Submit</a></td>
    </tr>
  </tbody>
</table>
</body></html>
"""


def test_parse_attendance_view():
    scraper = SpectrumScraper(SpectrumClient(base_url="https://spectrum.um.edu.my", cookie="X=1"))
    module = {"cmid": "42", "course_id": "c1", "course_name": "Data Structures", "name": "Attendance"}
    sessions = scraper.parse_attendance_view(BeautifulSoup(VIEW_HTML, "html.parser"), module, "https://spectrum.um.edu.my")
    assert len(sessions) == 2
    by_name = {s["name"]: s for s in sessions}
    assert "Week 5 lecture" in by_name
    lecture = by_name["Week 5 lecture"]
    assert lecture["submission_status"] == "present"
    assert lecture["opens_at"].startswith("2026-12-10T06:00")
    assert lecture["url"].endswith("attendance.php?id=42&sessid=17")
    tutorial = by_name["Week 5 tutorial"]
    assert tutorial["submission_status"] == "not_submitted"


FORM_HTML = """
<html><head><script type="text/javascript">
M.cfg = {"wwwroot":"https://spectrum.um.edu.my","sesskey":"sess-key-123"};
</script></head>
<body>
<form method="post" action="https://spectrum.um.edu.my/mod/attendance/attendance.php">
  <input type="hidden" name="sessid" value="17">
  <select name="status"><option value="0">--</option><option value="1">Present</option></select>
  <input type="password" name="studentpassword">
  <button type="submit" name="submitbutton" value="Save">Save</button>
</form>
</body></html>
"""

SUBMITTED_HTML = "<html><body><div class='alert'>Your attendance has been saved.</div></body></html>"
REJECTED_HTML = "<html><body><div class='alert'>Incorrect password</div></body></html>"


class FakeResponse:
    def __init__(self, text, url="https://spectrum.um.edu.my/mod/attendance/attendance.php"):
        self.text = text
        self.url = url
        self.status_code = 200


def test_parse_session_form():
    form = parse_session_form(FORM_HTML)
    assert form.sesskey == "sess-key-123"
    assert form.sessid == "17"
    assert form.has_status_field is True
    assert form.needs_password is True
    assert form.needs_qr is False


def _session(uid="att-1", status="open"):
    return {
        "id": 1,
        "uid": uid,
        "course_id": "c1",
        "course_name": "Data Structures",
        "name": "Week 5 lecture",
        "url": "https://spectrum.um.edu.my/mod/attendance/attendance.php?id=42&sessid=17",
        "opens_at": None,
        "closes_at": None,
        "status": status,
        "submission_status": "not_submitted",
    }


def test_submit_requires_confirmation(conn):
    service = AttendanceService(SpectrumClient(cookie="MoodleSession=x"), None)
    result = service.submit(_session(), confirm=False)
    assert result.ok is False
    assert "confirmation" in result.message.lower()


def test_submit_blocked_when_closed(conn):
    service = AttendanceService(SpectrumClient(cookie="MoodleSession=x"), None)
    result = service.submit(_session(status="closed"), confirm=True)
    assert result.ok is False
    assert "closed" in result.message.lower()


def test_submit_without_cookie_is_refused(conn):
    service = AttendanceService(SpectrumClient(), None)
    result = service.submit(_session(), confirm=True)
    assert result.ok is False
    assert "cookie" in result.message.lower()


def test_successful_submission_is_recorded(db_path):
    client = SpectrumClient(base_url="https://spectrum.um.edu.my", cookie="MoodleSession=x")
    responses = [FakeResponse(FORM_HTML), FakeResponse(SUBMITTED_HTML)]
    client.request = lambda *args, **kwargs: responses.pop(0)
    service = AttendanceService(client, db_path)
    with db.session(db_path) as conn:
        conn.execute(
            """INSERT INTO attendance_sessions(uid, course_id, course_name, name, url, status,
                   submission_status, first_seen_at, last_seen_at, raw)
               VALUES('att-1', 'c1', 'Data Structures', 'Week 5 lecture', 'http://x', 'open',
                      'not_submitted', '2026-12-09T00:00:00+00:00', '2026-12-09T00:00:00+00:00', '{}')"""
        )
    result = service.submit(_session(), confirm=True)
    assert result.ok is True
    with db.session(db_path) as conn:
        row = conn.execute("SELECT * FROM attendance_sessions WHERE uid='att-1'").fetchone()
    assert row["submission_status"] == "submitted"
    assert row["submitted_at"]


def test_rejected_submission_is_not_reported_as_success(db_path):
    client = SpectrumClient(base_url="https://spectrum.um.edu.my", cookie="MoodleSession=x")
    responses = [FakeResponse(FORM_HTML), FakeResponse(REJECTED_HTML)]
    client.request = lambda *args, **kwargs: responses.pop(0)
    service = AttendanceService(client, db_path)
    with db.session(db_path) as conn:
        conn.execute(
            """INSERT INTO attendance_sessions(uid, course_id, course_name, name, url, status,
                   submission_status, first_seen_at, last_seen_at, raw)
               VALUES('att-1', 'c1', 'Data Structures', 'Week 5 lecture', 'http://x', 'open',
                      'not_submitted', '2026-12-09T00:00:00+00:00', '2026-12-09T00:00:00+00:00', '{}')"""
        )
    result = service.submit(_session(), confirm=True)
    assert result.ok is False
    assert "rejected" in result.message.lower()
    with db.session(db_path) as conn:
        row = conn.execute("SELECT * FROM attendance_sessions WHERE uid='att-1'").fetchone()
    assert row["submission_status"] == "failed"


def test_no_self_record_form_is_reported_honestly(db_path):
    client = SpectrumClient(base_url="https://spectrum.um.edu.my", cookie="MoodleSession=x")
    client.request = lambda *args, **kwargs: FakeResponse("<html><body>No attendance form</body></html>")
    service = AttendanceService(client, db_path)
    with db.session(db_path) as conn:
        conn.execute(
            """INSERT INTO attendance_sessions(uid, course_id, course_name, name, url, status,
                   submission_status, first_seen_at, last_seen_at, raw)
               VALUES('att-1', 'c1', 'Data Structures', 'Week 5 lecture', 'http://x', 'open',
                      'not_submitted', '2026-12-09T00:00:00+00:00', '2026-12-09T00:00:00+00:00', '{}')"""
        )
    result = service.submit(_session(), confirm=True)
    assert result.ok is False
    assert result.status == "unavailable"
