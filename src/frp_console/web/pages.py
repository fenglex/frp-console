"""HTML pages — the primary operator interface (G7). All logic lives in
app.service; these handlers only shape forms and redirects (PRG everywhere).
"""
from __future__ import annotations

import difflib
import json
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from .. import __version__
from ..app import auth, service
from ..app.auth import COOKIE_NAME
from ..app.models import User, utcnow
from ..app.render import PROXY_TYPES, VISITOR_TYPES
from ..app.service import ServiceError
from ..settings import load_settings
from .deps import (
    base_context,
    check_csrf,
    client_ip,
    flash_set,
    get_user,
    require_admin,
    require_operator,
    require_page_user,
    require_user,
)

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
DEPLOY_DIR = Path(__file__).resolve().parent.parent / "deploy"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.globals["version"] = __version__
templates.env.filters["tojson_attr"] = lambda v: json.dumps(v, ensure_ascii=False)
router = APIRouter(tags=["pages"])


def _render(request: Request, user: User | None, name: str, **ctx):
    return templates.TemplateResponse(request, name, base_context(request, user, **ctx))


def _redirect(message: str, kind: str = "ok", to: str | None = None, request: Request | None = None):
    flash_set(request, message, kind)  # type: ignore[arg-type]
    return RedirectResponse(to or "/", status_code=303)


def _svc(call, request: Request, user: User, back: str):
    """Run a service call; on ServiceError flash the message and go back."""
    try:
        return call()
    except ServiceError as e:
        detail = f"（{e.detail}）" if e.detail else ""
        return _redirect(f"{e.message}{detail}", "error", back, request)


async def _form(request: Request):
    form = await request.form()
    await check_csrf(request)
    return form


# ====================================================================== login / logout
@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, user: User | None = Depends(get_user)):
    settings = load_settings()
    if user is not None:
        return RedirectResponse("/", status_code=303)
    return _render(request, None, "login.html", error="", active="login")


@router.post("/login")
async def login_submit(request: Request):
    settings = load_settings()
    form = await request.form()
    username = str(form.get("username", "")).strip()
    password = str(form.get("password", ""))
    from ..app.db import db_session

    with db_session() as s, s.begin():
        locked = settings_login_locked(settings, username)
        if locked > 0:
            return _render(request, None, "login.html", error=f"失败次数过多，请 {locked // 60 + 1} 分钟后重试", active="login")
        from sqlalchemy import select

        row = s.scalar(select(User).where(User.username == username))
        ok = row is not None and not row.disabled and auth.verify_password(password, row.password_hash)
        if not ok:
            settings_login_fail(settings, username)
            return _render(request, None, "login.html", error="用户名或密码错误", active="login")
        token, _csrf = auth.create_session(s, row.id, client_ip(request), request.headers.get("user-agent", ""), settings.session_idle_minutes)
    resp = RedirectResponse("/me/password" if row.must_change_pwd else "/", status_code=303)
    resp.set_cookie(
        COOKIE_NAME, token, httponly=True, samesite="lax",
        secure=settings.secure_cookie, max_age=settings.session_idle_minutes * 60,
    )
    return resp


def settings_login_locked(settings, username: str) -> float:
    return _lockout(settings).is_locked(username)


def settings_login_fail(settings, username: str) -> None:
    _lockout(settings).record_failure(username, settings.login_max_failures, settings.login_lock_seconds)


_LOCKOUT = auth.LoginLockout()


def _lockout(settings):
    return _LOCKOUT


@router.post("/logout")
async def logout(request: Request):
    form = await request.form()
    await check_csrf(request)
    from ..app.db import db_session

    with db_session() as s, s.begin():
        auth.destroy_session(s, request.cookies.get(COOKIE_NAME))
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(COOKIE_NAME)
    return resp


# ====================================================================== my password
@router.get("/me/password", response_class=HTMLResponse)
def my_password_page(request: Request, user: User = Depends(require_user)):
    return _render(request, user, "me_password.html", error="", active="")


