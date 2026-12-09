"""Command line entry point.

    python run.py serve            # dashboard + API + background workers
    python run.py sync             # one Spectrum sync, then exit
    python run.py init-db          # create the SQLite schema
    python run.py link-code        # print a Telegram link code
    python run.py status           # what is connected and how much is stored
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import APP_NAME, __version__, db, notifications as notification_engine, services
from .config import REPO_ROOT, Config
from .secrets import load_secret, protection_level
from .spectrum.client import NotConfigured, SpectrumClient, SpectrumError
from .spectrum.scraper import SpectrumScraper
from .telegram_bot import TelegramClient, create_link_code, linked_chats
from .timeutil import now_iso


def load_env(path: Path | None = None) -> None:
    """Tiny .env loader — no dependency, never overwrites real environment vars."""
    env_path = path or (REPO_ROOT / ".env")
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _client(cfg: Config) -> SpectrumClient:
    client = SpectrumClient(
        base_url=cfg.spectrum_base_url,
        token=cfg.spectrum_token,
        cookie=cfg.spectrum_cookie,
        request_interval=cfg.spectrum_request_interval,
        timeout=cfg.spectrum_timeout,
    )
    with db.session(cfg.db_path) as conn:
        token = load_secret(conn, "spectrum.token")
        cookie = load_secret(conn, "spectrum.cookie")
    if token or cookie:
        client.configure(token=token or None, cookie=cookie or None)
    return client


def cmd_serve(args: argparse.Namespace) -> int:
    from .api import create_app

    cfg = Config(host=args.host or Config().host, port=args.port or Config().port)
    app = create_app(cfg, start_background=not args.no_scheduler)
    print(f"{APP_NAME} {__version__} → http://{cfg.host}:{cfg.port}")
    print(f"database: {cfg.db_path}")
    print(f"secrets: {protection_level()}")
    app.run(host=cfg.host, port=cfg.port, debug=args.debug, use_reloader=False, threaded=True)
    return 0


def cmd_init_db(args: argparse.Namespace) -> int:
    cfg = Config()
    path = db.init_db(cfg.db_path)
    print(f"initialised {path}")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    cfg = Config()
    db.init_db(cfg.db_path)
    client = _client(cfg)
    if client.mode == "none":
        print("Spectrum is not connected. Add a token or cookie in the dashboard (Settings), then retry.", file=sys.stderr)
        return 2
    result = SpectrumScraper(client, cfg.db_path).run(include_attendance=args.attendance)
    with db.session(cfg.db_path) as conn:
        planned = notification_engine.plan(conn)
    print(json.dumps({"result": result.as_dict(), "planned": planned}, indent=2, default=str))
    return 0 if result.ok else 1


def cmd_link_code(args: argparse.Namespace) -> int:
    cfg = Config()
    db.init_db(cfg.db_path)
    code = create_link_code(cfg.db_path)
    print(f"Send this to your bot within 15 minutes:\n\n    /start {code}\n")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    cfg = Config()
    db.init_db(cfg.db_path)
    client = _client(cfg)
    state = client.check() if client.mode != "none" and args.check else client.state
    with db.session(cfg.db_path) as conn:
        stats = services.stats(conn)
        chats = linked_chats(conn)
    payload = {
        "app": APP_NAME,
        "version": __version__,
        "time_utc": now_iso(),
        "database": str(cfg.db_path),
        "secrets": protection_level(),
        "spectrum": state.as_dict(),
        "telegram": {"configured": bool(cfg.telegram_token), "chats": len(chats)},
        "stored": stats,
    }
    print(json.dumps(payload, indent=2, default=str))
    return 0


def cmd_notify_test(args: argparse.Namespace) -> int:
    cfg = Config()
    db.init_db(cfg.db_path)
    if not cfg.telegram_token:
        print("TELEGRAM_BOT_TOKEN is not set", file=sys.stderr)
        return 2
    client = TelegramClient(cfg.telegram_token)
    with db.session(cfg.db_path) as conn:
        chats = linked_chats(conn)
    if not chats:
        print("No Telegram chat linked. Run `python run.py link-code` and send it to the bot.", file=sys.stderr)
        return 2
    for chat in chats:
        client.send(chat, f"✅ <b>{APP_NAME}</b> test notification — delivery works.")
    print(f"sent to {len(chats)} chat(s)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ezspectrumez", description=f"{APP_NAME} — academic assistant for UM students")
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {__version__}")
    sub = parser.add_subparsers(dest="command")

    serve = sub.add_parser("serve", help="run the dashboard and background workers")
    serve.add_argument("--host", default=None)
    serve.add_argument("--port", type=int, default=None)
    serve.add_argument("--no-scheduler", action="store_true", help="do not start background monitoring")
    serve.add_argument("--debug", action="store_true")
    serve.set_defaults(func=cmd_serve)

    init_db = sub.add_parser("init-db", help="create the SQLite database")
    init_db.set_defaults(func=cmd_init_db)

    sync = sub.add_parser("sync", help="run one Spectrum sync and exit")
    sync.add_argument("--attendance", action="store_true", help="also read attendance sessions (needs a cookie)")
    sync.set_defaults(func=cmd_sync)

    link = sub.add_parser("link-code", help="create a Telegram link code")
    link.set_defaults(func=cmd_link_code)

    status = sub.add_parser("status", help="show connection and storage status")
    status.add_argument("--check", action="store_true", help="verify the Spectrum credential over the network")
    status.set_defaults(func=cmd_status)

    notify = sub.add_parser("notify-test", help="send a test Telegram message")
    notify.set_defaults(func=cmd_notify_test)
    return parser


def main(argv: list[str] | None = None) -> int:
    load_env()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    try:
        return int(args.func(args) or 0)
    except (SpectrumError, NotConfigured) as exc:
        print(f"Spectrum error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
