"""HTML pages — the primary operator interface (G7). All logic lives in
app.service; these handlers only shape forms and redirects (PRG everywhere).
"""
from __future__ import annotations

import difflib
import json
from pathlib import Path


from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from .. import __version__
from ..app import auth, service
from ..app.auth import COOKIE_NAME
from ..app.models import User, utcnow
from ..app.render import PROXY_TYPES, VISITOR_TYPES
from ..app.service import ServiceError
from ..app.typedocs import COMMON_NOTES, ordered as _typedocs_ordered
from ..settings import load_settings
from .deps import (
    base_context,
    check_csrf,
    client_ip,
    flash_set,
    get_user,
    require_operator,
    require_page_user,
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
    """Run a service call; on ServiceError flash the message and go back.

    Returns None on success — callers must redirect themselves. Never return the
    service result from here: ORM rows are truthy and would be JSON-serialized
    (leaking admin_password / token_hash) if a handler returned them as-is.
    """
    try:
        call()
        return None
    except ServiceError as e:
        detail = f"（{e.detail}）" if e.detail else ""
        return _redirect(f"{e.message}{detail}", "error", back, request)


def _svc_value(call, request: Request, user: User, back: str):
    """Like _svc but returns the service's plain value (str / outcome object) on success."""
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
def login_page(request: Request, user: User | None = Depends(get_user), expired: int = 0):
    if user is not None:
        return RedirectResponse("/", status_code=303)
    return _render(request, None, "login.html", error="", expired=bool(expired), active="login")


_THROTTLE = auth.LoginThrottle()


@router.post("/login")
async def login_submit(request: Request):
    import time

    settings = load_settings()
    ip = client_ip(request)
    wait = _THROTTLE.retry_after(ip)
    if wait > 0:
        auth.audit("login_throttled", ip=ip, retry_after=int(wait))
        return HTMLResponse(
            _render(request, None, "login.html", error=f"登录尝试过于频繁，请 {int(wait) + 1} 秒后重试", active="login").body,
            status_code=429, headers={"Retry-After": str(int(wait) + 1)},
        )
    form = await request.form()
    username = str(form.get("username", "")).strip()[:64]
    password = str(form.get("password", ""))[:1024]
    time.sleep(_THROTTLE.delay())  # global slowdown; never blocks the account itself
    from sqlalchemy import select

    from ..app.db import db_session

    with db_session() as s, s.begin():
        row = s.scalar(select(User).where(User.username == username))
        if row is None:
            auth.verify_password(password, auth.dummy_hash())  # same cost as a real check (no timing oracle)
            ok = False
        else:
            ok = not row.disabled and auth.verify_password(password, row.password_hash)
        if not ok:
            auth.audit("login_failed", username=username, ip=ip)
            blocked = _THROTTLE.record_failure(ip, settings.login_max_failures, settings.login_lock_seconds)
            msg = "用户名或密码错误" + (f"；该 IP 已被暂停登录 {settings.login_lock_seconds // 60} 分钟" if blocked else "")
            return _render(request, None, "login.html", error=msg, active="login")
        _THROTTLE.reset()
        if auth.password_needs_rehash(row.password_hash):
            row.password_hash = auth.hash_password(password)
        token, _csrf = auth.create_session(s, row.id, ip, request.headers.get("user-agent", ""), settings.session_idle_minutes)
        must_change = bool(row.must_change_pwd)
        auth.audit("login_ok", username=username, ip=ip)
    resp = RedirectResponse("/settings" if must_change else "/", status_code=303)
    resp.set_cookie(
        COOKIE_NAME, token, httponly=True, samesite="lax",
        secure=settings.secure_cookie_effective, max_age=settings.session_idle_minutes * 60,
    )
    return resp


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


# ====================================================================== settings
def _public_addr_source(frps, settings) -> str:
    """Human explanation of how the effective public host was chosen (settings page)."""
    if settings.frps_public_addr:
        return "（来自环境变量 FRP_CONSOLE_PUBLIC_ADDR）"
    if frps.public_addr:
        return "（此处手动配置）"
    if service._is_public_host(frps.addr):
        return "（取自 frps 连接地址）"
    if service.detect_public_ip():
        return "（自动探测的本机公网出口 IP，可在下方固定下来）"
    return "（未配置且探测不到：留空时显示 frps 连接地址）"


def _settings_ctx(request, user, error: str = "") -> dict:
    settings = load_settings()
    frps = service.single_frps(settings)
    return dict(error=error, keys=service.apikey_list(), frps=frps, active="settings",
                console_url=settings.external_url, tls=settings.is_tls,
                pub_host=service.resolve_public_host(frps, settings), pub_source=_public_addr_source(frps, settings),
                env_public_addr=settings.frps_public_addr, must_change=bool(user.must_change_pwd))


@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, user: User = Depends(require_page_user)):
    return _render(request, user, "settings.html", **_settings_ctx(request, user))


