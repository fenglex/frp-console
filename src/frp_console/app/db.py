"""Engine / session factory. SQLite in WAL mode; writes are serialised through a
process-level lock because the service is single-process by design."""
from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from .models import SCHEMA_VERSION, Base

_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None
write_lock = threading.RLock()


def get_engine() -> Engine:
    if _engine is None:
        raise RuntimeError("database not initialised; call init_engine() first")
    return _engine


def init_engine(db_path: Path) -> Engine:
    global _engine, _session_factory
    db_path.parent.mkdir(parents=True, exist_ok=True)
    _engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )

    @event.listens_for(_engine, "connect")
    def _pragmas(dbapi_conn, _rec):  # type: ignore[no-untyped-def]
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.close()

    _session_factory = sessionmaker(bind=_engine, expire_on_commit=False)
    try:
        os.chmod(db_path, 0o600)
    except (PermissionError, FileNotFoundError):
        pass
    return _engine


def session_factory() -> sessionmaker[Session]:
    if _session_factory is None:
        raise RuntimeError("database not initialised; call init_engine() first")
    return _session_factory


def init_db() -> None:
    """Create tables and stamp the schema version (migration hook for future versions)."""
    eng = get_engine()
    Base.metadata.create_all(eng)
    with eng.begin() as conn:
        current = conn.execute(text("PRAGMA user_version")).scalar() or 0
        if current == 0:
            conn.execute(text(f"PRAGMA user_version = {SCHEMA_VERSION}"))
        elif current > SCHEMA_VERSION:
            raise RuntimeError(
                f"database schema version {current} is newer than this program supports ({SCHEMA_VERSION})"
            )


@contextmanager
def session_scope():
    """Transactional write scope: commit on success, rollback on any exception."""
    with session_factory()() as s, s.begin():
        yield s


def db_session() -> Session:
    """Plain session for read paths (FastAPI dependency)."""
    return session_factory()()
