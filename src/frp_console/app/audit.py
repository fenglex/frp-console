"""Operation audit. Every write path in service.py ends with a call here."""
from __future__ import annotations

import json
from typing import Any

from .models import Audit

SECRET_KEYS = {"token", "admin_password", "password", "password_hash", "token_hash", "secret_key"}


def strip_secrets(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: ("***" if k in SECRET_KEYS else strip_secrets(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [strip_secrets(v) for v in obj]
    return obj


def record(
    db,
    actor: str,
    action: str,
    object_type: str = "",
    object_id: Any = "",
    before: Any = None,
    after: Any = None,
    snapshot_id: int | None = None,
    result: str = "ok",
    detail: str = "",
) -> Audit:
    row = Audit(
        actor=actor,
        action=action,
        object_type=object_type,
        object_id=str(object_id) if object_id != "" else "",
        before_json=json.dumps(strip_secrets(before), ensure_ascii=False, default=str) if before is not None else "",
        after_json=json.dumps(strip_secrets(after), ensure_ascii=False, default=str) if after is not None else "",
        snapshot_id=snapshot_id,
        result=result,
        detail=detail[:4000],
    )
    db.add(row)
    db.flush()
    return row
