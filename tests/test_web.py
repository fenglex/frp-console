"""Web UI: login flow, CSRF, note-required deletes."""
from __future__ import annotations

import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

CSRF_RE = re.compile(r'name="_csrf" value="([^"]+)"')


def _csrf(html: str) -> str:
    m = CSRF_RE.search(html)
    assert m, "no csrf token in page"
    return m.group(1)


ADMIN_PASS = "admin-pass-123"


@pytest.fixture()
def admin(env):
    """Bootstrap the DB, then finish the forced first-password change through the service layer
    so the other tests can log in with a known password."""
    from sqlalchemy import select

    from frp_console.app import service
    from frp_console.app.models import User

    res = service.bootstrap(env)
    assert res, "bootstrap should create the first admin"
    username, initial = res
    assert initial != "admin" and len(initial) >= 16, initial  # random, never a default
    with service.session_scope() as s:
        uid = s.scalar(select(User.id).where(User.username == username))
    service.user_set_password("test", uid, ADMIN_PASS, current_password=initial)
    return username, ADMIN_PASS


@pytest.fixture()
def ui(env, admin):
    from frp_console.main import create_app

    app = create_app(init_db=False)
    with TestClient(app) as tc:
        yield tc


def _login(ui, username, password):
    r = ui.post("/login", data={"username": username, "password": password}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return r.headers["location"]


def test_bootstrap_creates_admin(env, admin):
    username, password = admin
    assert username == "admin" and password == ADMIN_PASS


def test_first_login_forces_password_change(env):
    """Random initial password + must_change_pwd: the first login can only reach /settings until
    the password is changed (with the current one), after which other sessions are gone."""
    from frp_console.app.service import bootstrap

    username, initial = bootstrap(env)
    from frp_console.main import create_app

    app = create_app(init_db=False)
    with TestClient(app) as tc:
        r = tc.post("/login", data={"username": username, "password": initial}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/settings"
        assert tc.get("/", follow_redirects=False).headers["location"] == "/settings"      # everything else bounces
        assert tc.get("/clients", follow_redirects=False).headers["location"] == "/settings"
        # changing without the current password is refused
        html = tc.get("/settings").text
        r = tc.post("/settings/password", data={"_csrf": _csrf(html), "password1": ADMIN_PASS, "password2": ADMIN_PASS},
                    follow_redirects=False)
        assert r.status_code == 200 and "当前密码" in r.text
        r = tc.post("/settings/password", data={"_csrf": _csrf(html), "current_password": initial,
                                                "password1": ADMIN_PASS, "password2": ADMIN_PASS}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/settings"
        assert tc.get("/").status_code == 200                     # flag cleared
        r = tc.post("/login", data={"username": username, "password": initial}, follow_redirects=False)
        assert r.status_code == 200 and "用户名或密码错误" in r.text  # old password dead


def test_bad_login_shows_error(ui, admin):
    r = ui.post("/login", data={"username": "admin", "password": "wrong"})
    assert r.status_code == 200 and "用户名或密码错误" in r.text


def test_login_lands_on_dashboard(ui, admin):
    username, password = admin
    loc = _login(ui, username, password)
    assert loc == "/"
    assert ui.get("/").status_code == 200


def test_csrf_required_on_post(ui, admin):
    username, password = admin
    _login(ui, username, password)
    r = ui.post("/settings/password", data={"password1": "x", "password2": "x"})
    assert r.status_code == 403                        # missing token
    # mismatched token
    r = ui.post("/settings/password", data={"_csrf": "nope", "password1": "x", "password2": "x"})
    assert r.status_code == 403


def test_tunnel_form_has_type_docs(env, ui, admin):
    """每种 kind/type 组合都在表单页里有配置说明文档。"""
    from frp_console.app import service
    username, password = admin
    _login(ui, username, password)
    frps = service.frps_create(username, name="hw", addr="1.2.3.4", port=7000, token="t")
    c, _ = service.client_create(username, name="node1", frps_id=frps.id, frp_version="0.72.1")
    html = ui.get(f"/clients/{c.id}/tunnels/new").text
    from frp_console.app.typedocs import DOCS, ordered

    assert html.count('data-for="') == len(DOCS) + 1  # +1 for the common-notes block
    for key, doc in ordered():
        assert f'data-for="{key}"' in html, key
        assert doc["summary"][:12] in html, key


def test_frps_version_in_footer_only(env, ui, admin):
    """单 frps：版本显示在页脚，客户端列表不再出现 frps 列，/frps 页面已移除。"""
    from frp_console.app import service
    username, password = admin
    frps = service.single_frps(env)
    service.frps_update(username, frps.id, addr="203.0.113.9", port=443, version="0.72.1")
    _login(ui, username, password)
    html = ui.get("/").text
    assert "frps v0.72.1" in html
    assert ">frps</a>" not in html  # nav entry gone
    assert "<th>frps</th>" not in html
    assert ui.get("/frps").status_code == 404
    # client form shows the single server address, no selection dropdown
    form = ui.get("/clients/new").text
    assert "203.0.113.9:443" in form
    assert 'name="frps_id"' not in form


def test_snapshot_filter_and_detail_has_no_rollback(env, ui, admin):
    from frp_console.app import service
    username, password = admin
    client, _ = service.client_create(username, name="web1", frps_id=service.single_frps(env).id, frp_version="0.72.1")
    _login(ui, username, password)
    detail = ui.get(f"/clients/{client.id}").text
    assert "回滚到历史版本" not in detail
    snaps = ui.get(f"/snapshots?client_id={client.id}").text
    assert "全部客户端" in snaps
    assert f'<option value="{client.id}" selected>' in snaps
    assert ui.get("/snapshots?client_id=999").status_code == 200


def test_anonymous_redirects_to_login(ui):
    r = ui.get("/clients", follow_redirects=False)
    assert r.status_code in (302, 303) and r.headers["location"].startswith("/login")


def test_delete_requires_note(ui, admin):
    """删除类操作必须填写原因：服务端兜底，无 note 一律拒绝。"""
    from frp_console.app import service
    from frp_console.app.service import ServiceError
    username, password = admin
    _login(ui, username, password)
    frps = service.frps_create(username, name="hw", addr="1.2.3.4", port=7000, token="t")
    c, _ = service.client_create(username, name="node1", frps_id=frps.id, frp_version="0.72.1")
    csrf = _csrf(ui.get(f"/clients/{c.id}").text)
    # 无 note → 拒绝且客户端仍在
    r = ui.post(f"/clients/{c.id}/delete", data={"_csrf": csrf}, follow_redirects=True)
    assert "请填写操作原因" in r.text
    assert service.client_get(c.id).name == "node1"
    # 空白 note 同样拒绝
    r = ui.post(f"/clients/{c.id}/delete", data={"_csrf": csrf, "note": "   "}, follow_redirects=True)
    assert "请填写操作原因" in r.text
    # 带 note → 删除成功
    r = ui.post(f"/clients/{c.id}/delete", data={"_csrf": csrf, "note": "测试清理"}, follow_redirects=True)
    assert "已删除" in r.text
    with pytest.raises(ServiceError):
        service.client_get(c.id)


# ====================================================================== PRG: handlers must redirect, never dump ORM rows as JSON
def _csrf_from(ui, path: str) -> str:
    return _csrf(ui.get(path).text)


def _form_of(html: str, action_suffix: str) -> dict:
    """All inputs (name, value) of the first form whose action ends with action_suffix."""
    import html as _html

    start = html.index(f'action="{action_suffix}"') if f'action="{action_suffix}"' in html else html.index(action_suffix)
    chunk = html[html.rfind("<form", 0, start):]
    chunk = chunk[: chunk.find("</form>")]
    out = {}
    for m in re.finditer(r'<input[^>]*name="([^"]+)"[^>]*value="([^"]*)"', chunk):
        out.setdefault(m.group(1), _html.unescape(m.group(2)))
    return out


def test_client_edit_redirects_and_never_leaks_secrets(env, ui, admin):
    """保存客户端后必须 303 回详情页；曾因 `_svc() or redirect` 把 ORM 行当响应体，整行 JSON（含 admin_password / token_hash）打到页面。"""
    from frp_console.app import service
    username, password = admin
    c, _ = service.client_create(username, name="node1", frps_id=service.single_frps(env).id, frp_version="0.72.1")
    service.client_update(username, c.id, admin_password="S3cretPass")
    _login(ui, username, password)
    csrf = _csrf_from(ui, f"/clients/{c.id}/edit")
    r = ui.post(f"/clients/{c.id}/edit", data={
        "_csrf": csrf, "name": "node1", "grp": "default", "frp_version": "0.72.1", "os_arch": "linux_amd64",
        "admin_port": "7400", "admin_user": "frpadmin", "extra_json": "{}", "notes": "edited-by-test",
    }, follow_redirects=False)
    assert r.status_code == 303, r.text
    assert r.headers["location"] == f"/clients/{c.id}"
    assert "token_hash" not in r.text and "admin_password" not in r.text
    assert service.client_get(c.id).notes == "edited-by-test"


def test_tunnel_write_handlers_all_redirect(env, ui, admin):
    """隧道创建/编辑/删除/启停：成功一律 303，且响应体不含 ORM 序列化痕迹。"""
    from frp_console.app import service
    username, password = admin
    c, _ = service.client_create(username, name="node1", frps_id=service.single_frps(env).id, frp_version="0.72.1")
    _login(ui, username, password)

    csrf = _csrf_from(ui, f"/clients/{c.id}/tunnels/new")
    base = {"_csrf": csrf, "kind": "proxy", "type": "tcp", "local_ip": "127.0.0.1", "extra_json": "{}"}
    r = ui.post(f"/clients/{c.id}/tunnels/new", data={**base, "name": "ssh", "local_port": "22", "remote_port": "16022"},
                follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/clients/{c.id}", r.text
    t = service.tunnel_list(c.id)[0]

    csrf = _csrf_from(ui, f"/tunnels/{t.id}/edit")
    r = ui.post(f"/tunnels/{t.id}/edit", data={**base, "name": "ssh", "local_port": "22", "remote_port": "16023"},
                follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/clients/{c.id}", r.text

    csrf = _csrf_from(ui, f"/clients/{c.id}")
    r = ui.post(f"/clients/{c.id}/tunnels/{t.id}/toggle", data={"_csrf": csrf, "enable": "0"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/clients/{c.id}", r.text

    r = ui.post(f"/clients/{c.id}/tunnels/{t.id}/delete", data={"_csrf": csrf, "note": "cleanup"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/clients/{c.id}", r.text
    assert service.tunnel_list(c.id) == []


def test_client_delete_redirects(env, ui, admin):
    from frp_console.app import service
    username, password = admin
    c, _ = service.client_create(username, name="node1", frps_id=service.single_frps(env).id, frp_version="0.72.1")
    _login(ui, username, password)
    csrf = _csrf_from(ui, f"/clients/{c.id}")
    r = ui.post(f"/clients/{c.id}/delete", data={"_csrf": csrf, "note": "cleanup"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/clients", r.text
    with pytest.raises(service.ServiceError):
        service.client_get(c.id)


def test_client_edit_validation_error_rerenders_form(env, ui, admin):
    """ServiceError 仍回到编辑页并提示错误，而不是 500。"""
    from frp_console.app import service
    username, password = admin
    c, _ = service.client_create(username, name="node1", frps_id=service.single_frps(env).id, frp_version="0.72.1")
    other, _ = service.client_create(username, name="node2", frps_id=service.single_frps(env).id, frp_version="0.72.1")
    _login(ui, username, password)
    csrf = _csrf_from(ui, f"/clients/{c.id}/edit")
    r = ui.post(f"/clients/{c.id}/edit", data={
        "name": "node2",  # duplicate name → ServiceError
        "_csrf": csrf, "grp": "default", "frp_version": "0.72.1", "os_arch": "linux_amd64",
        "admin_port": "7400", "admin_user": "frpadmin", "extra_json": "{}",
    }, follow_redirects=True)
    assert r.status_code == 200
    assert "已存在" in r.text


def test_session_expiry_redirects_with_hint_and_no_store(ui, admin):
    """会话过期：页面守卫跳 /login?expired=1（登录页给出提示），HTML 页面 Cache-Control: no-store。"""
    from frp_console.app import db as _db
    from frp_console.app.models import Session as DbSession, utcnow
    username, password = admin
    _login(ui, username, password)
    r = ui.get("/clients")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    # expire the session row directly (simulates idle timeout)
    with _db.db_session() as s, s.begin():
        for row in s.query(DbSession).all():
            row.expires_at = utcnow() - timedelta(minutes=1)
    r = ui.get("/clients", follow_redirects=False)
    assert r.status_code in (302, 303)
    assert r.headers["location"] == "/login?expired=1"
    html = ui.get("/login?expired=1").text
    assert "登录已过期" in html
    # the panel endpoint (polled by JS) answers with the same redirect, never a 200 login page body
    r = ui.get("/clients/1/panel", follow_redirects=False)
    assert r.status_code in (302, 303) and r.headers["location"] == "/login?expired=1"


# ---------------------------------------------------------------- settings / API keys
def _settings_create_key(ui, name: str) -> tuple[str, str]:
    """Create an API key through the UI; returns (key, csrf)."""
    csrf = _csrf(ui.get("/settings").text)
    r = ui.post("/settings/apikeys", data={"_csrf": csrf, "name": name}, follow_redirects=False)
    assert r.status_code == 303, r.text
    assert r.headers["location"] == "/settings"
    # key is revealed exactly once, on the landing page
    page = ui.get("/settings")
    m = re.search(r'id="new-apikey" value="(fpc_[A-Za-z0-9_-]+)"', page.text)
    assert m, "api key should be revealed on the landing page"
    key = m.group(1)
    assert "new-apikey" not in ui.get("/settings").text, "key must be shown only once"
    return key, csrf


def test_settings_page_lists_keys_and_hides_plaintext(ui, admin):
    _login(ui, *admin)
    r = ui.get("/settings")
    assert r.status_code == 200
    assert 'action="/settings/password"' in r.text and 'action="/settings/apikeys"' in r.text
    assert 'href="/me/password"' not in r.text          # moved into settings
    assert 'href="/settings"' in r.text                 # nav entry
    key, csrf = _settings_create_key(ui, "claude")
    r = ui.get("/settings")
    assert "claude" in r.text and key[:10] in r.text and key not in r.text


def test_me_password_redirects_to_settings(ui, admin):
    _login(ui, *admin)
    r = ui.get("/me/password", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings"


def test_password_change_via_settings(ui, admin, env):
    _login(ui, *admin)
    csrf = _csrf(ui.get("/settings").text)
    r = ui.post("/settings/password", data={"_csrf": csrf, "password1": "short", "password2": "short"}, follow_redirects=False)
    assert r.status_code == 200 and "至少 8 位" in r.text
    r = ui.post("/settings/password", data={"_csrf": csrf, "current_password": "wrong-old", "password1": "newpass123",
                                           "password2": "newpass123"}, follow_redirects=False)
    assert r.status_code == 200 and "当前密码不正确" in r.text          # wrong current password
    r = ui.post("/settings/password", data={"_csrf": csrf, "current_password": admin[1], "password1": "newpass123",
                                           "password2": "newpass123"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings"
    assert "密码已更新" in ui.get("/settings").text


def test_api_key_authenticates_json_api(ui, admin, setup):
    _login(ui, *admin)
    key, _ = _settings_create_key(ui, "bot")
    # the key works without a session cookie
    anon = TestClient(ui.app)
    for hdr in ({"Authorization": f"Bearer {key}"}, {"X-API-Key": key}):
        r = anon.get("/api/v1/whoami", headers=hdr)
        assert r.status_code == 200, r.text
        assert r.json() == {"user": "admin", "role": "admin", "auth": "api_key"}
        r = anon.get("/api/v1/clients", headers=hdr)
        assert r.status_code == 200 and any(c["name"] == "node1" for c in r.json())
    # and it can write
    r = anon.post("/api/v1/tunnels", headers={"Authorization": f"Bearer {key}"},
                  json={"client_id": setup[1].id, "name": "web", "type": "tcp", "local_port": 80, "remote_port": 18080})
    assert r.status_code == 200, r.text
    assert anon.delete(f"/api/v1/tunnels/{r.json()['id']}", headers={"X-API-Key": key}).status_code == 200


def test_api_key_rejected_when_invalid_or_revoked(ui, admin):
    _login(ui, *admin)
    anon = TestClient(ui.app)
    r = anon.get("/api/v1/clients", headers={"Authorization": "Bearer fpc_" + "x" * 40})
    assert r.status_code == 401                               # not a 302 to /login
    r = anon.get("/api/v1/clients", headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401
    key, _ = _settings_create_key(ui, "temp")
    assert anon.get("/api/v1/whoami", headers={"X-API-Key": key}).status_code == 200
    # revoke via UI
    page = ui.get("/settings").text
    kid = re.search(r'action="/settings/apikeys/(\d+)/delete"', page).group(1)
    r = ui.post(f"/settings/apikeys/{kid}/delete", data={"_csrf": _csrf(page)}, follow_redirects=False)
    assert r.status_code == 303
    assert anon.get("/api/v1/whoami", headers={"X-API-Key": key}).status_code == 401


def test_api_key_cannot_open_html_pages(ui, admin):
    """A bearer token is a JSON-API credential; it must never drive the browser UI."""
    _login(ui, *admin)
    key, _ = _settings_create_key(ui, "pages")
    anon = TestClient(ui.app)
    r = anon.get("/settings", headers={"Authorization": f"Bearer {key}"}, follow_redirects=False)
    assert r.status_code in (302, 303) and "/login" in r.headers["location"]
    r = anon.get("/", headers={"X-API-Key": key}, follow_redirects=False)
    assert r.status_code in (302, 303) and "/login" in r.headers["location"]


def test_apikey_create_requires_csrf(ui, admin):
    _login(ui, *admin)
    r = ui.post("/settings/apikeys", data={"name": "x"}, follow_redirects=False)
    assert r.status_code == 403
    r = ui.post("/settings/apikeys", data={"_csrf": "bad", "name": "x"}, follow_redirects=False)
    assert r.status_code == 403


def test_json_api_never_redirects(ui, admin):
    """Scripts calling /api/v1/* must get HTTP 401, never a 303 to a login form."""
    _login(ui, *admin)
    anon = TestClient(ui.app)
    for hdrs in ({}, {"Authorization": "Bearer fpc_" + "x" * 40}, {"X-API-Key": "garbage"}):
        r = anon.get("/api/v1/clients", headers=hdrs, follow_redirects=False)
        assert r.status_code == 401, (hdrs, r.status_code, r.headers.get("location"))
        r = anon.post("/api/v1/clients/1/push", headers=hdrs, follow_redirects=False)
        assert r.status_code == 401
    # the browser page guard still redirects
    assert anon.get("/clients", follow_redirects=False).status_code == 303


def test_client_detail_shows_copyable_endpoint(ui, admin, setup):
    """Tunnel table shows the server's public address (no dead copy button); JSON API carries `endpoint`."""
    service, client, _ = setup
    service.frps_update("test", client.frps_id, addr="115.191.2.46", vhost_http_port=8080)
    service.tunnel_create("test", client.id, name="web", type="http", local_ip="127.0.0.1", local_port=80,
                          custom_domains="a.example.com")
    _login(ui, *admin)
    r = ui.get(f"/clients/{client.id}")
    assert r.status_code == 200, r.text
    assert 'id="ep-' in r.text and 'data-copy="#ep-' not in r.text
    assert "115.191.2.46:16022" in r.text and "http://a.example.com:8080" in r.text
    r = ui.get("/api/v1/tunnels")
    assert {t["name"]: t["endpoint"] for t in r.json()} == {"ssh": "115.191.2.46:16022", "web": "http://a.example.com:8080"}



def test_settings_page_single_column_with_server_form_and_password_dialog(ui, admin, env):
    """Settings = vertical stack: frps public address form, account (password change in a <dialog>),
    API keys. The dialog opens by itself after a validation error and on a forced password change."""
    _login(ui, *admin)
    html = ui.get("/settings").text
    assert "two-col" not in html
    assert 'action="/settings/server"' in html and 'name="public_addr"' in html and 'name="vhost_http_port"' in html
    assert '<dialog id="pwd-dialog" class="pwd-dialog" data-dialog>' in html and 'action="/settings/password"' in html
    assert 'data-open-dialog="#pwd-dialog"' in html
    assert "data-open" not in html.split("<dialog")[1].split(">")[0]          # closed by default
    assert "当前公网地址" in html and "badge-drift\">HTTP" in html              # plain http on this install
    r = ui.post("/settings/password", data={"_csrf": _csrf(html), "current_password": "wrong-old", "password1": "new-pass-123",
                                            "password2": "new-pass-123"})
    assert r.status_code == 200 and "当前密码" in r.text
    head = r.text.split("<dialog")[1].split(">")[0]
    assert "data-open" in head and "data-required" not in head                 # error re-opens the dialog, dismissible


def test_panel_shows_only_latest_three_acks(ui, admin):
    """轮询面板的「最近回执」只展示最新 3 条（旧的留在 DB/详情里，不在页面上铺开）。"""
    from frp_console.app import db as _db, service
    from frp_console.app.models import Ack

    username, password = admin
    _login(ui, username, password)
    c, _ = service.client_create(username, name="node1", frps_id=service.single_frps().id, frp_version="0.72.1")
    with _db.db_session() as s, s.begin():
        for i in range(5):
            s.add(Ack(client_id=c.id, applied_hash=f"hash{i}0000000000000000"))
    # both the first full render (detail includes panel.html) and the polled fragment
    for url in (f"/clients/{c.id}", f"/clients/{c.id}/panel"):
        txt = ui.get(url).text
        line = txt.split("最近回执：", 1)[1].split("</div>", 1)[0]
        assert all(f"hash{i}00" in line for i in (2, 3, 4)), url   # newest three
        assert "hash000" not in line and "hash100" not in line, url  # older ones are cut
        assert txt.count("applied=") == 3 and line.count(" · ") == 2, url


def test_session_expiry_in_browser_redirects_to_login(ui, admin):
    """页面内轮询发现 session 过期时，不再停留当前页显示横幅，而是自动跳 /login?expired=1。"""
    js = ui.get("/static/app.js").text
    assert "window.location.replace('/login?expired=1')" in js
    assert "页面内容已停止刷新" not in js and "session-expired-banner" not in js
    assert "session-expired-banner" not in ui.get("/static/app.css").text
    # the login page it lands on explains why
    assert "登录已过期，请重新登录。" in ui.get("/login?expired=1").text
