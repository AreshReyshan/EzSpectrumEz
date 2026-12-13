from __future__ import annotations

import base64

import pytest

from ezspectrum.api import create_app
from ezspectrum.config import Config


@pytest.fixture()
def guarded_app(cfg: Config):
    from dataclasses import replace

    guarded = replace(cfg, access_password="s3cret-pass")
    app = create_app(guarded, start_background=False)
    app.testing = True
    return app


def _basic(user: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def test_healthz_is_open(guarded_app):
    client = guarded_app.test_client()
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.data == b"ok"


def test_dashboard_requires_password(guarded_app):
    client = guarded_app.test_client()
    response = client.get("/")
    assert response.status_code == 401
    assert "Basic" in response.headers["WWW-Authenticate"]


def test_api_requires_password(guarded_app):
    client = guarded_app.test_client()
    assert client.get("/api/health").status_code == 401
    assert client.get("/api/overview").status_code == 401


def test_correct_password_grants_access(guarded_app):
    client = guarded_app.test_client()
    response = client.get("/api/health", headers=_basic("student", "s3cret-pass"))
    assert response.status_code == 200
    assert response.get_json()["app"] == "EzSpectrumEz"


def test_wrong_password_is_rejected(guarded_app):
    client = guarded_app.test_client()
    assert client.get("/api/health", headers=_basic("student", "nope")).status_code == 401


def test_static_assets_stay_public(guarded_app):
    client = guarded_app.test_client()
    assert client.get("/static/styles.css").status_code == 200


def test_no_password_means_open_locally(client):
    assert client.get("/api/health").status_code == 200
