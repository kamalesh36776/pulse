"""Panel admin auth + ``web.json`` compatibility.

The on-disk format is unchanged from the original panel::

    {"secret": hex, "user": str|null, "password": "salt_hex$scrypt_hex",
     "smb": {"enabled": bool, "share": str, "username": str, "password": str}}

Passwords use scrypt (n=2**14, r=8, p=1) exactly as before, so an
existing web.json keeps working. Session cookies are signed with
itsdangerous; they are now *timed* (14-day max age enforced server-side),
so upgrading simply asks for one fresh login.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

SESSION_MAX_AGE = 60 * 60 * 24 * 14  # 14 days, as before


SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**14, 8, 1


def hash_password(password: str, salt: bytes | None = None) -> str:
    """Hash as ``scrypt$n$r$p$salt_hex$hash_hex`` (params stored, so
    they can be raised later without breaking existing logins)."""
    salt = salt or secrets.token_bytes(16)
    derived = hashlib.scrypt(password.encode(), salt=salt,
                             n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P)
    return (f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}"
            f"${salt.hex()}${derived.hex()}")


def verify_password(password: str, stored: str) -> bool:
    """Constant-time check; accepts the legacy ``salt$hash`` format."""
    if not stored or "$" not in stored:
        return False
    parts = stored.split("$")
    try:
        if parts[0] == "scrypt" and len(parts) == 6:
            n, r, p_ = int(parts[1]), int(parts[2]), int(parts[3])
            # Sanity-bound stored params against a tampered web.json.
            # Floor is the issued strength: Pulse has only ever
            # written n=2**14 (legacy format too), so a weaker
            # stored n is tampering, never a real old hash.
            if not (SCRYPT_N <= n <= 2**20 and 1 <= r <= 32
                    and 1 <= p_ <= 16):
                return False
            salt, hash_hex = bytes.fromhex(parts[4]), parts[5]
        elif len(parts) == 2:  # legacy format, params were fixed
            n, r, p_ = SCRYPT_N, SCRYPT_R, SCRYPT_P
            salt, hash_hex = bytes.fromhex(parts[0]), parts[1]
        else:
            return False
        candidate = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p_)
    except (ValueError, OverflowError):
        # Bad hex, or stored params scrypt rejects (n not a power
        # of two, absurd memory): a tampered web.json must fail
        # closed, not crash the login route.
        return False
    return hmac.compare_digest(candidate.hex(), hash_hex)


def default_web_config() -> dict[str, Any]:
    return {
        "secret": secrets.token_hex(32),
        "user": None,
        "password": None,
        "smb": {"enabled": False, "share": "library",
                "username": "pulse", "password": ""},
    }


class WebConfig:
    """Load/save web.json, preserving unknown keys from older versions."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> dict[str, Any]:
        if self.path.exists():
            try:
                cfg = json.loads(self.path.read_text())
                if isinstance(cfg, dict) and cfg.get("secret"):
                    cfg.setdefault("user", None)
                    cfg.setdefault("password", None)
                    cfg.setdefault("smb", default_web_config()["smb"])
                    return cfg
                log.warning("web.json missing secret; regenerating defaults")
            except (json.JSONDecodeError, OSError) as exc:
                log.warning("Could not read web.json (%s); using defaults", exc)
        cfg = default_web_config()
        self.save(cfg)
        return cfg

    def save(self, cfg: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, indent=2))
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)


class SessionSigner:
    """Signed, expiring session cookie payloads (itsdangerous)."""

    def __init__(self, secret: str) -> None:
        from itsdangerous import URLSafeTimedSerializer

        self._serializer = URLSafeTimedSerializer(secret, salt="pulse")

    def dumps(self, user: str) -> str:
        return self._serializer.dumps({"u": user})

    def loads(self, raw: str) -> str | None:
        """Return the username for a valid, unexpired cookie, else None."""
        from itsdangerous import BadSignature, SignatureExpired

        try:
            data = self._serializer.loads(raw, max_age=SESSION_MAX_AGE)
        except (BadSignature, SignatureExpired):
            return None
        return data.get("u") if isinstance(data, dict) else None
