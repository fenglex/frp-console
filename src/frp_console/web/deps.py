"""Shared request helpers: settings, current user, role guards, CSRF, flash."""
from __future__ import annotations

from typing import Any

from fastapi import Depends, HTTPException, Request

from ..app import auth, service
from ..app.db import db_session, write_lock
from ..app.models import Session as DbSession, User
from ..settings import Settings, load_settings


def get_settings() -> Settings:
    return load_settings()


def _token(request: Request) -> str | None:
    return request.cookies.get(auth.COOKIE_NAME)


def current_session(request: Request):
    settings = get_settings()  # called directly (not via FastAPI DI) from sync helpers
    db = db_session()
    try:
        with write_lock:
            row, user = auth.get_session(db, _token(request), settings.session_idle_minutes)
            if row is not None:
                db.commit()
        return row, user
    finally:
        db.close()


def get_user(request: Request) -> User | None:
    """JSON API actor: API key (Bearer / X-API-Key) wins, else the cookie session.
    Callers are stateless JSON endpoints — they carry no CSRF surface, so a
    bearer token is an acceptable credential here. HTML pages must use
    require_user()/require_page_user(), which never look at API keys."""
    key = api_key_from_request(request)
    if key:
        try:
            hit = service.apikey_authenticate(key)
        except Exception:  # noqa: BLE001 - auth helper must not 500
            return None
        return hit[0] if hit else None
    _row, user = current_session(request)
    return user


def api_key_from_request(request: Request) -> str:
    """Extract an API key from `Authorization: Bearer fpc_…` or `X-API-Key: fpc_…`."""
    authz = request.headers.get("authorization", "")
    if authz.lower().startswith("bearer "):
        return authz[7:].strip()
    return request.headers.get("x-api-key", "").strip()


def has_api_key(request: Request) -> bool:
    return bool(api_key_from_request(request))


LOGIN_REDIRECT = "/login?expired=1"


def require_user(request: Request) -> User:
    user = get_user(request)
    if user is None:
        if has_api_key(request):
            # Bearer token was presented but invalid: answer in HTTP terms, not a redirect.
            raise HTTPException(status_code=401, detail="invalid or revoked API key")
        raise HTTPException(status_code=302, headers={"Location": LOGIN_REDIRECT})
    return user


def require_page_user(request: Request) -> User:
    """HTML page guard: cookie session only. API keys are deliberately NOT
    accepted here — a page is a browser surface with CSRF protection, and a
    bearer token must never be able to drive it."""
    _row, user = current_session(request)
    if user is None:
        raise HTTPException(status_code=302, headers={"Location": LOGIN_REDIRECT})
    return user


# Single-account deployment: there are no roles any more. The names stay as
# aliases so call sites keep their self-documenting intent.
require_operator = require_user
require_admin = require_user


# ------------------------------------------------------------------ CSRF / flash
def csrf_token(request: Request) -> str:
    row, _user = current_session(request)
    return row.csrf if row is not None else ""


async def check_csrf(request: Request) -> None:
    """Form-post guard: compare submitted token with the session's token."""
    row, _user = current_session(request)
    if row is None:
        raise HTTPException(status_code=302, headers={"Location": LOGIN_REDIRECT})
    form = await request.form()
    given = str(form.get("_csrf", ""))
    if not given or given != row.csrf:
        raise HTTPException(status_code=403, detail="CSRF 校验失败，请刷新页面重试")


def flash_set(request: Request, message: str, kind: str = "ok") -> None:
    """One-shot message stored on the session row (survives the redirect of PRG)."""
    row, _user = current_session(request)
    if row is not None:
        db = db_session()
        try:
            with write_lock:
                fresh = db.get(DbSession, row.id)
                if fresh is not None:
                    fresh.flash = f"{kind}|{message[:500]}"
                    db.commit()
        finally:
            db.close()


def flash_pop(request: Request) -> tuple[str, str] | None:
    row, _user = current_session(request)
    if row is None or not row.flash:
        return None
    db = db_session()
    try:
        with write_lock:
            fresh = db.get(DbSession, row.id)
            if fresh is None or not fresh.flash:
                return None
            msg = fresh.flash
            fresh.flash = ""
            db.commit()
    finally:
        db.close()
    kind, _, message = msg.partition("|")
    return message, kind if kind in ("ok", "error", "warn", "apikey") else "ok"


def base_context(request: Request, user: User | None, **extra: Any) -> dict:
    ctx: dict[str, Any] = {
        "request": request,
        "user": user,
        "csrf": csrf_token(request) if user else "",
        "flash": flash_pop(request),
        "active": "",
    }
    try:
        from ..app import service

        ctx["frps"] = service.single_frps(load_settings())
    except Exception:  # noqa: BLE001 - footer must never break a page
        ctx["frps"] = None
    ctx.update(extra)
    return ctx


def client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else ""
