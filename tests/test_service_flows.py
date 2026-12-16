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


def test_password_hashing(env):
    from frp_console.app.auth import hash_password, verify_password

    h = hash_password("SecretPass1!")
    assert verify_password("SecretPass1!", h)
    assert not verify_password("wrong", h)


def test_snapshot_pruning_keeps_recent(setup, monkeypatch):
    """发布只保留最近 snapshot_keep 个快照，旧快照连同文件一起删除。"""
    service, client, token = setup
    from frp_console.settings import load_settings

    s = load_settings()
    monkeypatch.setattr(s, "snapshot_keep", 3)
    for i in range(5):
        service.tunnel_create("tester", client_id=client.id, name=f"t{i}", kind="proxy", type="tcp",
                              local_ip="127.0.0.1", local_port=8100 + i, remote_port=9100 + i)
        service.push_publish(s, "tester", client.id, note=f"rev{i}")
    snaps = service.snapshot_list(client.id)
    assert len(snaps) == 3
    files = sorted((s.snaps_dir / client.name).glob("*.toml"))
    assert {p.stem for p in files} == {f"{x.id:06d}" for x in snaps}


def test_v1_to_v2_migration(env, monkeypatch):
    """v1 旧库升级：加 frps.version、删 audit、只留 admin 且密码重置为 admin。"""
    from sqlalchemy import create_engine, text

    from frp_console.app import db

    db_path = env.db_path
    eng = create_engine(f"sqlite:///{db_path}")
    with eng.begin() as conn:
        # simulate a v1 database: no frps.version, an audit table, two users
        conn.execute(text("DROP TABLE IF EXISTS audit"))
        conn.execute(text("CREATE TABLE audit (id INTEGER PRIMARY KEY)"))
        cols = [r[1] for r in conn.execute(text("PRAGMA table_info(frps)"))]
        if "version" in cols:
            conn.execute(text("ALTER TABLE frps DROP COLUMN version"))  # sqlite >= 3.35
        conn.execute(text("DELETE FROM \"user\""))
        conn.execute(text(
            "INSERT INTO \"user\"(username, password_hash, role, must_change_pwd, disabled, created_at) "
            "VALUES ('admin','oldhash','admin',1,0,'2026-01-01 00:00:00'), "
            "('bob','x','viewer',0,0,'2026-01-01 00:00:00')"
        ))
        conn.execute(text("PRAGMA user_version = 1"))

    db.init_db()  # runs the v1->v2->v3 migrations

    eng2 = create_engine(f"sqlite:///{db_path}")
    with eng2.begin() as conn:
        assert conn.execute(text("PRAGMA user_version")).scalar() == 3
        assert "version" in [r[1] for r in conn.execute(text("PRAGMA table_info(frps)"))]
        tables = [r[0] for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))]
        assert "audit" not in tables
        assert "apikey" in tables
        users = conn.execute(text("SELECT username, role, must_change_pwd FROM \"user\"")).all()
        assert users == [("admin", "admin", 0)]
    from frp_console.app.service import user_authenticate

    assert user_authenticate("admin", "admin") is not None
    assert user_authenticate("bob", "x") is None
