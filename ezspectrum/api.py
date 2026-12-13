"""HTTP API + dashboard host.

Local-first by design: the server binds to 127.0.0.1, credentials never leave the
machine, and every write path validates its input.  Anything that talks to
Spectrum degrades to an explicit "not connected" response instead of pretending
to have data.
"""

from __future__ import annotations

import logging
import hmac
import secrets as pysecrets
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, request, send_file, send_from_directory

from . import APP_NAME, __version__, db, events as event_store, ics, notifications as notification_engine, services
from . import settings as settings_store
from .config import Config
from .gcal import GoogleCalendar, GoogleError
from .scheduler import Scheduler
from .secrets import has_secret, load_secret, protection_level, store_secret
from .spectrum.attendance import AttendanceService
from .spectrum.client import AuthState, NotConfigured, SpectrumClient, SpectrumError
from .spectrum.scraper import latest_run
from .telegram_bot import (
    BotRouter,
    TelegramClient,
    TelegramError,
    TelegramPoller,
    consume_link_code,
    create_link_code,
    linked_chats,
    register_chat,
)
from .timeutil import now_iso, parse_iso, to_iso, utcnow

logger = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent / "web"


def _bool_arg(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.lower() in {"1", "true", "yes", "on"}


def _json_body() -> dict[str, Any]:
    payload = request.get_json(silent=True)
    return payload if isinstance(payload, dict) else {}


def create_app(
    config: Config | None = None,
    *,
    start_background: bool = True,
    scheduler: Scheduler | None = None,
) -> Flask:
    cfg = config or Config()
    cfg.ensure_dirs()
    db.init_db(cfg.db_path)

    app = Flask(__name__, static_folder=str(WEB_DIR), static_url_path="/static")
    app.config["EZ_CFG"] = cfg
    app.json.sort_keys = False

    # ---------------------------------------------------------- components
    client = SpectrumClient(
        base_url=cfg.spectrum_base_url,
        token=cfg.spectrum_token,
        cookie=cfg.spectrum_cookie,
        request_interval=cfg.spectrum_request_interval,
        timeout=cfg.spectrum_timeout,
    )
    with db.session(cfg.db_path) as conn:
        stored_token = load_secret(conn, "spectrum.token")
        stored_cookie = load_secret(conn, "spectrum.cookie")
    if stored_token or stored_cookie:
        client.configure(
            token=stored_token or None,
            cookie=stored_cookie or None,
        )

    telegram = TelegramClient(cfg.telegram_token)
    attendance = AttendanceService(client, cfg.db_path)
    router = BotRouter(
        telegram,
        db_path=cfg.db_path,
        attendance=attendance,
        allowed_chat_ids=cfg.telegram_allowed_chat_ids,
    )
    sched = scheduler or Scheduler(client, telegram, db_path=cfg.db_path, attendance=attendance)
    gcal = GoogleCalendar(cfg, cfg.db_path)

    app.extensions["ez"] = {
        "config": cfg,
        "client": client,
        "telegram": telegram,
        "router": router,
        "scheduler": sched,
        "attendance": attendance,
        "gcal": gcal,
        "poller": None,
    }

    if start_background and not app.testing:
        sched.start()
        if client.mode != "none":
            # One cheap verification at boot so the sidebar can say "connected"
            # rather than "configured, not verified".
            threading.Thread(target=client.check, name="spectrum-probe", daemon=True).start()
        if cfg.scheduler_enabled and telegram.configured and not cfg.telegram_send_only:
            poller = TelegramPoller(router, telegram, db_path=cfg.db_path)
            poller.start()
            app.extensions["ez"]["poller"] = poller

    # ------------------------------------------------------------- plumbing
    @app.before_request
    def _guard():
        if cfg.access_password and request.path != "/healthz" and not request.path.startswith("/static/"):
            from flask import Response

            auth = request.authorization
            ok = bool(
                auth
                and auth.type == "basic"
                and auth.username
                and hmac.compare_digest(auth.password or "", cfg.access_password)
            )
            if not ok:
                return Response(
                    "EzSpectrumEz: authentication required",
                    401,
                    {"WWW-Authenticate": 'Basic realm="EzSpectrumEz", charset="UTF-8"'},
                )
        if cfg.secret_key and request.path.startswith("/api/"):
            token = request.headers.get("X-API-Token") or request.args.get("token")
            if token != cfg.secret_key:
                return jsonify({"ok": False, "error": "invalid API token"}), 401
        return None

    @app.get("/healthz")
    def healthz():
        return "ok", 200

    @app.after_request
    def _headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        if request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.errorhandler(SpectrumError)
    def _spectrum_error(exc: SpectrumError):
        status = 401 if exc.__class__.__name__ == "AuthExpired" else 502
        return jsonify({"ok": False, "error": str(exc)}), status

    @app.errorhandler(NotConfigured)
    def _not_configured(exc: NotConfigured):
        return jsonify({"ok": False, "error": str(exc), "needs": "spectrum_credentials"}), 400

    @app.errorhandler(ValueError)
    def _bad_request(exc: ValueError):
        return jsonify({"ok": False, "error": str(exc)}), 400

    @app.errorhandler(PermissionError)
    def _forbidden(exc: PermissionError):
        return jsonify({"ok": False, "error": str(exc)}), 403

    @app.errorhandler(404)
    def _not_found(_exc):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "endpoint not found"}), 404
        return send_from_directory(WEB_DIR, "index.html")

    @app.errorhandler(500)
    def _server_error(exc):  # pragma: no cover - safety net
        logger.exception("Unhandled error")
        return jsonify({"ok": False, "error": "internal error"}), 500

    # ---------------------------------------------------------------- health
    @app.get("/api/health")
    def health():
        with db.session(cfg.db_path) as conn:
            counts = services.stats(conn)
            chats = linked_chats(conn)
            last = latest_run(conn)
        poller = app.extensions["ez"].get("poller")
        return jsonify(
            {
                "ok": True,
                "app": APP_NAME,
                "version": __version__,
                "time_utc": now_iso(),
                "protection": protection_level(),
                "counts": counts,
                "scheduler": sched.status.as_dict(),
                "spectrum": client.state.as_dict(),
                "telegram": {
                    "configured": telegram.configured,
                    "polling": bool(poller and poller.is_alive()),
                    "send_only": cfg.telegram_send_only,
                    "chats": len(chats),
                },
                "last_scrape": last,
            }
        )

    @app.get("/api/overview")
    def overview():
        with db.session(cfg.db_path) as conn:
            payload = services.overview(conn)
            payload["changes"] = services.changes(conn, limit=6)
        payload["connection"] = {
            "spectrum": client.state.as_dict(),
            "telegram": {"configured": telegram.configured, "chats": len(cfg.telegram_allowed_chat_ids) or None},
            "sync": sched.status.as_dict(),
        }
        return jsonify(payload)

    # ---------------------------------------------------------------- events
    @app.get("/api/events")
    def list_events():
        types = request.args.get("types")
        type_list = [t.strip() for t in types.split(",") if t.strip()] if types else None
        start = parse_iso(request.args.get("from"))
        end = parse_iso(request.args.get("to"))
        with db.session(cfg.db_path) as conn:
            rows = services.list_events(
                conn,
                start=start,
                end=end,
                types=type_list,
                course_id=request.args.get("course_id") or None,
                include_completed=_bool_arg(request.args.get("completed"), True),
                limit=min(int(request.args.get("limit", 500)), 2000),
            )
        return jsonify({"events": rows, "count": len(rows)})

    @app.post("/api/events")
    def create_event():
        body = _json_body()
        title = (body.get("title") or "").strip()
        if not title:
            raise ValueError("title is required")
        due = body.get("due_at") or body.get("due")
        if due and parse_iso(due) is None:
            raise ValueError("due_at must be an ISO date/time")
        with db.session(cfg.db_path) as conn:
            event = event_store.add_personal_task(
                conn,
                title=title,
                due_at=to_iso(parse_iso(due)) if due else None,
                notes=body.get("notes") or "",
                course_id=body.get("course_id") or None,
                course_name=body.get("course_name") or "Personal",
            )
        return jsonify({"ok": True, "event": event}), 201

    @app.patch("/api/events/<uid>")
    def update_event(uid: str):
        body = _json_body()
        with db.session(cfg.db_path) as conn:
            event = event_store.get(conn, uid)
            if not event:
                return jsonify({"ok": False, "error": "event not found"}), 404
            if "completed" in body:
                event = event_store.set_completed(conn, uid, bool(body["completed"]))
                if body["completed"]:
                    notification_engine.cancel_for_event(conn, uid)
            if any(key in body for key in ("title", "due_at", "description", "notes")):
                if event["source"] not in {"manual", "personal"}:
                    raise PermissionError("Spectrum events are refreshed automatically; only personal tasks are editable")
                updated = {
                    "uid": uid,
                    "source": event["source"],
                    "type": event["type"],
                    "title": (body.get("title") or event["title"]).strip(),
                    "description": body.get("description", event["description"]),
                    "due_at": body.get("due_at", event["due_at"]),
                    "starts_at": event["starts_at"],
                    "ends_at": event["ends_at"],
                    "course_id": event["course_id"],
                    "course_name": event["course_name"],
                    "url": event["url"],
                    "all_day": event["all_day"],
                }
                event_store.upsert_event(conn, updated)
                event = event_store.get(conn, uid)
        return jsonify({"ok": True, "event": event_store.decorate(event) if event else None})

    @app.delete("/api/events/<uid>")
    def delete_event(uid: str):
        with db.session(cfg.db_path) as conn:
            removed = event_store.delete(conn, uid)
        if not removed:
            return jsonify({"ok": False, "error": "event not found"}), 404
        return jsonify({"ok": True})

    @app.get("/api/changes")
    def changes():
        with db.session(cfg.db_path) as conn:
            return jsonify({"changes": services.changes(conn, limit=int(request.args.get("limit", 30)))})

    # --------------------------------------------------------------- courses
    @app.get("/api/courses")
    def list_courses():
        with db.session(cfg.db_path) as conn:
            return jsonify({"courses": services.courses(conn)})

    @app.get("/api/courses/<course_id>")
    def course_detail(course_id: str):
        with db.session(cfg.db_path) as conn:
            detail = services.course_detail(conn, course_id)
        if not detail:
            return jsonify({"ok": False, "error": "course not found"}), 404
        return jsonify(detail)

    @app.put("/api/courses/<course_id>/settings")
    def course_settings(course_id: str):
        body = _json_body()
        with db.session(cfg.db_path) as conn:
            for key, value in body.items():
                if not key.startswith("notify."):
                    continue
                settings_store.set_course_override(conn, course_id, key, None if value is None else bool(value))
            return jsonify({"ok": True, "overrides": settings_store.course_overrides(conn, course_id)})

    # ------------------------------------------------------------- attendance
    @app.get("/api/attendance")
    def attendance_list():
        with db.session(cfg.db_path) as conn:
            rows = services.attendance_sessions(
                conn, include_closed=_bool_arg(request.args.get("include_closed"), True)
            )
        return jsonify({"sessions": rows})

    @app.get("/api/attendance/<int:session_id>")
    def attendance_detail(session_id: int):
        from .spectrum.attendance import get_session

        with db.session(cfg.db_path) as conn:
            session = get_session(conn, session_id)
        if not session:
            return jsonify({"ok": False, "error": "session not found"}), 404
        detail: dict[str, Any] = {"session": session, "inspection": None, "error": None}
        try:
            detail["inspection"] = attendance.inspect(session)
        except (NotConfigured, SpectrumError) as exc:
            detail["error"] = str(exc)
        return jsonify(detail)

    @app.post("/api/attendance/<int:session_id>/submit")
    def attendance_submit(session_id: int):
        from .spectrum.attendance import get_session

        body = _json_body()
        if body.get("confirm") is not True:
            raise PermissionError("explicit confirmation is required before submitting attendance")
        with db.session(cfg.db_path) as conn:
            session = get_session(conn, session_id)
        if not session:
            return jsonify({"ok": False, "error": "session not found"}), 404
        result = attendance.submit(
            session,
            confirm=True,
            password=body.get("password") or None,
            qr=body.get("qr") or None,
        )
        return jsonify(result.as_dict()), (200 if result.ok else 409)

    @app.post("/api/attendance/<int:session_id>/ignore")
    def attendance_ignore(session_id: int):
        with db.session(cfg.db_path) as conn:
            conn.execute(
                "UPDATE attendance_sessions SET submission_status='ignored' WHERE id=?", (session_id,)
            )
        return jsonify({"ok": True})

    # ------------------------------------------------------------ misc feeds
    @app.get("/api/announcements")
    def announcements():
        with db.session(cfg.db_path) as conn:
            return jsonify({"announcements": services.announcements(conn, int(request.args.get("limit", 30)))})

    @app.get("/api/materials")
    def materials():
        with db.session(cfg.db_path) as conn:
            return jsonify(
                {
                    "materials": services.materials(
                        conn, request.args.get("course_id") or None, int(request.args.get("limit", 100))
                    )
                }
            )

    # -------------------------------------------------------------- settings
    @app.get("/api/settings")
    def get_settings():
        with db.session(cfg.db_path) as conn:
            prefs = settings_store.get_all(conn)
            overrides = {
                row["course_id"]: settings_store.course_overrides(conn, row["course_id"])
                for row in conn.execute("SELECT DISTINCT course_id FROM course_settings").fetchall()
            }
        return jsonify(
            {
                "settings": prefs,
                "defaults": settings_store.DEFAULTS,
                "course_overrides": overrides,
                "protection": protection_level(),
            }
        )

    @app.patch("/api/settings")
    @app.put("/api/settings")
    def update_settings():
        body = _json_body()
        with db.session(cfg.db_path) as conn:
            prefs = settings_store.update(conn, body)
        return jsonify({"ok": True, "settings": prefs})

    # --------------------------------------------------------- notifications
    @app.get("/api/notifications")
    def notification_history():
        with db.session(cfg.db_path) as conn:
            history = notification_engine.history(conn, int(request.args.get("limit", 50)))
            pending = conn.execute(
                "SELECT * FROM notifications WHERE status='pending' ORDER BY scheduled_for LIMIT 50"
            ).fetchall()
        return jsonify({"history": history, "pending": [dict(r) for r in pending]})

    @app.post("/api/notifications/test")
    def notification_test():
        with db.session(cfg.db_path) as conn:
            chats = linked_chats(conn)
        if not telegram.configured:
            return jsonify({"ok": False, "error": "TELEGRAM_BOT_TOKEN is not set on the server"}), 400
        if not chats:
            return jsonify({"ok": False, "error": "no Telegram chat is linked yet"}), 400
        sent, errors = 0, []
        for chat in chats:
            try:
                telegram.send(
                    chat,
                    f"✅ <b>{APP_NAME}</b> test message\nNotifications are wired to this chat.\n"
                    f"Sent {datetime.now().strftime('%d %b %Y %H:%M')}.",
                )
                sent += 1
            except TelegramError as exc:
                errors.append(str(exc))
        with db.session(cfg.db_path) as conn:
            conn.execute(
                "INSERT INTO notification_log(category, chat_id, ok, error, preview, created_at) "
                "VALUES('test', ?, ?, ?, 'test message', ?)",
                (",".join(chats), 1 if sent else 0, "; ".join(errors) or None, now_iso()),
            )
        return jsonify({"ok": sent > 0, "sent": sent, "errors": errors}), (200 if sent else 502)

    # -------------------------------------------------------------- telegram
    @app.get("/api/telegram/status")
    def telegram_status():
        poller = app.extensions["ez"].get("poller")
        with db.session(cfg.db_path) as conn:
            chats = [dict(r) for r in conn.execute("SELECT * FROM telegram_chats ORDER BY linked_at").fetchall()]
        return jsonify(
            {
                "configured": telegram.configured,
                "send_only": cfg.telegram_send_only,
                "polling": bool(poller and poller.is_alive()),
                "allowed_chat_ids": list(cfg.telegram_allowed_chat_ids),
                "chats": chats,
            }
        )

    @app.post("/api/telegram/link-code")
    def telegram_link_code():
        code = create_link_code(cfg.db_path)
        return jsonify({"code": code, "expires_in_minutes": 15})

    @app.post("/api/telegram/chats/<chat_id>")
    def telegram_link_explicit(chat_id: str):
        body = _json_body()
        with db.session(cfg.db_path) as conn:
            register_chat(
                conn,
                {
                    "id": chat_id,
                    "username": body.get("username", ""),
                    "first_name": body.get("name", ""),
                },
            )
        return jsonify({"ok": True})

    @app.delete("/api/telegram/chats/<chat_id>")
    def telegram_unlink(chat_id: str):
        with db.session(cfg.db_path) as conn:
            conn.execute("UPDATE telegram_chats SET active=0 WHERE chat_id=?", (chat_id,))
        return jsonify({"ok": True})

    # --------------------------------------------------------------- spectra
    @app.get("/api/spectrum/status")
    def spectrum_status():
        with db.session(cfg.db_path) as conn:
            last = latest_run(conn)
            has_token = has_secret(conn, "spectrum.token") or bool(cfg.spectrum_token)
            has_cookie = has_secret(conn, "spectrum.cookie") or bool(cfg.spectrum_cookie)
        return jsonify(
            {
                "base_url": cfg.spectrum_base_url,
                "state": client.state.as_dict(),
                "mode": client.mode,
                "has_token": has_token,
                "has_cookie": has_cookie,
                "last_run": last,
                "request_interval": cfg.spectrum_request_interval,
            }
        )

    @app.post("/api/spectrum/credentials")
    def spectrum_credentials():
        body = _json_body()
        token = (body.get("token") or "").strip()
        cookie = (body.get("cookie") or "").strip()
        if not token and not cookie:
            raise ValueError("provide either a web-service token or a session cookie")
        with db.session(cfg.db_path) as conn:
            if token:
                store_secret(conn, "spectrum.token", token, now_iso())
            if cookie:
                store_secret(conn, "spectrum.cookie", cookie, now_iso())
        client.configure(token=token or None, cookie=cookie or None)
        state = client.check()
        return jsonify({"ok": state.ok, "state": state.as_dict()}), (200 if state.ok else 400)

    @app.post("/api/spectrum/test")
    def spectrum_test():
        state = client.check()
        return jsonify({"ok": state.ok, "state": state.as_dict()}), (200 if state.ok else 400)

    @app.delete("/api/spectrum/credentials")
    def spectrum_disconnect():
        with db.session(cfg.db_path) as conn:
            store_secret(conn, "spectrum.token", "", now_iso())
            store_secret(conn, "spectrum.cookie", "", now_iso())
        client.configure(token="", cookie="")
        return jsonify({"ok": True})

    # ------------------------------------------------------------------ sync
    @app.post("/api/sync")
    def sync_now():
        return jsonify(sched.sync_now(blocking=_bool_arg(request.args.get("wait")))), 202

    @app.get("/api/sync/status")
    def sync_status():
        with db.session(cfg.db_path) as conn:
            last = latest_run(conn)
        return jsonify({"scheduler": sched.status.as_dict(), "last_run": last})

    # ------------------------------------------------------------- ics import
    @app.post("/api/import/ics")
    def import_ics():
        text = ""
        filename = "imported.ics"
        if "file" in request.files:
            upload = request.files["file"]
            filename = upload.filename or filename
            text = upload.read().decode("utf-8", errors="replace")
        elif request.is_json:
            body = _json_body()
            text = body.get("ics") or ""
            filename = body.get("filename") or filename
        else:
            text = request.get_data(as_text=True)
        if not text.strip():
            raise ValueError("no calendar content supplied")
        with db.session(cfg.db_path) as conn:
            result = ics.ingest(conn, text, filename)
        return jsonify({"ok": True, **result})

    @app.get("/api/export.ics")
    def export_ics():
        with db.session(cfg.db_path) as conn:
            content = ics.export(conn, include_completed=_bool_arg(request.args.get("completed"), True))
        from io import BytesIO

        return send_file(
            BytesIO(content.encode("utf-8")),
            mimetype="text/calendar",
            as_attachment=True,
            download_name="ezspectrumez.ics",
        )

    # --------------------------------------------------------------- google
    @app.get("/api/google/status")
    def google_status():
        with db.session(cfg.db_path) as conn:
            return jsonify(gcal.status(conn))

    @app.get("/api/google/auth-url")
    def google_auth_url():
        state = pysecrets.token_urlsafe(16)
        with db.session(cfg.db_path) as conn:
            settings_store.update(conn, {})
            conn.execute(
                "INSERT INTO telegram_state(key, value) VALUES('google_state', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (state,),
            )
        return jsonify({"url": gcal.auth_url(state), "state": state})

    @app.get("/api/google/callback")
    def google_callback():
        code = request.args.get("code") or ""
        state = request.args.get("state") or ""
        if not code:
            return jsonify({"ok": False, "error": "missing authorisation code"}), 400
        with db.session(cfg.db_path) as conn:
            row = conn.execute("SELECT value FROM telegram_state WHERE key='google_state'").fetchone()
            if not row or row["value"] != state:
                return jsonify({"ok": False, "error": "state mismatch — restart the connection"}), 400
        try:
            gcal.exchange_code(code)
        except GoogleError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        from flask import redirect

        return redirect("/#/settings?google=connected")

    @app.post("/api/google/sync")
    def google_sync():
        if not gcal.configured:
            return jsonify({"ok": False, "error": "Google Calendar is not configured on this server"}), 400
        with db.session(cfg.db_path) as conn:
            try:
                result = gcal.sync(conn)
            except GoogleError as exc:
                return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, **result})

    @app.post("/api/google/disconnect")
    def google_disconnect():
        with db.session(cfg.db_path) as conn:
            gcal.disconnect(conn)
        return jsonify({"ok": True})

    # ------------------------------------------------------- legacy contract
    @app.post("/events")
    @app.post("/api/compat/events")
    def legacy_events():
        """Accept the payload shape the original prototype's 'Export for bot' sent."""
        payload = request.get_json(silent=True)
        if not isinstance(payload, list):
            return jsonify({"ok": False, "error": "expected a JSON array"}), 400
        saved = 0
        with db.session(cfg.db_path) as conn:
            for item in payload:
                if not isinstance(item, dict):
                    continue
                title = item.get("title") or "Untitled"
                start = item.get("start_iso") or item.get("due_at")
                due = item.get("end_iso") or item.get("due_at") or start
                event_store.upsert_event(
                    conn,
                    {
                        "source": "legacy",
                        "type": event_store.normalise_type(item.get("type"), title),
                        "ext_id": item.get("uid") or None,
                        "title": title,
                        "description": item.get("description") or "",
                        "url": item.get("attendance_url") or item.get("url") or "",
                        "course_name": item.get("location") or item.get("course") or "",
                        "starts_at": start,
                        "due_at": due,
                        "raw": item,
                    },
                )
                saved += 1
        return jsonify({"ok": True, "saved": saved})

    # -------------------------------------------------------------- frontend
    @app.get("/")
    def index():
        return send_from_directory(WEB_DIR, "index.html")

    @app.get("/<path:asset>")
    def static_asset(asset: str):
        target = WEB_DIR / asset
        if target.is_file():
            return send_from_directory(WEB_DIR, asset)
        return send_from_directory(WEB_DIR, "index.html")

    return app