@router.post("/me/password")
async def my_password_submit(request: Request, user: User = Depends(require_user)):
    form = await _form(request)
    p1, p2 = str(form.get("password1", "")), str(form.get("password2", ""))
    if len(p1) < 8:
        return _render(request, user, "me_password.html", error="密码至少 8 位", active="")
    if p1 != p2:
        return _render(request, user, "me_password.html", error="两次输入的密码不一致", active="")
    service.user_set_password(user.username, user.id, p1, must_change=False)
    flash_set(request, "密码已更新", "ok")
    return RedirectResponse("/", status_code=303)


# ====================================================================== dashboard
@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, user: User = Depends(require_page_user)):
    settings = load_settings()
    views = service.all_client_views(settings)
    counts = service.state_counts(settings)
    recent = service.push_list(limit=10)
    client_map = {c.id: c for c in service.client_list()}
    return _render(
        request, user, "dashboard.html",
        views=views, counts=counts, recent=recent, client_map=client_map, active="dashboard",
    )


# ====================================================================== clients
@router.get("/clients", response_class=HTMLResponse)
def clients_list(request: Request, user: User = Depends(require_page_user), state: str = "", grp: str = ""):
    settings = load_settings()
    views = service.all_client_views(settings)
    if state:
        views = [v for v in views if (v.state_label() == state)]
    if grp:
        views = [v for v in views if v.client.grp == grp]
    grps = sorted({v.client.grp for v in service.all_client_views(settings)})
    frps_list = service.frps_list()
    return _render(request, user, "clients/list.html", views=views, grps=grps, frps_list=frps_list,
                   f_state=state, f_grp=grp, active="clients")


@router.get("/clients/new", response_class=HTMLResponse)
def client_new_page(request: Request, user: User = Depends(require_page_user)):
    frps_list = service.frps_list()
    versions = sorted(service_installed_versions(), reverse=True)
    if not frps_list:
        return _redirect("请先添加 frps 实例", "error", "/frps", request)
    return _render(request, user, "clients/form.html", client=None, frps_list=frps_list,
                   versions=versions, os_archs=_OS_ARCHS, error="", active="clients")


@router.post("/clients/new")
async def client_new_submit(request: Request, user: User = Depends(require_operator)):
    form = await _form(request)
    settings = load_settings()
    try:
        row, token = service.client_create(
            user.username,
            name=str(form.get("name", "")), frps_id=int(form.get("frps_id", 0) or 0),
            grp=str(form.get("grp", "default")), frp_version=str(form.get("frp_version", "")),
            os_arch=str(form.get("os_arch", "linux_amd64")), admin_port=int(form.get("admin_port", 7400) or 7400),
            admin_user=str(form.get("admin_user", "frpadmin")), extra_json=str(form.get("extra_json", "{}") or "{}"),
            notes=str(form.get("notes", "")),
        )
    except ServiceError as e:
        frps_list = service.frps_list()
        detail = f"（{e.detail}）" if e.detail else ""
        return _render(request, user, "clients/form.html", client=None, frps_list=frps_list,
                       versions=sorted(service_installed_versions(), reverse=True), os_archs=_OS_ARCHS,
                       error=e.message + detail, form_data=dict(form), active="clients")
    return RedirectResponse(f"/clients/{row.id}/created?token={quote(token)}", status_code=303)


@router.get("/clients/{client_id}/created", response_class=HTMLResponse)
def client_created(request: Request, client_id: int, token: str = "", user: User = Depends(require_operator)):
    settings = load_settings()
    view = service.client_view(settings, client_id)
    frps = view.frps
    base = settings.external_url or str(request.base_url).rstrip("/")
    install_cmd = f"curl -fsSL {base}/install.sh | bash -s -- --console {base} --token {token}"
    return _render(request, user, "clients/created.html", view=view, frps=frps, token=token,
                   install_cmd=install_cmd, active="clients")


@router.get("/clients/{client_id}", response_class=HTMLResponse)
def client_detail(request: Request, client_id: int, user: User = Depends(require_page_user)):
    settings = load_settings()
    view = service.client_view(settings, client_id)
    pushes = service.push_list(client_id, limit=10)
    acks = service.acks_for(client_id, limit=8)
    snaps = service.snapshot_list(client_id, limit=10)
    return _render(request, user, "clients/detail.html", view=view, v=view, pushes=pushes, acks=acks,
                   snaps=snaps, active="clients")


