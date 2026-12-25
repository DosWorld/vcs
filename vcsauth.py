
#
# MIT License
#
# (c) 2026 Viacheslav Komenda
"""
User authentication for vcs-server.

Users file (JSON), reloaded when its mtime changes:
  {"alice": {"token_sha256": "<hex>", "role": "write"}}
Roles: read < write < admin. Tokens are stored only as
SHA-256 hashes. A legacy single token maps to "admin".
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import threading
from pathlib import Path

ROLES = {"read": 1, "write": 2, "admin": 3}


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def gen_token() -> tuple[str, str]:
    """Return (token, sha256) for a new random token."""
    tok = secrets.token_urlsafe(24)
    return tok, token_hash(tok)


def role_ok(role: str, need: str) -> bool:
    return ROLES.get(role, 0) >= ROLES[need]


class Users:
    """Token -> (name, role) lookup.

    open_mode is true when neither a users file nor a
    legacy token is configured: everyone is admin.
    """

    def __init__(self, path: Path | None = None,
                 legacy_token: str = ""):
        self.path = path
        self.legacy = token_hash(legacy_token) \
            if legacy_token else ""
        self._lock = threading.Lock()
        self._stamp = None  # (mtime_ns, size) loaded
        self._error = ""  # last reload error, reported once
        self._by_hash: dict[str, tuple[str, str]] = {}
        if path is not None:
            self._reload()

    @property
    def open_mode(self) -> bool:
        return self.path is None and not self.legacy

    def _reload(self) -> None:
        st = self.path.stat()
        stamp = (st.st_mtime_ns, st.st_size)
        if stamp == self._stamp:
            return
        data = json.loads(
            self.path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("users file: object expected")
        table = {}
        for name, rec in data.items():
            role = rec.get("role") if isinstance(rec, dict) \
                else None
            digest = rec.get("token_sha256") \
                if isinstance(rec, dict) else None
            if not isinstance(role, str) or role not in ROLES \
                    or not isinstance(digest, str) or \
                    len(digest) != 64:
                print(f"users file: bad record '{name}' "
                      "skipped (needs role, token_sha256)")
                continue
            table[digest.lower()] = (name, role)
        self._by_hash = table
        self._stamp = stamp

    def lookup(self, token: str) -> tuple[str, str] | None:
        """Return (name, role) for a token or None."""
        if self.open_mode:
            return ("", "admin")
        if not token:
            return None
        digest = token_hash(token)
        if self.legacy and \
                hmac.compare_digest(digest, self.legacy):
            return ("admin", "admin")
        if self.path is None:
            return None
        with self._lock:
            try:
                self._reload()
                self._error = ""
            except FileNotFoundError:
                self._by_hash, self._stamp = {}, None
                self._report("users file missing: all tokens "
                             "refused until it is back")
            except (OSError, ValueError) as e:
                self._report(f"users file not reloaded: {e}")
            return self._by_hash.get(digest)

    def _report(self, message: str) -> None:
        """Print a reload problem once, not per request."""
        if message != self._error:
            print(message)
            self._error = message
