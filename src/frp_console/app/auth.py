"""Passwords, pull tokens and browser sessions.

- User passwords: scrypt (stdlib, no native dependency).
- Client pull tokens: 32 random bytes; only sha256 is stored (they are high-entropy,
  so a plain hash is sufficient and keeps verification cheap).
- Browser sessions: server-side rows in SQLite; the cookie holds an opaque random
  token whose sha256 is the primary key. CSRF token is per-session.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from datetime import timedelta

from sqlalchemy import select

from .models import Session as DbSession
from .models import User, utcnow

COOKIE_NAME = "frpc_session"
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**14, 8, 1


# ---------------------------------------------------------------- passwords
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=32)
    return "scrypt$%d$%d$%d$%s$%s" % (
        _SCRYPT_N,
        _SCRYPT_R,
        _SCRYPT_P,
        salt.hex(),
        base64.b64encode(dk).decode(),
    )


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt_hex, hash_b64 = stored.split("$")
        if algo != "scrypt":
            return False
        dk = hashlib.scrypt(
            password.encode(), salt=bytes.fromhex(salt_hex), n=int(n), r=int(r), p=int(p), dklen=32
        )
        return hmac.compare_digest(base64.b64encode(dk).decode(), hash_b64)
    except (ValueError, TypeError):
        return False


# ---------------------------------------------------------------- tokens
def new_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def gen_password(length: int = 20) -> str:
    alphabet = "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(length))


# ---------------------------------------------------------------- sessions
def create_session(db, user_id: int, ip: str, ua: str, idle_minutes: int) -> tuple[str, str]:
    token = new_token(32)
    csrf = new_token(24)
    now = utcnow()
    row = DbSession(
        id=hash_token(token),
        user_id=user_id,
        csrf=csrf,
        created_at=now,
        last_active=now,
        expires_at=now + timedelta(minutes=idle_minutes),
        ip=ip[:64],
        ua=ua[:256],
    )
    db.add(row)
    db.flush()
    return token, csrf


def get_session(db, token: str | None, idle_minutes: int):
    """Return (session_row, user_row) if valid, else (None, None). Sliding expiry."""
    if not token:
        return None, None
    row = db.get(DbSession, hash_token(token))
    if row is None:
        return None, None
    now = utcnow()
    if row.expires_at < now:
        db.delete(row)
        db.flush()
        return None, None
    if (now - row.last_active).total_seconds() > 60:
        row.last_active = now
        row.expires_at = now + timedelta(minutes=idle_minutes)
        db.flush()
    user = db.get(User, row.user_id)
    if user is None or user.disabled:
        db.delete(row)
        db.flush()
        return None, None
    return row, user


def destroy_session(db, token: str | None) -> None:
    if not token:
        return
    row = db.get(DbSession, hash_token(token))
    if row is not None:
        db.delete(row)
        db.flush()


def purge_expired_sessions(db) -> int:
    now = utcnow()
    stale = db.scalars(select(DbSession).where(DbSession.expires_at < now)).all()
    for s in stale:
        db.delete(s)
    if stale:
        db.flush()
    return len(stale)


# ---------------------------------------------------------------- lockout
class LoginLockout:
    """In-memory per-username failure counter (single-process service)."""

    def __init__(self) -> None:
        self._fails: dict[str, list[float]] = {}
        self._locked_until: dict[str, float] = {}

    def is_locked(self, username: str) -> float:
        """Return remaining lock seconds (0 when not locked)."""
        import time

        until = self._locked_until.get(username, 0.0)
        return max(0.0, until - time.time())

    def record_failure(self, username: str, max_failures: int, lock_seconds: int) -> bool:
        import time

        now = time.time()
        recent = [t for t in self._fails.get(username, []) if now - t < lock_seconds]
        recent.append(now)
        self._fails[username] = recent
        if len(recent) >= max_failures:
            self._locked_until[username] = now + lock_seconds
            self._fails[username] = []
            return True
        return False

    def reset(self, username: str) -> None:
        self._fails.pop(username, None)
        self._locked_until.pop(username, None)
