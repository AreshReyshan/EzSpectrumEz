"""Runtime configuration, read from the environment only.

Secrets (Spectrum token/cookie, Telegram token, Google client secret) are never
written to the database and never logged.  Anything the student enters in the
dashboard is stored encrypted at rest (see :mod:`ezspectrum.secrets`).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from . import APP_NAME

REPO_ROOT = Path(__file__).resolve().parent.parent


def load_env(path: Path | None = None) -> None:
    """Load ``.env`` into ``os.environ`` without overriding real environment vars.

    Runs when this module is imported so every entry point — ``run.py serve``,
    ``wsgi:app`` under waitress/gunicorn, the CLI — sees the same configuration.
    In containers the platform supplies the variables and there is no ``.env``.
    """
    env_path = path or (REPO_ROOT / ".env")
    try:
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
    except OSError:
        return


load_env()

def _resolve_path(value: str | None, fallback: Path) -> Path:
    if not value:
        return fallback
    candidate = Path(value)
    return candidate if candidate.is_absolute() else (REPO_ROOT / candidate)


DATA_DIR = _resolve_path(os.getenv("EZSPECTRUM_DATA_DIR"), REPO_ROOT / "data")
DB_PATH = _resolve_path(os.getenv("EZSPECTRUM_DB"), DATA_DIR / "ezspectrum.db")


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(slots=True)
class Config:
    data_dir: Path = DATA_DIR
    db_path: Path = DB_PATH
    host: str = os.getenv("EZSPECTRUM_HOST", "127.0.0.1")
    port: int = int(os.getenv("EZSPECTRUM_PORT", "8000"))

    # Spectrum
    spectrum_base_url: str = os.getenv("SPECTRUM_BASE_URL", "https://spectrum.um.edu.my")
    spectrum_token: str = os.getenv("SPECTRUM_TOKEN", "")
    spectrum_cookie: str = os.getenv("SPECTRUM_COOKIE", "")
    spectrum_username: str = os.getenv("SPECTRUM_USERNAME", "")
    spectrum_request_interval: float = float(os.getenv("SPECTRUM_REQUEST_INTERVAL", "1.2"))
    spectrum_timeout: int = int(os.getenv("SPECTRUM_TIMEOUT", "30"))

    # Telegram — one bot, reused.  The app is the only poller of this token.
    telegram_token: str = os.getenv("TELEGRAM_BOT_TOKEN", "")
    telegram_send_only: bool = _bool(os.getenv("TELEGRAM_SEND_ONLY"), False)
    telegram_allowed_chat_ids: tuple[str, ...] = field(
        default_factory=lambda: tuple(
            c.strip() for c in os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", "").split(",") if c.strip()
        )
    )

    # Google Calendar (optional)
    google_client_id: str = os.getenv("GOOGLE_CLIENT_ID", "")
    google_client_secret: str = os.getenv("GOOGLE_CLIENT_SECRET", "")
    google_redirect_uri: str = os.getenv(
        "GOOGLE_REDIRECT_URI", "http://127.0.0.1:8000/api/google/callback"
    )

    # Background workers
    scheduler_enabled: bool = _bool(os.getenv("EZSPECTRUM_SCHEDULER", "1"), True)
    dispatch_interval_seconds: int = int(os.getenv("EZSPECTRUM_DISPATCH_INTERVAL", "30"))
    secret_key: str = os.getenv("EZSPECTRUM_SECRET_KEY", "")
    # When set, every route except /healthz and /static requires HTTP Basic auth.
    # Mandatory before exposing the app beyond localhost.
    access_password: str = os.getenv("EZSPECTRUM_PASSWORD", "")

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)

    @property
    def app_name(self) -> str:
        return APP_NAME
