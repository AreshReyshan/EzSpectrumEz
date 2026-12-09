"""Secret storage.

Spectrum session cookies / web-service tokens and the Google refresh token are
sensitive: they are stored encrypted in the local SQLite database, never in
plaintext logs and never in the repository.  When ``cryptography`` is available
the Fernet key lives in ``data/.secret.key`` (chmod 600).  Without it we fall
back to an obfuscation-only encoding and surface that state in the dashboard so
the student is never misled about the protection level.
"""

from __future__ import annotations

import base64
import os
from pathlib import Path

from .config import DATA_DIR

try:  # optional: installed on most hosts, but EzSpectrumEz must run without it
    from cryptography.fernet import Fernet, InvalidToken

    _HAVE_CRYPTO = True
except Exception:  # pragma: no cover
    Fernet = None  # type: ignore[assignment]
    InvalidToken = Exception  # type: ignore[assignment,misc]
    _HAVE_CRYPTO = False


def protection_level() -> str:
    return "fernet" if _HAVE_CRYPTO else "base64-obfuscation"


def _key_path() -> Path:
    return Path(os.getenv("EZSPECTRUM_KEY_FILE") or (DATA_DIR / ".secret.key"))


def _fernet() -> "Fernet":
    path = _key_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        key = path.read_bytes().strip()
    else:
        key = Fernet.generate_key()
        path.write_bytes(key)
        try:
            os.chmod(path, 0o600)
        except OSError:  # pragma: no cover - windows
            pass
    return Fernet(key)


def encrypt(plaintext: str) -> str:
    if not plaintext:
        return ""
    if _HAVE_CRYPTO:
        return "f1:" + _fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")
    return "b1:" + base64.urlsafe_b64encode(plaintext.encode("utf-8")).decode("ascii")


def decrypt(ciphertext: str) -> str:
    if not ciphertext:
        return ""
    if ciphertext.startswith("f1:"):
        if not _HAVE_CRYPTO:  # pragma: no cover
            raise RuntimeError("encrypted secret found but cryptography is not installed")
        try:
            return _fernet().decrypt(ciphertext[3:].encode("ascii")).decode("utf-8")
        except InvalidToken as exc:
            raise ValueError("cannot decrypt stored secret (key changed?)") from exc
    if ciphertext.startswith("b1:"):
        return base64.urlsafe_b64decode(ciphertext[3:].encode("ascii")).decode("utf-8")
    return ciphertext


def mask(secret: str) -> str:
    """Show only enough to confirm which credential is stored."""
    if not secret:
        return ""
    if len(secret) <= 8:
        return "•" * len(secret)
    return f"{secret[:4]}…{secret[-2:]}"


def store_secret(conn, key: str, value: str, now: str) -> None:
    if value:
        conn.execute(
            "INSERT INTO secrets(key, value, updated_at) VALUES(?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, encrypt(value), now),
        )
    else:
        conn.execute("DELETE FROM secrets WHERE key=?", (key,))


def load_secret(conn, key: str) -> str:
    row = conn.execute("SELECT value FROM secrets WHERE key=?", (key,)).fetchone()
    if not row:
        return ""
    try:
        return decrypt(row["value"])
    except Exception:
        return ""


def has_secret(conn, key: str) -> bool:
    return conn.execute("SELECT 1 FROM secrets WHERE key=?", (key,)).fetchone() is not None