@router.get("/clients/{client_id}/panel", response_class=HTMLResponse)
def client_panel(request: Request, client_id: int, user: User = Depends(require_page_user)):
    """Polled fragment: status + latest reports only."""
    settings = load_settings()
    view = service.client_view(settings, client_id)
    acks = service.acks_for(client_id, limit=5)
    pushes = service.push_list(client_id, limit=5)
    return templates.TemplateResponse(
        request, "clients/panel.html", base_context(request, user, v=view, acks=acks, pushes=pushes)
    )


@router.get("/clients/{client_id}/edit", response_class=HTMLResponse)
def client_edit_page(request: Request, client_id: int, user: User = Depends(require_page_user)):
    settings = load_settings()
    view = service.client_view(settings, client_id)
    return _render(request, user, "clients/form.html", client=view.client, frps_list=service.frps_list(),
                   versions=sorted(service_installed_versions(), reverse=True), os_archs=_OS_ARCHS, error="", active="clients")


@router.post("/clients/{client_id}/edit")
async def client_edit_submit(request: Request, client_id: int, user: User = Depends(require_operator)):
    form = await _form(request)
    settings = load_settings()
    fields = dict(
        name=str(form.get("name", "")), grp=str(form.get("grp", "default")),
        frps_id=int(form.get("frps_id", 0) or 0), frp_version=str(form.get("frp_version", "")),
        os_arch=str(form.get("os_arch", "linux_amd64")), admin_port=int(form.get("admin_port", 7400) or 7400),
        admin_user=str(form.get("admin_user", "frpadmin")), extra_json=str(form.get("extra_json", "{}") or "{}"),
        notes=str(form.get("notes", "")),
    )
    if not str(form.get("admin_password", "")):
        fields.pop("admin_password", None)
    else:
        fields["admin_password"] = str(form.get("admin_password"))

    def call():
        return service.client_update(user.username, client_id, **fields)
    return _svc(call, request, user, f"/clients/{client_id}/edit") or _redirect("客户端已更新；若改动影响配置，请下发使其生效", "ok", f"/clients/{client_id}", request)


@router.post("/clients/{client_id}/delete")
async def client_delete_submit(request: Request, client_id: int, user: User = Depends(require_operator)):
    form = await _form(request)
    name = service.client_get(client_id).name
    if not str(form.get("note", "")).strip():
        return _redirect("请填写操作原因后再执行删除", "error", f"/clients/{client_id}", request)

    def call():
        return service.client_delete(user.username, client_id)
    return _svc(call, request, user, f"/clients/{client_id}") or _redirect(f"客户端 {name} 已删除", "ok", "/clients", request)


@router.post("/clients/{client_id}/push")
async def client_push(request: Request, client_id: int, user: User = Depends(require_operator)):
    form = await _form(request)
    settings = load_settings()
    note = str(form.get("note", ""))

    def call():
        return service.push_publish(settings, user.username, client_id, note=note)
    out = _svc(call, request, user, f"/clients/{client_id}")
    if out is not None:
        return out
    return _redirect(f"已下发（#{out.push.id}），客户端将在一个轮询周期内生效", "ok", f"/clients/{client_id}", request)


@router.post("/clients/{client_id}/verify")
async def client_verify(request: Request, client_id: int, user: User = Depends(require_operator)):
    form = await _form(request)
    settings = load_settings()

    def call():
        return service.verify_desired(settings, user.username, client_id)
    ver = _svc(call, request, user, f"/clients/{client_id}")
    if ver is not None and not hasattr(ver, "ok"):
        return ver
    if ver.ok:
        flash_set(request, f"校验通过：{ver.output}", "ok")
    else:
        flash_set(request, f"校验失败：{ver.output}", "error")
    return RedirectResponse(f"/clients/{client_id}", status_code=303)


@router.post("/clients/{client_id}/rollback")
async def client_rollback(request: Request, client_id: int, user: User = Depends(require_operator)):
    form = await _form(request)
    settings = load_settings()
    snapshot_id = int(form.get("snapshot_id", 0) or 0)
    note = str(form.get("note", ""))

    def call():
        return service.rollback(settings, user.username, client_id, snapshot_id, note)
    out = _svc(call, request, user, f"/clients/{client_id}")
    if out is not None:
        return out
    return _redirect(f"已回滚到快照 #{snapshot_id}，等待客户端拉取", "ok", f"/clients/{client_id}", request)


