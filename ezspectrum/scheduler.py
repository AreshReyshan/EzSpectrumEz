"""Background workers.

One thread drives everything, which keeps ordering predictable:

1. every N seconds → if the last Spectrum sync is older than the configured
   interval, run a scrape (courses, events, announcements, materials, and
   attendance when monitoring is on);
2. then plan notifications from whatever is stored;
3. then dispatch anything that is due.

Both notification phases are idempotent, so a crash or restart simply resumes:
pending rows stay in SQLite and are picked up on the next tick.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from . import db, notifications as notification_engine
from . import settings as settings_store
from .spectrum.attendance import AttendanceService
from .spectrum.client import NotConfigured, SpectrumClient, SpectrumError
from .spectrum.scraper import ScrapeResult, SpectrumScraper, latest_run
from .timeutil import now_iso, parse_iso, to_iso, utcnow

logger = logging.getLogger(__name__)

TICK_SECONDS = 10


@dataclass
class SchedulerStatus:
    running: bool = False
    last_sync_at: str | None = None
    next_sync_at: str | None = None
    last_result: dict[str, Any] | None = None
    last_dispatch: dict[str, Any] | None = None
    last_error: str | None = None
    syncing: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "syncing": self.syncing,
            "last_sync_at": self.last_sync_at,
            "next_sync_at": self.next_sync_at,
            "last_result": self.last_result,
            "last_dispatch": self.last_dispatch,
            "last_error": self.last_error,
        }


class Scheduler:
    def __init__(
        self,
        client: SpectrumClient,
        telegram_sender: Any,
        *,
        db_path=None,
        attendance: AttendanceService | None = None,
    ):
        self.client = client
        self.sender = telegram_sender
        self.db_path = db_path
        self.scraper = SpectrumScraper(client, db_path)
        self.attendance = attendance
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._sync_lock = threading.Lock()
        self.status = SchedulerStatus()
        self._next_sync: datetime | None = None

    # ------------------------------------------------------------------ api
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self.status.running = True
        with db.session(self.db_path) as conn:
            resumed = notification_engine.resume(conn)
            if resumed:
                logger.info("Resumed %s in-flight notifications", resumed)
            last = latest_run(conn)
        if last:
            self.status.last_sync_at = last.get("finished_at") or last.get("started_at")
            self.status.last_result = last.get("stats")
        self._thread = threading.Thread(target=self._loop, name="ezspectrum-scheduler", daemon=True)
        self._thread.start()
        logger.info("Scheduler started")

    def stop(self) -> None:
        self._stop.set()
        self.status.running = False
        if self._thread:
            self._thread.join(timeout=5)

    def sync_now(self, *, blocking: bool = False) -> dict[str, Any]:
        """Run a Spectrum sync immediately (used by the dashboard's Sync button)."""
        if blocking:
            return self.run_sync()
        if self.status.syncing:
            return {"ok": False, "skipped": "sync already in progress"}
        threading.Thread(target=self.run_sync, name="ezspectrum-manual-sync", daemon=True).start()
        return {"ok": True, "started": True}

    # --------------------------------------------------------------- internals
    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception:
                logger.exception("Scheduler tick failed")
                self.status.last_error = "tick failed (see logs)"
            self._stop.wait(TICK_SECONDS)

    def _interval_minutes(self) -> int:
        with db.session(self.db_path) as conn:
            return int(settings_store.get(conn, "monitor_interval_minutes") or 10)

    def _tick(self) -> None:
        now = utcnow()
        # Close sessions whose published window has ended, even before a re-scrape.
        with db.session(self.db_path) as conn:
            conn.execute(
                "UPDATE attendance_sessions SET status='closed' WHERE status='open' "
                "AND closes_at IS NOT NULL AND closes_at <= ?",
                (to_iso(now),),
            )
        interval = self._interval_minutes()
        if self._next_sync is None:
            last = parse_iso(self.status.last_sync_at)
            self._next_sync = (last or (now - timedelta(minutes=interval))) + timedelta(minutes=interval)
        self.status.next_sync_at = to_iso(self._next_sync)
        if now >= self._next_sync and not self.status.syncing:
            self.run_sync()
            self._next_sync = utcnow() + timedelta(minutes=self._interval_minutes())
            self.status.next_sync_at = to_iso(self._next_sync)
        self._plan_and_dispatch()

    def run_sync(self) -> dict[str, Any]:
        with self._sync_lock:
            if self.status.syncing:
                return {"ok": False, "skipped": "sync already in progress"}
            self.status.syncing = True
            started = now_iso()
            try:
                with db.session(self.db_path) as conn:
                    prefs = settings_store.get_all(conn)
                if self.client.mode == "none":
                    result = ScrapeResult(skipped="Spectrum is not connected")
                elif not prefs.get("scraper_enabled"):
                    result = ScrapeResult(skipped="Scraping disabled in settings")
                else:
                    result = self.scraper.run(include_attendance=bool(prefs.get("attendance_monitor")))
                self.status.last_sync_at = started
                self.status.last_result = result.as_dict()
                self.status.last_error = "; ".join(result.errors) if result.errors else None
                if result.ok and self.client.mode != "none":
                    self.client.mark_ok("Web-service token accepted")
                with db.session(self.db_path) as conn:
                    notification_engine.plan(conn)
                return result.as_dict()
            except NotConfigured as exc:
                self.status.last_error = str(exc)
                return {"ok": False, "skipped": str(exc)}
            except SpectrumError as exc:
                self.status.last_error = str(exc)
                return {"ok": False, "error": str(exc)}
            finally:
                self.status.syncing = False

    def _plan_and_dispatch(self) -> None:
        try:
            with db.session(self.db_path) as conn:
                created = notification_engine.plan(conn)
                dispatched = notification_engine.dispatch(conn, self.sender)
                if any(created.values()):
                    logger.info("Notification plan: %s", created)
                if dispatched.get("sent") or dispatched.get("failed"):
                    self.status.last_dispatch = {**dispatched, "at": now_iso()}
        except Exception:
            logger.exception("Notification planning/dispatch failed")

    def force_dispatch(self) -> dict[str, Any]:
        with db.session(self.db_path) as conn:
            notification_engine.plan(conn)
            return notification_engine.dispatch(conn, self.sender)
