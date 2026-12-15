from __future__ import annotations

import os

from ezspectrum.config import DATA_DIR, REPO_ROOT, Config, load_env


def test_load_env_reads_missing_values_and_keeps_real_ones(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("EZTEST_FROM_FILE=hello\nEZTEST_ALREADY_SET=from-file\n# comment\n\n", encoding="utf-8")
    monkeypatch.delenv("EZTEST_FROM_FILE", raising=False)
    monkeypatch.setenv("EZTEST_ALREADY_SET", "real")
    load_env(env_file)
    assert os.environ["EZTEST_FROM_FILE"] == "hello"
    assert os.environ["EZTEST_ALREADY_SET"] == "real"


def test_relative_data_dir_is_anchored_to_repo_root():
    assert DATA_DIR.is_absolute()
    assert str(DATA_DIR).startswith(str(REPO_ROOT))


def test_config_honours_explicit_overrides(tmp_path):
    cfg = Config(data_dir=tmp_path, db_path=tmp_path / "x.db", telegram_token="")
    assert cfg.db_path == tmp_path / "x.db"
    assert cfg.telegram_token == ""