@router.post("/clients/{client_id}/token")
async def client_token_rotate(request: Request, client_id: int, user: User = Depends(require_operator)):
    form = await _form(request)

    def call():
        return service.client_rotate_token(user.username, client_id)
    token = _svc(call, request, user, f"/clients/{client_id}")
    if token is not None and not isinstance(token, str):
        return token
    settings = load_settings()
    base = settings.external_url or str(request.base_url).rstrip("/")
    cmd = f"curl -fsSL {base}/install.sh | bash -s -- --console {base} --token {token}"
    return RedirectResponse(f"/clients/{client_id}/created?token={quote(token)}", status_code=303)


# ====================================================================== tunnels
@router.get("/clients/{client_id}/tunnels/new", response_class=HTMLResponse)
def tunnel_new_page(request: Request, client_id: int, user: User = Depends(require_page_user)):
    settings = load_settings()
    view = service.client_view(settings, client_id)
    return _render(request, user, "tunnels/form.html", view=view, tunnel=None, proxy_types=PROXY_TYPES,
                   visitor_types=VISITOR_TYPES, error="", active="clients")


@router.post("/clients/{client_id}/tunnels/new")
async def tunnel_new_submit(request: Request, client_id: int, user: User = Depends(require_operator)):
    form = await _form(request)
    fields = _tunnel_form_fields(form)
    settings = load_settings()
    view = service.client_view(settings, client_id)

    def call():
        return service.tunnel_create(user.username, client_id, **fields)
    try:
        service.tunnel_create(user.username, client_id, **fields)
    except ServiceError as e:
        detail = f"（{e.detail}）" if e.detail else ""
        return _render(request, user, "tunnels/form.html", view=view, tunnel=None, proxy_types=PROXY_TYPES,
                       visitor_types=VISITOR_TYPES, error=e.message + detail, form_data=dict(form), active="clients")
    return _redirect("隧道已创建；记得下发使其生效", "ok", f"/clients/{client_id}", request)


@router.get("/tunnels/{tunnel_id}/edit", response_class=HTMLResponse)
def tunnel_edit_page(request: Request, tunnel_id: int, user: User = Depends(require_page_user)):
    settings = load_settings()
    tunnel = service.tunnel_get(tunnel_id)
    view = service.client_view(settings, tunnel.client_id)
    return _render(request, user, "tunnels/form.html", view=view, tunnel=tunnel, proxy_types=PROXY_TYPES,
                   visitor_types=VISITOR_TYPES, error="", active="clients")


@router.post("/tunnels/{tunnel_id}/edit")
async def tunnel_edit_submit(request: Request, tunnel_id: int, user: User = Depends(require_operator)):
    form = await _form(request)
    fields = _tunnel_form_fields(form)
    settings = load_settings()
    tunnel = service.tunnel_get(tunnel_id)
    view = service.client_view(settings, tunnel.client_id)

    def call():
        return service.tunnel_update(user.username, tunnel_id, **fields)
    try:
        service.tunnel_update(user.username, tunnel_id, **fields)
    except ServiceError as e:
        detail = f"（{e.detail}）" if e.detail else ""
        return _render(request, user, "tunnels/form.html", view=view, tunnel=tunnel, proxy_types=PROXY_TYPES,
                       visitor_types=VISITOR_TYPES, error=e.message + detail, form_data=dict(form), active="clients")
    return _redirect("隧道已更新；记得下发使其生效", "ok", f"/clients/{tunnel.client_id}", request)


def _tunnel_form_fields(form) -> dict:
    return dict(
        kind=str(form.get("kind", "proxy")), name=str(form.get("name", "")).strip(), type=str(form.get("type", "tcp")),
        local_ip=str(form.get("local_ip", "") or "127.0.0.1"), local_port=str(form.get("local_port", "") or ""),
        remote_port=str(form.get("remote_port", "") or ""), custom_domains=str(form.get("custom_domains", "") or ""),
        subdomain=str(form.get("subdomain", "") or ""), secret_key=str(form.get("secret_key", "") or ""),
        server_name=str(form.get("server_name", "") or ""), bind_addr=str(form.get("bind_addr", "") or "127.0.0.1"),
        bind_port=str(form.get("bind_port", "") or ""), enabled=str(form.get("enabled", "")) in ("1", "true", "on", "yes"),
        extra_json=str(form.get("extra_json", "") or "{}"), notes=str(form.get("notes", "") or ""),
    )


