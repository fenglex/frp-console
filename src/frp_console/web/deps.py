"""Shared request helpers: settings, current user, role guards, CSRF, flash."""
from __future__ import annotations

from typing import Any

from fastapi import Depends, HTTPException, Request

from ..app import auth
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
    _row, user = current_session(request)
    return user


def require_user(request: Request) -> User:
    user = get_user(request)
    if user is None:
        raise HTTPException(status_code=302, headers={"Location": "/login"})
    return user


def require_page_user(request: Request) -> User:
    """Page guard that also forces the initial-password change flow."""
    user = require_user(request)
    if user.must_change_pwd and request.url.path != "/me/password":
        raise HTTPException(status_code=302, headers={"Location": "/me/password"})
    return user


def require_role(minimum: str):
    order = {"viewer": 0, "operator": 1, "admin": 2}

    def guard(user: User = Depends(require_user)) -> User:
        if order.get(user.role, 0) < order[minimum]:
            raise HTTPException(status_code=403, detail="权限不足（需要 " + minimum + " 及以上）")
        return user

    return guard


def require_operator(user: User = Depends(require_user)) -> User:
    return require_role("operator")(user)


def require_admin(user: User = Depends(require_user)) -> User:
    return require_role("admin")(user)


# ------------------------------------------------------------------ CSRF / flash
def csrf_token(request: Request) -> str:
    row, _user = current_session(request)
    return row.csrf if row is not None else ""


async def check_csrf(request: Request) -> None:
    """Form-post guard: compare submitted token with the session's token."""
    row, _user = current_session(request)
    if row is None:
        raise HTTPException(status_code=302, headers={"Location": "/login"})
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
    return message, kind if kind in ("ok", "error", "warn") else "ok"


def base_context(request: Request, user: User | None, **extra: Any) -> dict:
    ctx: dict[str, Any] = {
        "request": request,
        "user": user,
        "csrf": csrf_token(request) if user else "",
        "flash": flash_pop(request),
        "active": "",
    }
    ctx.update(extra)
    return ctx


def client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else ""