@router.get("/me/password", response_class=HTMLResponse)
def my_password_redirect(request: Request, user: User = Depends(require_page_user)):
    # Old entry point kept as a redirect so bookmarks keep working.
    return RedirectResponse("/settings", status_code=303)


def _settings_error(request, user, msg):
    return _render(request, user, "settings.html", **_settings_ctx(request, user, error=msg))


@router.post("/settings/password")
async def settings_password_submit(request: Request, user: User = Depends(require_page_user)):
    form = await _form(request)
    p0 = str(form.get("current_password", ""))
    p1, p2 = str(form.get("password1", "")), str(form.get("password2", ""))
    if len(p1) < 8:
        return _settings_error(request, user, "新密码至少 8 位")
    if p1 != p2:
        return _settings_error(request, user, "两次输入的新密码不一致")
    if p1 == p0:
        return _settings_error(request, user, "新密码不能与当前密码相同")
    try:
        service.user_set_password(user.username, user.id, p1, current_password=p0,
                                  keep_session_token=request.cookies.get(COOKIE_NAME))
    except ServiceError as e:
        return _settings_error(request, user, e.message)
    flash_set(request, "密码已更新；其他已登录会话已全部退出", "ok")
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/server")
async def settings_server_submit(request: Request, user: User = Depends(require_page_user)):
    """Public address of the frps server (IP or domain) + vhost ports, used for copyable tunnel endpoints."""
    form = await _form(request)

    def to_int(name: str) -> int | None:
        v = str(form.get(name, "") or "").strip()
        if not v:
            return 0
        if not v.isdigit() or not (0 < int(v) < 65536):
            raise ServiceError(f"{name} 必须是 1~65535 的端口")
        return int(v)

    try:
        service.frps_update(user.username, service.single_frps(load_settings()).id,
                            public_addr=str(form.get("public_addr", "")),
                            vhost_http_port=to_int("vhost_http_port"), vhost_https_port=to_int("vhost_https_port"))
    except ServiceError as e:
        flash_set(request, e.message, "error")
    else:
        flash_set(request, "服务端公网地址已保存（「远端地址」列立即按新地址显示）", "ok")
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/apikeys")
async def settings_apikey_create(request: Request, user: User = Depends(require_page_user)):
    await check_csrf(request)
    form = await _form(request)
    name = str(form.get("name", "")).strip()
    if not name:
        flash_set(request, "请给 API Key 起个名字", "error")
        return RedirectResponse("/settings", status_code=303)
    row, key = service.apikey_create(user.username, name, user_id=user.id)
    # Plaintext is rendered exactly once on the PRG landing page, never stored.
    flash_set(request, f"{key}|{row.name}", "apikey")
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/apikeys/{key_id}/delete")
async def settings_apikey_delete(request: Request, key_id: int, user: User = Depends(require_page_user)):
    await check_csrf(request)
    try:
        service.apikey_delete(user.username, key_id)
    except ServiceError as e:
        flash_set(request, e.message, "error")
    else:
        flash_set(request, "API Key 已删除", "ok")
    return RedirectResponse("/settings", status_code=303)