@router.post("/clients/{client_id}/tunnels/{tunnel_id}/delete")
async def tunnel_delete(request: Request, client_id: int, tunnel_id: int, user: User = Depends(require_operator)):
    form = await _form(request)
    if not str(form.get("note", "")).strip():
        return _redirect("请填写操作原因后再执行删除", "error", f"/clients/{client_id}", request)

    def call():
        return service.tunnel_delete(user.username, tunnel_id)
    return _svc(call, request, user, f"/clients/{client_id}") or _redirect("隧道已删除；下发后客户端将移除该代理", "ok", f"/clients/{client_id}", request)


@router.post("/clients/{client_id}/tunnels/{tunnel_id}/toggle")
async def tunnel_toggle(request: Request, client_id: int, tunnel_id: int, user: User = Depends(require_operator)):
    form = await _form(request)
    enable = str(form.get("enable", "")) in ("1", "true", "yes", "on")

    def call():
        return service.tunnel_set_enabled(user.username, tunnel_id, enable)
    return _svc(call, request, user, f"/clients/{client_id}") or _redirect(
        ("隧道已启用；下发后生效" if enable else "隧道已停用；下发后生效"), "ok", f"/clients/{client_id}", request)


# ====================================================================== changes
@router.get("/changes", response_class=HTMLResponse)
def changes_list(request: Request, user: User = Depends(require_page_user)):
    pushes = service.push_list(limit=100)
    client_map = {c.id: c for c in service.client_list()}
    return _render(request, user, "changes/list.html", pushes=pushes, client_map=client_map, active="changes")


@router.get("/changes/{push_id}", response_class=HTMLResponse)
def changes_detail(request: Request, push_id: int, user: User = Depends(require_page_user)):
    push = service.push_get(push_id)
    snap = service.snapshot_get(push.snapshot_id) if push.snapshot_id else None
    prev = service.previous_snapshot(snap) if snap else None
    diff_rows = []
    if snap:
        a_text = prev.config_text if prev else ""
        diff = difflib.unified_diff(
            (prev.config_text if prev else "").splitlines(), snap.config_text.splitlines(),
            fromfile=f"上一版本 #{prev.id}" if prev else "（首次下发）", tofile=f"本次 #{snap.id}", lineterm="",
        )
        for line in list(diff)[2:]:
            tag = line[:1] if line[:1] in ("+", "-") else " "
            diff_rows.append({"tag": tag, "text": line})
    ack = None
    if push.status != "failed":
        for a in service.acks_for(push.client_id, limit=10):
            if a.push_id == push.id:
                ack = a
                break
    client = service.client_get(push.client_id)
    return _render(request, user, "changes/detail.html", push=push, snap=snap, prev=prev, diff_rows=diff_rows,
                   ack=ack, client=client, active="changes")


# ====================================================================== snapshots
@router.get("/snapshots", response_class=HTMLResponse)
def snapshots_list(request: Request, user: User = Depends(require_page_user)):
    snaps = service.snapshot_list(limit=200)
    client_map = {c.id: c for c in service.client_list()}
    return _render(request, user, "snapshots/list.html", snaps=snaps, client_map=client_map, active="snapshots")


@router.get("/snapshots/{snapshot_id}", response_class=HTMLResponse)
def snapshots_detail(request: Request, snapshot_id: int, user: User = Depends(require_page_user)):
    snap = service.snapshot_get(snapshot_id)
    client = service.client_get(snap.client_id)
    return _render(request, user, "snapshots/detail.html", snap=snap, client=client, active="snapshots")


# ====================================================================== audit
@router.get("/audit", response_class=HTMLResponse)
def audit_page(request: Request, user: User = Depends(require_page_user), actor: str = "", action: str = "", q: str = ""):
    rows = service.audit_list(actor=actor, action=action, q=q, limit=300)
    return _render(request, user, "audit.html", rows=rows, actors=service.audit_actors(),
                   actions=service.audit_actions(), f_actor=actor, f_action=action, f_q=q, active="audit")


