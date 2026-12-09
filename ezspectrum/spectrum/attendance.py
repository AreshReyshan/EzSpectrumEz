"""Attendance sessions: inspection and student-initiated submission.

Hard rules enforced in code, not just in the UI:

* Nothing is submitted without ``confirm=True`` coming from an explicit student
  action in the dashboard or a Telegram button.
* A session is only submitted while it is open and only for the authenticated
  student's own session — there is no "mark everyone" path and no background
  auto-submit flag anywhere in the settings table.
* If Spectrum's response cannot be read as a success, the result is recorded as
  unconfirmed instead of being reported as submitted.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup

from .. import db
from ..timeutil import now_iso, parse_iso
from .client import AuthExpired, NotConfigured, SpectrumClient, SpectrumError

logger = logging.getLogger(__name__)

SUCCESS_MARKERS = (
    "attendance has been saved",
    "your attendance has been recorded",
    "attendance saved",
    "has been recorded",
    "successfully recorded",
)
ERROR_MARKERS = (
    "incorrect password",
    "wrong password",
    "not currently open",
    "session is closed",
    "you are not enrolled",
    "unable to",
    "no attendance",
    "invalid session",
    "please enter",
)


@dataclass
class SessionForm:
    sesskey: str = ""
    sessid: str = ""
    has_status_field: bool = False
    needs_password: bool = False
    needs_qr: bool = False
    already_submitted: bool = False
    status_text: str = ""
    action: str = ""
    message: str = ""


@dataclass
class SubmitResult:
    ok: bool
    status: str
    message: str
    detail: str = ""
    submitted_at: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "message": self.message,
            "detail": self.detail,
            "submitted_at": self.submitted_at,
        }


def parse_session_form(html: str) -> SessionForm:
    soup = BeautifulSoup(html, "html.parser")
    form = SessionForm()
    text = soup.get_text(" ", strip=True)
    match = re.search(r'"sesskey"\s*:\s*"([^"]+)"', html) or re.search(
        r'name="sesskey"[^>]*value="([^"]+)"', html
    )
    if match:
        form.sesskey = match.group(1)
    sess_match = re.search(r'name="sessid"[^>]*value="(\d+)"', html)
    if sess_match:
        form.sessid = sess_match.group(1)
    for candidate in soup.select('form[action*="attendance.php"]'):
        action = candidate.get("action") or ""
        if action:
            form.action = action
        names = {i.get("name") for i in candidate.find_all(["input", "select", "textarea"])}
        form.has_status_field = "status" in names or bool(candidate.find("select", {"name": "status"}))
        form.needs_password = "studentpassword" in names
        form.needs_qr = "qr" in names or bool(candidate.find("textarea", {"name": "qr"}))
        break
    for word in ("submitted", "present", "absent", "late", "excused"):
        if re.search(rf"\b{word}\b", text, re.I):
            form.status_text = word
            form.already_submitted = word == "submitted"
            break
    for marker in ERROR_MARKERS:
        if marker in text.lower():
            form.message = text[:300]
            break
    return form


class AttendanceService:
    def __init__(self, client: SpectrumClient, db_path=None):
        self.client = client
        self.db_path = db_path

    # ------------------------------------------------------------ inspection
    def inspect(self, session_row: dict[str, Any]) -> dict[str, Any]:
        """Load the session form so the UI can state exactly what is required."""
        if self.client.mode != "cookie":
            raise NotConfigured("Attendance needs a Spectrum session cookie (the plugin has no web service)")
        url = session_row.get("url") or ""
        if not url:
            raise SpectrumError("Session has no URL stored")
        response = self.client.request("GET", url)
        html = response.text
        form = parse_session_form(html)
        closes = None
        text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True)
        close_match = re.search(r"clos(?:es|ing)[^0-9]{0,20}(\d{1,2}[:.]\d{2}\s*(?:[ap]\.?m\.?)?)", text, re.I)
        if close_match:
            from .spectrum.scraper import parse_human_datetime

            closes = parse_human_datetime(close_match.group(1))
        detail = {
            "has_status_field": form.has_status_field,
            "needs_password": form.needs_password,
            "needs_qr": form.needs_qr,
            "already_submitted": form.already_submitted,
            "status_text": form.status_text,
            "sesskey_present": bool(form.sesskey),
            "closes_at": closes,
            "message": form.message,
        }
        if closes:
            with db.session(self.db_path) as conn:
                conn.execute(
                    "UPDATE attendance_sessions SET closes_at=COALESCE(closes_at, ?) WHERE uid=?",
                    (closes, session_row["uid"]),
                )
        return detail

    # ------------------------------------------------------------- submission
    def submit(
        self,
        session_row: dict[str, Any],
        *,
        confirm: bool,
        password: str | None = None,
        qr: str | None = None,
    ) -> SubmitResult:
        if not confirm:
            return SubmitResult(False, "not_submitted", "Submission needs explicit confirmation")
        if session_row.get("status") == "closed":
            return SubmitResult(False, "not_submitted", "This session is closed")
        if self.client.mode != "cookie":
            return SubmitResult(False, "not_submitted", "Attendance requires a Spectrum session cookie")

        url = session_row.get("url") or ""
        try:
            page = self.client.request("GET", url).text
        except (AuthExpired, SpectrumError) as exc:
            return SubmitResult(False, "not_submitted", f"Could not open the attendance form: {exc}")

        form = parse_session_form(page)
        if form.already_submitted:
            self._record(session_row["uid"], "submitted", "Spectrum reports this session as already submitted")
            return SubmitResult(True, "submitted", "Already submitted in Spectrum", submitted_at=now_iso())
        if not form.sesskey or not form.has_status_field:
            message = (
                "Spectrum does not offer a self-record form for this session "
                "(the lecturer may use a QR code, password or manual roll call)"
            )
            self._record(session_row["uid"], "unavailable", message)
            return SubmitResult(False, "unavailable", message)

        sessid = form.sessid or (parse_qs(urlparse(url).query).get("sessid") or [""])[0]
        payload: dict[str, Any] = {
            "sessid": sessid,
            "sesskey": form.sesskey,
            "status": "1",
            "submitbutton": "Save",
        }
        if password:
            payload["studentpassword"] = password
        if qr:
            payload["qr"] = qr

        try:
            response = self.client.request("POST", form.action or url, data=payload, retries=1)
        except (AuthExpired, SpectrumError) as exc:
            self._record(session_row["uid"], "failed", str(exc)[:400])
            return SubmitResult(False, "failed", f"Submission failed: {exc}")

        text = BeautifulSoup(response.text, "html.parser").get_text(" ", strip=True)
        lowered = text.lower()
        if any(marker in lowered for marker in SUCCESS_MARKERS):
            message = "Spectrum confirmed the attendance record"
            self._record(session_row["uid"], "submitted", message)
            return SubmitResult(True, "submitted", message, detail=text[:300], submitted_at=now_iso())
        for marker in ERROR_MARKERS:
            if marker in lowered:
                self._record(session_row["uid"], "failed", f"Spectrum said: {marker}")
                return SubmitResult(False, "failed", f"Spectrum rejected the submission ({marker})", detail=text[:300])
        self._record(session_row["uid"], "unconfirmed", "Response did not clearly confirm success")
        return SubmitResult(
            False,
            "unconfirmed",
            "Spectrum did not confirm success — check the attendance page yourself",
            detail=text[:300],
        )

    def _record(self, uid: str, status: str, message: str) -> None:
        with db.session(self.db_path) as conn:
            conn.execute(
                "UPDATE attendance_sessions SET submission_status=?, submission_message=?, submitted_at=? "
                "WHERE uid=?",
                (status, message[:500], now_iso() if status == "submitted" else None, uid),
            )


def list_sessions(conn: sqlite3.Connection, *, include_closed: bool = True) -> list[dict[str, Any]]:
    sql = "SELECT * FROM attendance_sessions"
    if not include_closed:
        sql += " WHERE status='open'"
    sql += " ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END, COALESCE(closes_at, opens_at, first_seen_at) ASC"
    rows = conn.execute(sql).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["closes_in_minutes"] = None
        closes = parse_iso(item.get("closes_at"))
        if closes:
            from .timeutil import utcnow

            item["closes_in_minutes"] = int((closes - utcnow()).total_seconds() // 60)
        out.append(item)
    return out


def get_session(conn: sqlite3.Connection, session_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM attendance_sessions WHERE id=?", (session_id,)).fetchone()
    return dict(row) if row else None