# ====================================================================== dashboard
@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, user: User = Depends(require_page_user)):
    settings = load_settings()
    views = service.all_client_views(settings)
    counts = service.state_counts(settings)
    return _render(
        request, user, "dashboard.html",
        views=views, counts=counts, active="dashboard",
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
    return _render(request, user, "clients/list.html", views=views, grps=grps,
                   f_state=state, f_grp=grp, active="clients")


@router.get("/clients/new", response_class=HTMLResponse)
def client_new_page(request: Request, user: User = Depends(require_page_user)):
    settings = load_settings()
    frps = service.single_frps(settings)
    versions = sorted(service_installed_versions(), reverse=True)
    return _render(request, user, "clients/form.html", client=None, frps=frps,
                   versions=versions, os_archs=_OS_ARCHS, error="", active="clients")


@router.post("/clients/new")
async def client_new_submit(request: Request, user: User = Depends(require_operator)):
    form = await _form(request)
    settings = load_settings()
    try:
        row, token = service.client_create(
            user.username,
            name=str(form.get("name", "")),
            frps_id=int(form.get("frps_id", 0) or 0) or service.single_frps(settings).id,
            grp=str(form.get("grp", "default")), frp_version=str(form.get("frp_version", "")),
            os_arch=str(form.get("os_arch", "linux_amd64")), admin_port=int(form.get("admin_port", 7400) or 7400),
            admin_user=str(form.get("admin_user", "frpadmin")), extra_json=str(form.get("extra_json", "{}") or "{}"),
            notes=str(form.get("notes", "")),
        )
    except ServiceError as e:
        detail = f"（{e.detail}）" if e.detail else ""
        return _render(request, user, "clients/form.html", client=None, frps=service.single_frps(settings),
                       versions=sorted(service_installed_versions(), reverse=True), os_archs=_OS_ARCHS,
                       error=e.message + detail, form_data=dict(form), active="clients")
    # The pull token is a long-lived credential: it travels in the one-shot flash (session row), never in a URL
    # where it would land in access logs, browser history and Referer headers.
    flash_set(request, f"{token}|{row.id}", "token")
    return RedirectResponse(f"/clients/{row.id}/created", status_code=303)


@router.get("/clients/{client_id}/created", response_class=HTMLResponse)
def client_created(request: Request, client_id: int, user: User = Depends(require_operator)):
    settings = load_settings()
    view = service.client_view(settings, client_id)
    frps = view.frps
    base = service.console_base(settings, request)
    token = ""
    from .deps import flash_pop

    popped = flash_pop(request)
    if popped and popped[1] == "token" and popped[0].endswith(f"|{client_id}"):
        token = popped[0].rsplit("|", 1)[0]
    install_cmd = f"curl -fsSL {base}/install.sh | bash -s -- --console {base} --token {token}" if token else ""
    return _render(request, user, "clients/created.html", view=view, frps=frps, token=token,
                   install_cmd=install_cmd, active="clients", tls=settings.is_tls)


@router.get("/clients/{client_id}", response_class=HTMLResponse)
def client_detail(request: Request, client_id: int, user: User = Depends(require_page_user)):
    settings = load_settings()
    view = service.client_view(settings, client_id)
    pushes = service.push_list(client_id, limit=10)
    acks = service.acks_for(client_id, limit=3)  # panel.html includes acks on first render too
    endpoints = {t.id: service.tunnel_endpoint(view.frps, t, settings) for t in view.tunnels}
    return _render(request, user, "clients/detail.html", view=view, v=view, pushes=pushes, acks=acks, endpoints=endpoints,
                   active="clients")


@router.get("/clients/{client_id}/panel", response_class=HTMLResponse)
def client_panel(request: Request, client_id: int, user: User = Depends(require_page_user)):
    """Polled fragment: status + latest reports only."""
    settings = load_settings()
    view = service.client_view(settings, client_id)
    acks = service.acks_for(client_id, limit=3)
    pushes = service.push_list(client_id, limit=5)
    return templates.TemplateResponse(
        request, "clients/panel.html", base_context(request, user, v=view, acks=acks, pushes=pushes)
    )


@router.get("/clients/{client_id}/edit", response_class=HTMLResponse)
def client_edit_page(request: Request, client_id: int, user: User = Depends(require_page_user)):
    settings = load_settings()
    view = service.client_view(settings, client_id)
    return _render(request, user, "clients/form.html", client=view.client, frps=service.single_frps(settings),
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
    err = _svc(call, request, user, f"/clients/{client_id}/edit")
    return err if err is not None else _redirect("客户端已更新；若改动影响配置，请下发使其生效", "ok", f"/clients/{client_id}", request)


@router.post("/clients/{client_id}/delete")
async def client_delete_submit(request: Request, client_id: int, user: User = Depends(require_operator)):
    form = await _form(request)
    name = service.client_get(client_id).name
    if not str(form.get("note", "")).strip():
        return _redirect("请填写操作原因后再执行删除", "error", f"/clients/{client_id}", request)

    def call():
        return service.client_delete(user.username, client_id)
    err = _svc(call, request, user, f"/clients/{client_id}")
    return err if err is not None else _redirect(f"客户端 {name} 已删除", "ok", "/clients", request)


@router.post("/clients/{client_id}/push")
async def client_push(request: Request, client_id: int, user: User = Depends(require_operator)):
    form = await _form(request)
    settings = load_settings()
    note = str(form.get("note", ""))

    def call():
        return service.push_publish(settings, user.username, client_id, note=note)
    out = _svc_value(call, request, user, f"/clients/{client_id}")
    if not isinstance(out, service.PushOutcome):
        return out
    return _redirect(f"已下发（#{out.push.id}），客户端将在一个轮询周期内生效", "ok", f"/clients/{client_id}", request)


@router.post("/clients/{client_id}/verify")
async def client_verify(request: Request, client_id: int, user: User = Depends(require_operator)):
    form = await _form(request)
    settings = load_settings()

    def call():
        return service.verify_desired(settings, user.username, client_id)
    ver = _svc_value(call, request, user, f"/clients/{client_id}")
    if not hasattr(ver, "ok"):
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
    out = _svc_value(call, request, user, f"/clients/{client_id}")
    if not isinstance(out, service.PushOutcome):
        return out
    return _redirect(f"已回滚到快照 #{snapshot_id}，等待客户端拉取", "ok", f"/clients/{client_id}", request)


@router.post("/clients/{client_id}/token")
async def client_token_rotate(request: Request, client_id: int, user: User = Depends(require_operator)):
    form = await _form(request)

    def call():
        return service.client_rotate_token(user.username, client_id)
    token = _svc_value(call, request, user, f"/clients/{client_id}")
    if not isinstance(token, str):
        return token
    flash_set(request, f"{token}|{client_id}", "token")
    return RedirectResponse(f"/clients/{client_id}/created", status_code=303)


# ====================================================================== tunnels
@router.get("/clients/{client_id}/tunnels/new", response_class=HTMLResponse)
def tunnel_new_page(request: Request, client_id: int, user: User = Depends(require_page_user)):
    settings = load_settings()
    view = service.client_view(settings, client_id)
    return _render(request, user, "tunnels/form.html", view=view, tunnel=None, proxy_types=PROXY_TYPES,
                   visitor_types=VISITOR_TYPES, typedocs=_typedocs_ordered(), common_notes=COMMON_NOTES, error="", active="clients")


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
                       visitor_types=VISITOR_TYPES, typedocs=_typedocs_ordered(), common_notes=COMMON_NOTES,
                   error=e.message + detail, form_data=dict(form), active="clients")
    return _redirect("隧道已创建；记得下发使其生效", "ok", f"/clients/{client_id}", request)


@router.get("/tunnels/{tunnel_id}/edit", response_class=HTMLResponse)
def tunnel_edit_page(request: Request, tunnel_id: int, user: User = Depends(require_page_user)):
    settings = load_settings()
    tunnel = service.tunnel_get(tunnel_id)
    view = service.client_view(settings, tunnel.client_id)
    return _render(request, user, "tunnels/form.html", view=view, tunnel=tunnel, proxy_types=PROXY_TYPES,
                   visitor_types=VISITOR_TYPES, typedocs=_typedocs_ordered(), common_notes=COMMON_NOTES, error="", active="clients")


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
                       visitor_types=VISITOR_TYPES, typedocs=_typedocs_ordered(), common_notes=COMMON_NOTES,
                   error=e.message + detail, form_data=dict(form), active="clients")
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
    err = _svc(call, request, user, f"/clients/{client_id}")
    return err if err is not None else _redirect("隧道已删除；下发后客户端将移除该代理", "ok", f"/clients/{client_id}", request)


