from __future__ import annotations

import pytest
from bs4 import BeautifulSoup

from ezspectrum.spectrum.client import AuthExpired, SpectrumClient, TransientError


def test_rest_encodes_lists_as_php_arrays(monkeypatch):
    client = SpectrumClient(base_url="https://spectrum.um.edu.my", token="t0ken")
    captured: dict = {}

    class Response:
        status_code = 200
        text = "{}"
        url = "https://spectrum.um.edu.my/webservice/rest/server.php"

        def json(self):
            return {"ok": 1}

    def fake_request(method, path, **kwargs):
        captured.update(kwargs.get("data") or {})
        return Response()

    monkeypatch.setattr(client, "request", fake_request)
    client.rest("mod_assign_get_assignments", courseids=[101, 102], userid=7)
    assert captured["courseids[0]"] == 101
    assert captured["courseids[1]"] == 102
    assert "courseids" not in captured
    assert captured["userid"] == 7
    assert captured["wstoken"] == "t0ken"
    assert captured["moodlewsrestformat"] == "json"


def test_url_join_keeps_a_single_slash():
    client = SpectrumClient(base_url="https://spectrum.um.edu.my/")
    expected = "https://spectrum.um.edu.my/webservice/rest/server.php"
    assert client.url("/webservice/rest/server.php") == expected
    assert client.url("webservice/rest/server.php") == expected
    assert client.url("https://example.com/x") == "https://example.com/x"


def test_check_with_token_reports_site(monkeypatch):
    client = SpectrumClient(base_url="https://spectrum.um.edu.my", token="t0ken")
    monkeypatch.setattr(
        client,
        "rest",
        lambda function, **params: {"sitename": "SPeCTRUM", "fullname": "Aresh", "userid": 7},
    )
    state = client.check()
    assert state.ok is True
    assert state.mode == "token"
    assert state.site_name == "SPeCTRUM"
    assert state.checked_at


def test_check_with_invalid_token_is_not_ok(monkeypatch):
    client = SpectrumClient(base_url="https://spectrum.um.edu.my", token="bad")
    monkeypatch.setattr(client, "rest", lambda function, **params: (_ for _ in ()).throw(AuthExpired("invalidtoken")))
    state = client.check()
    assert state.ok is False
    assert "invalidtoken" in state.detail


def test_check_survives_transport_failure(monkeypatch):
    client = SpectrumClient(base_url="https://spectrum.um.edu.my", token="t0ken")
    monkeypatch.setattr(
        client, "rest", lambda function, **params: (_ for _ in ()).throw(TransientError("connection reset"))
    )
    state = client.check()
    assert state.ok is False
    assert "connection reset" in state.detail


def test_check_with_cookie_reads_my_page(monkeypatch):
    client = SpectrumClient(base_url="https://spectrum.um.edu.my", cookie="MoodleSession=abc")
    monkeypatch.setattr(
        client, "soup", lambda path, **params: BeautifulSoup("<html><body>Log out</body></html>", "html.parser")
    )
    state = client.check()
    assert state.mode == "cookie"
    assert state.checked_at


def test_credentials_endpoint_returns_json_not_500(client, app, monkeypatch):
    """The bug that produced 'internal error': check() must not raise."""
    spectrum = app.extensions["ez"]["client"]
    monkeypatch.setattr(
        spectrum, "rest", lambda function, **params: (_ for _ in ()).throw(TransientError("no route to host"))
    )
    response = client.post("/api/spectrum/credentials", json={"token": "abc123"})
    assert response.status_code == 400
    body = response.get_json()
    assert body["ok"] is False
    assert "no route to host" in body["state"]["detail"]
