"""Service flows: publish / rollback / acks / state machine."""
from __future__ import annotations

import json

import pytest

from frp_console.app.service import ServiceError


def _view(settings, client_id):
    from frp_console.app.service import client_view

    return client_view(settings, client_id)


def test_publish_creates_snapshot_push_and_desired(setup):
    service, client, token = setup
    from frp_console.settings import load_settings

    s = load_settings()
    out = service.push_publish(s, "tester", client.id, note="first")
    assert out.push.client_id == client.id
    assert out.push.status == "pending"
    assert out.snapshot.rev == 1
    defs = json.loads(out.snapshot.defs_json)
    assert [d["name"] for d in defs] == ["ssh"]
    assert out.config_text.startswith("# frpc configuration rendered by frp-console")
    # publish marks the desired hash immediately; state goes back to pending
    c = service.client_get(client.id)
    assert c.desired_hash == out.push.sha256
    assert c.state == "pending"
    assert _view(load_settings(), client.id).render.sha256 == out.push.sha256


def test_duplicate_push_refused(setup):
    service, client, _ = setup
    from frp_console.settings import load_settings

    s = load_settings()
    service.push_publish(s, "tester", client.id)
    with pytest.raises(ServiceError, match="无需下发"):
        service.push_publish(s, "tester", client.id)


def test_rollback_restores_definitions_and_publishes(setup):
    service, client, _ = setup
    from frp_console.settings import load_settings

    s = load_settings()
    out1 = service.push_publish(s, "tester", client.id)
    t = service.tunnel_list(client.id)[0]
    service.tunnel_update("tester", t.id, remote_port=16099)
    out2 = service.push_publish(s, "tester", client.id)
    assert out2.snapshot.rev == 2

    rb = service.rollback(s, "tester", client.id, out1.snapshot.id, note="back")
    assert rb.push.sha256 == out1.push.sha256          # same content again
    assert rb.snapshot.rev == 3
    assert service.tunnel_list(client.id)[0].remote_port == 16022


def test_rollback_unknown_snapshot(setup):
    service, client, _ = setup
    from frp_console.settings import load_settings

    with pytest.raises(ServiceError, match="快照"):
        service.rollback(load_settings(), "tester", client.id, 999)


def test_ingest_report_state_machine(setup):
    service, client, token = setup
    from frp_console.settings import load_settings

    s = load_settings()
    out = service.push_publish(s, "tester", client.id)
    h = out.push.sha256

    ok_status = '{"tcp":[{"name":"ssh","type":"tcp","status":"running","remote_addr":"127.0.0.1:16022"}]}'

    def report(**kw):
        base = dict(applied_hash=h, prev_hash="", changed=False, verify_ok=True,
                    reload_ok=True, frpc_running=True, error="", status_json=ok_status,
                    frpc_version="0.72.1", repaired=False)
        base.update(kw)
        service.ingest_report(s, client.id, **base)
        return service.client_get(client.id)

    c = report()
    assert c.state == "ok" and c.applied_hash == h
    assert service.acks_for(client.id)[0].push_id == out.push.id

    # drift: applied differs from desired
    c = report(applied_hash="deadbeef")
    assert c.state == "drift"
    c = report()                                        # next cycle heals
    assert c.state == "ok"

    # frpc down -> failed
    c = report(frpc_running=False)
    assert c.state == "failed"

    # pending until first pull
    c2, _ = service.client_create("tester", name="node2", frps_id=client.frps_id,
                                  frp_version="0.72.1")
    service.ingest_report(s, c2.id, applied_hash="", prev_hash="", changed=False,
                          verify_ok=None, reload_ok=None, frpc_running=True, error="",
                          status_json="", frpc_version="0.72.1", repaired=False)
    assert service.client_get(c2.id).state == "pending"


def test_report_marks_push_applied(setup):
    service, client, _ = setup
    from frp_console.settings import load_settings

    s = load_settings()
    out = service.push_publish(s, "tester", client.id)
    assert out.push.status == "pending"
    ok_status = '{"tcp":[{"name":"ssh","type":"tcp","status":"running"}]}'
    service.ingest_report(s, client.id, applied_hash=out.push.sha256, prev_hash="",
                          changed=True, verify_ok=True, reload_ok=True, frpc_running=True,
                          error="", status_json=ok_status, frpc_version="0.72.1", repaired=False)
    push = service.push_list(client.id)[0]
    assert push.status == "applied" and push.applied_at is not None


def test_offline_detection(env, setup):
    service, client, _ = setup
    from frp_console.settings import load_settings

    s = load_settings()
    assert service.client_view(s, client.id).offline is True   # never reported
    service.ingest_report(s, client.id, applied_hash="", prev_hash="", changed=False,
                          verify_ok=None, reload_ok=None, frpc_running=True, error="",
                          status_json="", frpc_version="0.72.1", repaired=False)
    assert service.client_view(s, client.id).offline is False


def test_tunnel_validation_and_uniqueness(setup):
    service, client, _ = setup
    with pytest.raises(ServiceError):
        service.tunnel_create("t", client.id, name="bad port", type="tcp", kind="proxy",
                              local_ip="127.0.0.1", local_port=22, remote_port=99999)
    with pytest.raises(ServiceError):
        service.tunnel_create("t", client.id, name="ssh", type="tcp", kind="proxy",
                              local_ip="127.0.0.1", local_port=22, remote_port=17000)
    with pytest.raises(ServiceError):
        # remote port collision on another client of the same frps
        c2, _ = service.client_create("t", name="node2", frps_id=client.frps_id,
                                      frp_version="0.72.1")
        service.tunnel_create("t", c2.id, name="ssh", type="tcp", kind="proxy",
                              local_ip="127.0.0.1", local_port=22, remote_port=16022)


def test_client_name_unique_and_token_hint(setup):
    service, client, token = setup
    assert len(token) >= 32
    with pytest.raises(ServiceError, match="已存在"):
        service.client_create("t", name="node1", frps_id=client.frps_id, frp_version="0.72.1")
    assert service.client_get(client.id).token_hint and token not in service.client_get(client.id).token_hint


def test_user_roles_and_password_hashing(env):
    from frp_console.app.service import user_create

    u = user_create("admin", "alice", "SecretPass1!", role="operator")
    assert u.must_change_pwd
    from frp_console.app.auth import verify_password

    assert verify_password("SecretPass1!", u.password_hash)
    assert not verify_password("wrong", u.password_hash)
    with pytest.raises(ServiceError):
        user_create("admin", "bob", "SecretPass1!", role="hacker")
