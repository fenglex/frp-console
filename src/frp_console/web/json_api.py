"""JSON API for automation and in-page fetch calls. Session-authenticated for
management endpoints; errors are {code, message, detail} with secrets stripped."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import text

from ..app import service
from ..app.models import User
from ..settings import Settings
from .deps import get_settings, get_user, require_admin, require_operator

router = APIRouter(prefix="/api/v1", tags=["api"])


def _err(e: service.ServiceError) -> HTTPException:
    return HTTPException(status_code=e.code, detail={"code": e.code, "message": e.message, "detail": e.detail})


@router.get("/healthz")
def healthz(settings: Settings = Depends(get_settings)):
    """Liveness + quick integrity (no auth: bind 127.0.0.1 or protect via reverse proxy)."""
    ok, detail = True, ""
    try:
        service.client_count()
    except Exception as e:  # noqa: BLE001
        ok, detail = False, str(e)
    if not ok:
        return {"status": "degraded", "detail": detail}
    return {"status": "ok"}


# ------------------------------------------------------------------ clients
class ClientIn(BaseModel):
    name: str
    frps_id: int
    frp_version: str
    grp: str = "default"
    os_arch: str = "linux_amd64"
    admin_port: int = 7400
    admin_user: str = "frpadmin"
    extra_json: str = "{}"
    notes: str = ""


@router.get("/clients")
def api_clients(user: User = Depends(get_user)):
    return [
        {
            "id": c.id, "name": c.name, "frps_id": c.frps_id, "grp": c.grp, "frp_version": c.frp_version,
            "state": c.state, "state_detail": c.state_detail, "last_seen": c.last_seen.isoformat(sep=" ") if c.last_seen else None,
            "tunnels": len(c.tunnels),
        }
        for c in service.client_list()
    ]


@router.post("/clients")
def api_client_create(body: ClientIn, user: User = Depends(require_operator)):
    try:
        row, token = service.client_create(user.username, **body.model_dump())
    except service.ServiceError as e:
        raise _err(e)
    return {"id": row.id, "name": row.name, "token": token, "note": "token 仅此一次展示"}


@router.post("/clients/{client_id}/token")
def api_client_rotate(client_id: int, user: User = Depends(require_operator)):
    try:
        token = service.client_rotate_token(user.username, client_id)
    except service.ServiceError as e:
        raise _err(e)
    return {"token": token, "note": "旧 token 立即失效"}


@router.post("/clients/{client_id}/push")
def api_client_push(client_id: int, request: Request, user: User = Depends(require_operator)):
    form_note = ""
    try:
        body = request.query_params.get("note", "")
        out = service.push_publish(get_settings(), user.username, client_id, note=body)
    except service.ServiceError as e:
        raise _err(e)
    return {
        "push_id": out.push.id, "status": out.push.status, "snapshot_id": out.snapshot.id if out.snapshot else None,
        "sha256": out.push.sha256, "verify": out.verify.output if out.verify else "", "restart_required": out.push.restart_required,
    }


@router.post("/clients/{client_id}/rollback")
def api_client_rollback(client_id: int, request: Request, user: User = Depends(require_operator)):
    snapshot_id = int(request.query_params.get("snapshot", "0") or 0)
    note = request.query_params.get("note", "")
    if not snapshot_id:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "缺少 snapshot 参数"})
    try:
        out = service.rollback(get_settings(), user.username, client_id, snapshot_id, note)
    except service.ServiceError as e:
        raise _err(e)
    return {"push_id": out.push.id, "status": out.push.status, "snapshot_id": out.snapshot.id if out.snapshot else None}


# ------------------------------------------------------------------ tunnels
class TunnelIn(BaseModel):
    client_id: int
    kind: str = "proxy"
    name: str
    type: str
    local_ip: str | None = None
    local_port: int | str | None = None
    remote_port: int | str | None = None
    custom_domains: str | None = None
    subdomain: str | None = None
    secret_key: str | None = None
    server_name: str | None = None
    bind_addr: str | None = None
    bind_port: int | str | None = None
    enabled: bool = True
    extra_json: str | None = None
    notes: str | None = None


@router.get("/tunnels")
def api_tunnels(client_id: int | None = None, user: User = Depends(get_user)):
    return [
        {"id": t.id, "client_id": t.client_id, "kind": t.kind, "name": t.name, "type": t.type, "enabled": t.enabled,
         "local": f"{t.local_ip}:{t.local_port}" if t.kind == "proxy" else f"{t.bind_addr}:{t.bind_port}",
         "remote": t.remote_port or t.server_name, "rev": t.rev}
        for t in service.tunnel_list(client_id)
    ]


@router.post("/tunnels")
def api_tunnel_create(body: TunnelIn, user: User = Depends(require_operator)):
    try:
        row = service.tunnel_create(user.username, body.client_id, **body.model_dump(exclude={"client_id"}))
    except service.ServiceError as e:
        raise _err(e)
    return {"id": row.id, "name": row.name, "client_id": row.client_id, "note": "配置修改后需下发才会生效"}


@router.put("/tunnels/{tunnel_id}")
def api_tunnel_update(tunnel_id: int, body: TunnelIn, user: User = Depends(require_operator)):
    data = body.model_dump(exclude={"client_id"})
    try:
        row = service.tunnel_update(user.username, tunnel_id, **data)
    except service.ServiceError as e:
        raise _err(e)
    return {"id": row.id, "name": row.name, "note": "配置修改后需下发才会生效"}


@router.delete("/tunnels/{tunnel_id}")
def api_tunnel_delete(tunnel_id: int, user: User = Depends(require_operator)):
    try:
        service.tunnel_delete(user.username, tunnel_id)
    except service.ServiceError as e:
        raise _err(e)
    return {"ok": True}


@router.post("/tunnels/{tunnel_id}/enabled")
def api_tunnel_enabled(tunnel_id: int, request: Request, user: User = Depends(require_operator)):
    enabled = request.query_params.get("value", "true").lower() in ("1", "true", "yes")
    try:
        row = service.tunnel_set_enabled(user.username, tunnel_id, enabled)
    except service.ServiceError as e:
        raise _err(e)
    return {"id": row.id, "enabled": row.enabled}


# ------------------------------------------------------------------ render / snapshots / changes
@router.get("/clients/{client_id}/render")
def api_render(client_id: int, user: User = Depends(get_user)):
    try:
        rr = service.render_only(get_settings(), client_id)
    except service.ServiceError as e:
        raise _err(e)
    return {"sha256": rr.sha256, "restart_required": rr.restart_required, "text": rr.text}


@router.get("/snapshots")
def api_snapshots(client_id: int | None = None, user: User = Depends(get_user)):
    return [
        {"id": s.id, "client_id": s.client_id, "rev": s.rev, "sha256": s.sha256[:12], "created_by": s.created_by,
         "created_at": s.created_at.isoformat(sep=" "), "note": s.note, "restart_required": s.restart_required}
        for s in service.snapshot_list(client_id)
    ]


@router.get("/snapshots/{snapshot_id}")
def api_snapshot(snapshot_id: int, user: User = Depends(get_user)):
    s = service.snapshot_get(snapshot_id)
    return {"id": s.id, "client_id": s.client_id, "rev": s.rev, "sha256": s.sha256, "config_text": s.config_text,
            "created_by": s.created_by, "created_at": s.created_at.isoformat(sep=" "), "note": s.note}


@router.get("/changes")
def api_changes(client_id: int | None = None, user: User = Depends(get_user)):
    return [
        {"id": p.id, "client_id": p.client_id, "snapshot_id": p.snapshot_id, "status": p.status,
         "verify_ok": p.verify_ok, "error": p.error, "requested_by": p.requested_by,
         "at": p.at.isoformat(sep=" "), "applied_at": p.applied_at.isoformat(sep=" ") if p.applied_at else None}
        for p in service.push_list(client_id)
    ]


# ------------------------------------------------------------------ frps
class FrpsIn(BaseModel):
    name: str
    addr: str
    port: int = 7000
    token: str = ""
    notes: str = ""


@router.get("/frps")
def api_frps(user: User = Depends(get_user)):
    return [{"id": f.id, "name": f.name, "addr": f.addr, "port": f.port, "notes": f.notes, "clients": len(f.clients)} for f in service.frps_list()]


@router.post("/frps")
def api_frps_create(body: FrpsIn, user: User = Depends(require_admin)):
    try:
        row = service.frps_create(user.username, **body.model_dump())
    except service.ServiceError as e:
        raise _err(e)
    return {"id": row.id, "name": row.name}


@router.get("/metrics")
def api_metrics(user: User = Depends(require_admin)):
    counts = service.state_counts(get_settings())
    clients = service.client_list()
    return {
        "clients_total": len(clients),
        "clients_by_state": counts,
        "tunnels_total": sum(len(c.tunnels) for c in clients),
    }
