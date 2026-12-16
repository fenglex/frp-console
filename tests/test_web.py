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


@pytest.fixture()
def admin(env):
    from frp_console.app.service import bootstrap

    res = bootstrap(env)
    assert res, "bootstrap should create the first admin"
    return res  # (username, initial_password)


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
    assert username == "admin" and password == "admin"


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
    r = ui.post("/me/password", data={"password1": "x", "password2": "x"})
    assert r.status_code == 403                        # missing token
    # mismatched token
    r = ui.post("/me/password", data={"_csrf": "nope", "password1": "x", "password2": "x"})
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
