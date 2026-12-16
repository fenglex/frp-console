"""Web UI: login flow, forced password change, CSRF, role gates."""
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
    assert username == "admin" and password


def test_bad_login_shows_error(ui, admin):
    r = ui.post("/login", data={"username": "admin", "password": "wrong"})
    assert r.status_code == 200 and "用户名或密码错误" in r.text


def test_login_requires_change_then_allows(ui, admin):
    username, password = admin
    loc = _login(ui, username, password)
    assert loc == "/me/password"                       # forced first-password change
    page = ui.get("/me/password")
    form = {"_csrf": _csrf(page.text), "password1": "Br4ndNew!pass", "password2": "Br4ndNew!pass"}
    r = ui.post("/me/password", data=form, follow_redirects=False)
    assert r.status_code == 303
    assert ui.get("/").status_code == 200              # dashboard reachable now


def test_csrf_required_on_post(ui, admin):
    username, password = admin
    _login(ui, username, password)
    r = ui.post("/me/password", data={"password1": "x", "password2": "x"})
    assert r.status_code == 403                        # missing token
    # mismatched token
    r = ui.post("/me/password", data={"_csrf": "nope", "password1": "x", "password2": "x"})
    assert r.status_code == 403


def test_viewer_role_gates(env, ui, admin):
    from frp_console.app.service import user_create

    username, password = admin
    _login(ui, username, password)
    r = ui.post("/me/password", data={"_csrf": _csrf(ui.get("/me/password").text),
                                      "password1": "Br4ndNew!pass", "password2": "Br4ndNew!pass"},
                follow_redirects=False)
    assert r.status_code == 303
    user_create("admin", "view1", "ViewPassw0rd!", role="viewer")
    # switch to the viewer on the same client jar
    ui.cookies.clear()
    _login(ui, "view1", "ViewPassw0rd!")
    r = ui.post("/me/password", data={"_csrf": _csrf(ui.get("/me/password").text),
                                      "password1": "ViewNewPass1!", "password2": "ViewNewPass1!"},
                follow_redirects=False)
    assert r.status_code == 303
    assert ui.get("/clients").status_code == 200       # read allowed
    assert ui.get("/users").status_code == 403         # admin-only page
    assert ui.post("/users", data={"_csrf": "x"}).status_code == 403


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
