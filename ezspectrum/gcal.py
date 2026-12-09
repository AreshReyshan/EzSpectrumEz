"""Optional Google Calendar synchronisation.

The integration is deliberately optional and self-contained:

* OAuth 2.0 authorisation-code flow (desktop/loopback redirect);
* every synced event is mapped to its Google event id in ``google_sync`` so a
  re-sync patches instead of duplicating;
* changed deadlines are patched, removed/cancelled events are deleted;
* the refresh token is encrypted in the local database, never logged.

If ``GOOGLE_CLIENT_ID``/``GOOGLE_CLIENT_SECRET`` are absent the feature simply
reports "not configured" and the rest of the application is unaffected.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import urllib.parse
from datetime import datetime, timezone
from typing import Any

import requests

from . import db
from .config import Config
from .secrets import load_secret, store_secret
from .timeutil import DEFAULT_TZ, now_iso, parse_iso

logger = logging.getLogger(__name__)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API_BASE = "https://www.googleapis.com/calendar/v3"
SCOPE = "https://www.googleapis.com/auth/calendar.events"
CALENDAR_NAME = "EzSpectrumEz"


class GoogleError(Exception):
    pass


class GoogleCalendar:
    def __init__(self, config: Config, db_path=None, transport=requests):
        self.config = config
        self.db_path = db_path
        self.transport = transport

    # ------------------------------------------------------------- helpers
    @property
    def configured(self) -> bool:
        return bool(self.config.google_client_id and self.config.google_client_secret)

    def auth_url(self, state: str) -> str:
        if not self.configured:
            raise GoogleError("Google Calendar is not configured (set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)")
        params = {
            "client_id": self.config.google_client_id,
            "redirect_uri": self.config.google_redirect_uri,
            "response_type": "code",
            "scope": SCOPE,
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
        }
        return f"{AUTH_URL}?{urllib.parse.urlencode(params)}"

    def status(self, conn: sqlite3.Connection) -> dict[str, Any]:
        token = load_secret(conn, "google.refresh_token")
        row = conn.execute("SELECT COUNT(*) AS n FROM google_sync").fetchone()
        calendar_id = conn.execute(
            "SELECT value FROM settings WHERE key='google.calendar_id'"
        ).fetchone()
        return {
            "configured": self.configured,
            "connected": bool(token),
            "synced_events": int(row["n"] or 0),
            "calendar_id": db.json_loads(calendar_id["value"], None) if calendar_id else None,
        }

    def _token(self, conn: sqlite3.Connection) -> str:
        refresh = load_secret(conn, "google.refresh_token")
        if not refresh:
            raise GoogleError("Google Calendar is not connected")
        response = self.transport.post(
            TOKEN_URL,
            data={
                "client_id": self.config.google_client_id,
                "client_secret": self.config.google_client_secret,
                "refresh_token": refresh,
                "grant_type": "refresh_token",
            },
            timeout=30,
        )
        payload = response.json() if response.content else {}
        if response.status_code >= 400 or "access_token" not in payload:
            raise GoogleError(f"token refresh failed: {payload.get('error_description') or payload.get('error')}")
        return payload["access_token"]

    def _headers(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    def exchange_code(self, code: str) -> dict[str, Any]:
        if not self.configured:
            raise GoogleError("Google Calendar is not configured")
        response = self.transport.post(
            TOKEN_URL,
            data={
                "code": code,
                "client_id": self.config.google_client_id,
                "client_secret": self.config.google_client_secret,
                "redirect_uri": self.config.google_redirect_uri,
                "grant_type": "authorization_code",
            },
            timeout=30,
        )
        payload = response.json() if response.content else {}
        if response.status_code >= 400 or "refresh_token" not in payload:
            raise GoogleError(f"authorisation failed: {payload.get('error_description') or payload.get('error')}")
        with db.session(self.db_path) as conn:
            store_secret(conn, "google.refresh_token", payload["refresh_token"], now_iso())
        return {"connected": True}

    def disconnect(self, conn: sqlite3.Connection) -> None:
        store_secret(conn, "google.refresh_token", "", now_iso())
        conn.execute("DELETE FROM google_sync")

    # ---------------------------------------------------------------- sync
    def sync(self, conn: sqlite3.Connection, *, calendar_id: str | None = None) -> dict[str, Any]:
        if not self.configured:
            raise GoogleError("Google Calendar is not configured")
        token = self._token(conn)
        headers = self._headers(token)
        calendar_id = calendar_id or self._ensure_calendar(conn, headers)
        settings_tz = conn.execute(
            "SELECT value FROM settings WHERE key='timezone'"
        ).fetchone()
        tz_name = db.json_loads(settings_tz["value"], DEFAULT_TZ) if settings_tz else DEFAULT_TZ

        created = updated = deleted = skipped = 0
        mapped = {row["event_uid"]: dict(row) for row in conn.execute("SELECT * FROM google_sync").fetchall()}
        events = conn.execute(
            "SELECT * FROM events WHERE status != 'cancelled' AND (due_at IS NOT NULL OR starts_at IS NOT NULL)"
        ).fetchall()
        live_uids = set()
        for row in events:
            event = dict(row)
            live_uids.add(event["uid"])
            body = self._event_body(event, tz_name)
            digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
            existing = mapped.get(event["uid"])
            if existing is None:
                response = self.transport.post(
                    f"{API_BASE}/calendars/{urllib.parse.quote(calendar_id)}/events",
                    headers=headers,
                    json=body,
                    timeout=30,
                )
                if response.status_code >= 400:
                    logger.warning("Google insert failed (%s): %s", response.status_code, response.text[:200])
                    skipped += 1
                    continue
                payload = response.json()
                conn.execute(
                    "INSERT INTO google_sync(event_uid, gcal_event_id, synced_hash, synced_at) VALUES(?, ?, ?, ?)",
                    (event["uid"], payload["id"], digest, now_iso()),
                )
                created += 1
            elif existing["synced_hash"] != digest:
                response = self.transport.patch(
                    f"{API_BASE}/calendars/{urllib.parse.quote(calendar_id)}/events/{existing['gcal_event_id']}",
                    headers=headers,
                    json=body,
                    timeout=30,
                )
                if response.status_code == 404:
                    conn.execute("DELETE FROM google_sync WHERE event_uid=?", (event["uid"],))
                    skipped += 1
                    continue
                if response.status_code >= 400:
                    skipped += 1
                    continue
                conn.execute(
                    "UPDATE google_sync SET synced_hash=?, synced_at=? WHERE event_uid=?",
                    (digest, now_iso(), event["uid"]),
                )
                updated += 1

        for uid, row in mapped.items():
            if uid in live_uids:
                continue
            response = self.transport.delete(
                f"{API_BASE}/calendars/{urllib.parse.quote(calendar_id)}/events/{row['gcal_event_id']}",
                headers=headers,
                timeout=30,
            )
            if response.status_code in (200, 204, 404, 410):
                conn.execute("DELETE FROM google_sync WHERE event_uid=?", (uid,))
                deleted += 1
        return {"created": created, "updated": updated, "deleted": deleted, "skipped": skipped, "calendar_id": calendar_id}

    def _ensure_calendar(self, conn: sqlite3.Connection, headers: dict[str, str]) -> str:
        row = conn.execute("SELECT value FROM settings WHERE key='google.calendar_id'").fetchone()
        if row:
            existing = db.json_loads(row["value"], None)
            if existing:
                return existing
        response = self.transport.post(
            f"{API_BASE}/calendars",
            headers=headers,
            json={"summary": CALENDAR_NAME, "timeZone": DEFAULT_TZ},
            timeout=30,
        )
        if response.status_code >= 400:
            # Fall back to the primary calendar when calendar creation is refused.
            return "primary"
        payload = response.json()
        calendar_id = payload.get("id") or "primary"
        conn.execute(
            "INSERT INTO settings(key, value, updated_at) VALUES('google.calendar_id', ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (db.json_dumps(calendar_id), now_iso()),
        )
        return calendar_id

    def _event_body(self, event: dict[str, Any], tz_name: str) -> dict[str, Any]:
        start = event.get("starts_at") or event.get("due_at")
        end = event.get("due_at") or event.get("ends_at") or start
        start_dt = parse_iso(start)
        end_dt = parse_iso(end)
        if end_dt and start_dt and end_dt <= start_dt:
            from datetime import timedelta

            end_dt = start_dt + timedelta(minutes=30)
        body: dict[str, Any] = {
            "summary": event.get("title") or "EzSpectrumEz event",
            "description": (event.get("description") or "")[:4000],
            "extendedProperties": {"private": {"ezspectrum_uid": event["uid"]}},
            "reminders": {"useDefault": False, "overrides": [{"method": "popup", "minutes": 60}]},
        }
        if event.get("all_day"):
            body["start"] = {"date": start_dt.date().isoformat()} if start_dt else None
            body["end"] = {"date": (end_dt.date().isoformat() if end_dt else None)}
        else:
            body["start"] = {"dateTime": start_dt.isoformat(), "timeZone": tz_name} if start_dt else None
            body["end"] = {"dateTime": end_dt.isoformat(), "timeZone": tz_name} if end_dt else None
        if event.get("status") == "completed":
            body["description"] = "[completed] " + body["description"]
        return body
