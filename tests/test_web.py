"""Web UI: login flow, CSRF, note-required deletes."""
from __future__ import annotations

import re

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