@router.post("/clients/{client_id}/tunnels/{tunnel_id}/toggle")
async def tunnel_toggle(request: Request, client_id: int, tunnel_id: int, user: User = Depends(require_operator)):
    form = await _form(request)
    enable = str(form.get("enable", "")) in ("1", "true", "yes", "on")

    def call():
        return service.tunnel_set_enabled(user.username, tunnel_id, enable)
    err = _svc(call, request, user, f"/clients/{client_id}")
    return err if err is not None else _redirect(
        ("隧道已启用；下发后生效" if enable else "隧道已停用；下发后生效"), "ok", f"/clients/{client_id}", request)


# ====================================================================== snapshots
@router.get("/snapshots", response_class=HTMLResponse)
def snapshots_list(request: Request, user: User = Depends(require_page_user), client_id: int = 0):
    snaps = service.snapshot_list(client_id or None, limit=200)
    clients = service.client_list()
    client_map = {c.id: c for c in clients}
    return _render(request, user, "snapshots/list.html", snaps=snaps, clients=clients, client_map=client_map,
                   f_client_id=client_id, active="snapshots")


@router.get("/snapshots/{snapshot_id}", response_class=HTMLResponse)
def snapshots_detail(request: Request, snapshot_id: int, user: User = Depends(require_page_user)):
    snap = service.snapshot_get(snapshot_id)
    client = service.client_get(snap.client_id)
    return _render(request, user, "snapshots/detail.html", snap=snap, client=client, active="snapshots")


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


