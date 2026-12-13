"""Spectrum transport: session handling, rate limiting, retries, error mapping.

Spectrum is UM's Moodle instance.  Two auth modes are supported because Moodle
deployments differ:

``token``  — a Moodle web-service token (Site administration → Security → Mobile
             app → Web services, or /login/token.php for non-SSO accounts).
             Unlocks the documented Moodle Mobile REST API.
``cookie`` — a browser session cookie (``MoodleSession``) for the web UI.
             Needed for plugins that expose no web service, notably Attendance.

Neither mode is guessed: if no credential is configured the client reports
``mode: none`` and every collector degrades to "not connected" instead of
inventing data.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from ..timeutil import now_iso

logger = logging.getLogger(__name__)

USER_AGENT = "EzSpectrumEz/2.0 (student academic assistant)"


class SpectrumError(Exception):
    """Base class for Spectrum failures."""


class AuthExpired(SpectrumError):
    """The stored session/token is no longer valid — the student must re-link."""


class TransientError(SpectrumError):
    """Network blip, rate limit or server error — safe to retry later."""


class NotConfigured(SpectrumError):
    """No Spectrum credential is stored yet."""


@dataclass
class AuthState:
    mode: str = "none"
    ok: bool = False
    detail: str = "Not connected"
    checked_at: str | None = None
    site_name: str = ""
    user_name: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "ok": self.ok,
            "detail": self.detail,
            "checked_at": self.checked_at,
            "site_name": self.site_name,
            "user_name": self.user_name,
        }


@dataclass
class SpectrumClient:
    base_url: str = "https://spectrum.um.edu.my"
    token: str = ""
    cookie: str = ""
    request_interval: float = 1.2
    timeout: int = 30
    session: requests.Session = field(default_factory=requests.Session)
    _last_request: float = 0.0
    _clock: Any = time.monotonic
    _sleep: Any = time.sleep
    _state: AuthState = field(default_factory=AuthState)

    def __post_init__(self) -> None:
        self.base_url = (self.base_url or "").rstrip("/")
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "en"})
        if self.cookie:
            self.session.headers["Cookie"] = self.cookie

    # ---------------- auth ----------------

    def mark_ok(self, detail: str = "Credential verified") -> None:
        """Record a verified credential without another network round trip."""
        self._state = AuthState(
            mode=self.mode,
            ok=True,
            detail=detail,
            checked_at=now_iso(),
            site_name=self._state.site_name,
            user_name=self._state.user_name,
        )

    @property
    def mode(self) -> str:
        if self.token:
            return "token"
        if self.cookie:
            return "cookie"
        return "none"

    @property
    def state(self) -> AuthState:
        if self._state.checked_at is None:
            self._state.mode = self.mode
            self._state.detail = {
                "none": "No Spectrum credential configured",
                "token": "Web-service token configured (not yet verified)",
                "cookie": "Session cookie configured (not yet verified)",
            }[self.mode]
            self._state.ok = self.mode != "none"
        return self._state

    def configure(self, *, token: str | None = None, cookie: str | None = None) -> None:
        if token is not None:
            self.token = token.strip()
        if cookie is not None:
            self.cookie = cookie.strip()
            if self.cookie:
                self.session.headers["Cookie"] = self.cookie
            else:
                self.session.headers.pop("Cookie", None)
        self._state = AuthState(mode=self.mode)

    # ---------------- transport ----------------

    def _wait(self) -> None:
        if self.request_interval <= 0:
            return
        elapsed = self._clock() - self._last_request
        if elapsed < self.request_interval:
            self._sleep(self.request_interval - elapsed)
        self._last_request = self._clock()

    def url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return f"{self.base_url}/{path.lstrip('/')}"

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        retries: int = 3,
    ) -> requests.Response:
        if self.mode == "none":
            raise NotConfigured("No Spectrum credential configured")
        target = self.url(path)
        last_error: Exception | None = None
        for attempt in range(1, retries + 1):
            self._wait()
            try:
                response = self.session.request(
                    method,
                    target,
                    params=params,
                    data=data,
                    timeout=self.timeout,
                    allow_redirects=True,
                )
            except requests.RequestException as exc:
                last_error = TransientError(f"{type(exc).__name__}: {exc}")
                logger.warning("Spectrum request failed (%s/%s): %s", attempt, retries, exc)
                self._sleep(min(2 ** attempt, 8))
                continue
            if response.status_code in (401, 403):
                self._state = AuthState(
                    mode=self.mode, ok=False, detail="Session expired or access denied"
                )
                raise AuthExpired(f"HTTP {response.status_code} from {target}")
            if response.status_code == 429 or 500 <= response.status_code < 600:
                last_error = TransientError(f"HTTP {response.status_code} from {target}")
                retry_after = response.headers.get("Retry-After")
                wait = float(retry_after) if (retry_after or "").replace(".", "").isdigit() else 2 ** attempt
                logger.warning("Spectrum busy (HTTP %s), retrying in %ss", response.status_code, wait)
                self._sleep(min(wait, 30))
                continue
            if response.status_code >= 400:
                raise SpectrumError(f"HTTP {response.status_code} from {target}")
            if self.mode == "cookie" and "/login/" in response.url:
                self._state = AuthState(mode="cookie", ok=False, detail="Redirected to login — session expired")
                raise AuthExpired("Redirected to the Moodle login page")
            return response
        raise last_error or TransientError("Spectrum request failed")

    # ---------------- REST API ----------------

    def rest(self, function: str, **params: Any) -> Any:
        """Call a Moodle web-service function and return its decoded payload.

        Moodle's REST endpoint expects PHP-style indexed arrays
        (``courseids[0]=1&courseids[1]=2``), not comma-separated values.
        """
        if self.mode != "token":
            raise NotConfigured("Web-service token required for the Spectrum REST API")
        payload: dict[str, Any] = {"wstoken": self.token, "wsfunction": function, "moodlewsrestformat": "json"}
        for key, value in params.items():
            if value is None:
                continue
            if isinstance(value, (list, tuple)):
                for index, item in enumerate(value):
                    if item is not None:
                        payload[f"{key}[{index}]"] = item
            elif isinstance(value, bool):
                payload[key] = 1 if value else 0
            else:
                payload[key] = value
        response = self.request("POST", "/webservice/rest/server.php", data=payload)
        try:
            data = response.json()
        except ValueError as exc:
            raise SpectrumError(f"{function}: response was not JSON (HTML login page?)") from exc
        if isinstance(data, dict) and "exception" in data:
            code = str(data.get("errorcode") or "")
            message = str(data.get("message") or data.get("exception"))
            if code in {"servicerequireslogin", "invalidtoken", "accessexception", "nopermissions"}:
                self._state = AuthState(mode="token", ok=False, detail=f"{code}: {message}")
                raise AuthExpired(f"{code}: {message}")
            raise SpectrumError(f"{function}: {code} {message}")
        return data

    def soup(self, path: str, **params: Any) -> BeautifulSoup:
        response = self.request("GET", path, params=params)
        return BeautifulSoup(response.text, "html.parser")

    # ---------------- capability probe ----------------

    def check(self) -> AuthState:
        """Verify the credential and describe what it can actually read."""
        if self.mode == "none":
            self._state = AuthState(mode="none", ok=False, detail="No Spectrum credential configured", checked_at=now_iso())
            return self._state
        try:
            if self.mode == "token":
                info = self.rest("core_webservice_get_site_info")
                self._state = AuthState(
                    mode="token",
                    ok=True,
                    detail="Web-service token accepted",
                    checked_at=now_iso(),
                    site_name=str(info.get("sitename") or ""),
                    user_name=str(info.get("fullname") or info.get("username") or ""),
                )
            else:
                page = self.soup("/my/")
                text = page.get_text(" ", strip=True)[:400]
                logged_in = "log in" not in text.lower() or "logout" in page.get_text(" ", strip=True).lower()
                self._state = AuthState(
                    mode="cookie",
                    ok=logged_in,
                    detail="Session cookie accepted" if logged_in else "Cookie did not authenticate",
                    checked_at=now_iso(),
                )
        except AuthExpired as exc:
            self._state = AuthState(mode=self.mode, ok=False, detail=str(exc), checked_at=now_iso())
        except SpectrumError as exc:
            self._state = AuthState(mode=self.mode, ok=False, detail=str(exc), checked_at=now_iso())
        return self._state