# ====================================================================== frps instances
@router.get("/frps", response_class=HTMLResponse)
def frps_page(request: Request, user: User = Depends(require_page_user)):
    return _render(request, user, "frps.html", rows=service.frps_list(), active="frps", error="")


@router.post("/frps")
async def frps_submit(request: Request, user: User = Depends(require_admin)):
    form = await _form(request)
    fid = str(form.get("id", "")).strip()

    def call():
        if fid:
            return service.frps_update(user.username, int(fid), name=str(form.get("name", "")).strip() or None,
                                       addr=str(form.get("addr", "")).strip() or None,
                                       port=int(form.get("port", 7000) or 7000),
                                       token=str(form.get("token", "")), notes=str(form.get("notes", "")))
        return service.frps_create(user.username, name=str(form.get("name", "")).strip(), addr=str(form.get("addr", "")).strip(),
                                   port=int(form.get("port", 7000) or 7000), token=str(form.get("token", "")), notes=str(form.get("notes", "")))
    return _svc(call, request, user, "/frps") or _redirect("frps 已保存", "ok", "/frps", request)


@router.post("/frps/{frps_id}/delete")
async def frps_delete_submit(request: Request, frps_id: int, user: User = Depends(require_admin)):
    form = await _form(request)
    if not str(form.get("note", "")).strip():
        return _redirect("请填写操作原因后再执行删除", "error", "/frps", request)

    def call():
        return service.frps_delete(user.username, frps_id)
    return _svc(call, request, user, "/frps") or _redirect("frps 已删除", "ok", "/frps", request)


# ====================================================================== users
@router.get("/users", response_class=HTMLResponse)
def users_page(request: Request, user: User = Depends(require_admin)):
    return _render(request, user, "users.html", rows=service.user_list(), error="", active="users")


@router.post("/users")
async def users_submit(request: Request, user: User = Depends(require_admin)):
    form = await _form(request)

    def call():
        return service.user_create(user.username, str(form.get("username", "")).strip(),
                                   str(form.get("password", "")), str(form.get("role", "viewer")))
    return _svc(call, request, user, "/users") or _redirect("用户已创建", "ok", "/users", request)


@router.post("/users/{user_id}/update")
async def users_update(request: Request, user_id: int, user: User = Depends(require_admin)):
    form = await _form(request)
    role = str(form.get("role", ""))
    disabled = str(form.get("disabled", "")) in ("1", "true")

    def call():
        return service.user_update(user.username, user_id, role=role or None, disabled=disabled)
    return _svc(call, request, user, "/users") or _redirect("用户已更新", "ok", "/users", request)


@router.post("/users/{user_id}/password")
async def users_password(request: Request, user_id: int, user: User = Depends(require_admin)):
    form = await _form(request)
    holder: list[str] = []
    try:
        holder.append(service.user_set_password(user.username, user_id, str(form.get("password", "")), must_change=True))
    except service.ServiceError as e:
        flash_set(request, f"{e}", "error")
        return RedirectResponse("/users", status_code=303)
    return _redirect(f"密码已重置，新初始密码（只显示一次）：{holder[0]}", "warn", "/users", request)


@router.post("/users/{user_id}/delete")
async def users_delete(request: Request, user_id: int, user: User = Depends(require_admin)):
    form = await _form(request)
    if not str(form.get("note", "")).strip():
        return _redirect("请填写操作原因后再执行删除", "error", "/users", request)

    def call():
        return service.user_delete(user.username, user_id)
    return _svc(call, request, user, "/users") or _redirect("用户已删除", "ok", "/users", request)


# ====================================================================== install script
@router.get("/install.sh", response_class=PlainTextResponse)
def install_sh():
    path = DEPLOY_DIR / "install-client.sh"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="install script not packaged")
    return PlainTextResponse(path.read_text(encoding="utf-8"), media_type="text/x-shellscript; charset=utf-8")


# ------------------------------------------------------------------ helpers
_OS_ARCHS = ["linux_amd64", "linux_arm64", "linux_arm", "linux_arm_hf", "linux_riscv64", "linux_loong64",
             "darwin_amd64", "darwin_arm64", "windows_amd64", "windows_arm64"]


def service_installed_versions():
    from ..app import frpbin

    settings = load_settings()
    try:
        return list(frpbin.installed_versions(settings))
    except Exception:
        return []


