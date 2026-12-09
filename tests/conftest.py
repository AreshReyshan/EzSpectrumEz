from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ezspectrum import db  # noqa: E402
from ezspectrum.config import Config  # noqa: E402


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "test.db"
    db.init_db(path)
    return path


@pytest.fixture()
def conn(db_path: Path):
    """Autocommit connection so other connections (Flask, router) see writes."""
    connection = sqlite3.connect(db_path, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA busy_timeout=10000")
    yield connection
    connection.close()


@pytest.fixture()
def cfg(db_path: Path, tmp_path: Path) -> Config:
    return Config(
        data_dir=tmp_path,
        db_path=db_path,
        telegram_token="",
        spectrum_token="",
        spectrum_cookie="",
        scheduler_enabled=False,
    )


@pytest.fixture()
def app(cfg: Config):
    from ezspectrum.api import create_app

    application = create_app(cfg, start_background=False)
    application.testing = True
    return application


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def seeded_course(conn):
    from ezspectrum.timeutil import now_iso

    conn.execute(
        "INSERT INTO courses(id, fullname, shortname, category, summary, visible, first_seen_at, last_seen_at) "
        "VALUES('c1', 'Data Structures', 'WIX1002', '', '', 1, ?, ?)",
        (now_iso(), now_iso()),
    )
    return "c1"
