"""Runtime settings, resolved from environment variables.

All paths derive from a single data directory so the service can run as an
unprivileged user (``/var/lib/frp-console`` in the systemd unit) or from a
checkout (``./data``) during development.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_DATA_DIR = "/var/lib/frp-console"


def _env_bool(name: str, default: bool = False) -> bool:
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def default_data_dir() -> Path:
    env = os.environ.get("FRP_CONSOLE_DATA_DIR")
    if env:
        return Path(env).expanduser()
    if Path(DEFAULT_DATA_DIR).is_dir():
        return Path(DEFAULT_DATA_DIR)
    return Path(os.getcwd()) / "data"


@dataclass
class Settings:
    data_dir: Path
    # Public base URL of the console, e.g. http://172.16.1.88:8000. Used to build
    # the client install one-liner shown in the UI. Falls back to request host.
    external_url: str = ""
    # A client is displayed as offline when it has not reported for this long.
    offline_after: int = 90
    session_idle_minutes: int = 30
    secure_cookie: bool = False
    # Optional prefix mirrored in front of https://github.com/ for release downloads.
    github_mirror: str = ""
    github_api: str = "https://api.github.com"
    login_max_failures: int = 5
    login_lock_seconds: int = 600
    # Keep at most this many ack rows per client.
    ack_keep: int = 60
    # Keep at most this many config snapshots per client (rollback history).
    snapshot_keep: int = 10
    # Single frps server (there is exactly one). Seeded into the DB on first
    # use; any non-empty environment value overrides the stored one.
    frps_addr: str = ""
    frps_port: int = 0  # 0 = unset (row/default 7000)
    frps_token: str = ""
    frps_version: str = ""

    @property
    def db_path(self) -> Path:
        return self.data_dir / "console.db"

    @property
    def bin_dir(self) -> Path:
        return self.data_dir / "bin"

    @property
    def archive_dir(self) -> Path:
        return self.bin_dir / "archives"

    @property
    def snaps_dir(self) -> Path:
        return self.data_dir / "snaps"

    @property
    def staging_dir(self) -> Path:
        return self.data_dir / "staging"

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.bin_dir, self.archive_dir, self.snaps_dir, self.staging_dir):
            d.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(d, 0o700)
            except PermissionError:
                pass


def load_settings(data_dir: Path | str | None = None) -> Settings:
    return Settings(
        data_dir=Path(data_dir).expanduser() if data_dir else default_data_dir(),
        external_url=os.environ.get("FRP_CONSOLE_URL", "").rstrip("/"),
        offline_after=_env_int("FRP_CONSOLE_OFFLINE_AFTER", 90),
        session_idle_minutes=_env_int("FRP_CONSOLE_SESSION_IDLE_MINUTES", 30),
        secure_cookie=_env_bool("FRP_CONSOLE_SECURE_COOKIE"),
        github_mirror=os.environ.get("FRP_CONSOLE_GITHUB_MIRROR", "").rstrip("/"),
        github_api=os.environ.get("FRP_CONSOLE_GITHUB_API", "https://api.github.com").rstrip("/"),
        login_max_failures=_env_int("FRP_CONSOLE_LOGIN_MAX_FAILURES", 5),
        login_lock_seconds=_env_int("FRP_CONSOLE_LOGIN_LOCK_SECONDS", 600),
        snapshot_keep=_env_int("FRP_CONSOLE_SNAPSHOT_KEEP", 10),
        frps_addr=os.environ.get("FRP_CONSOLE_FRPS_ADDR", "").strip(),
        frps_port=_env_int("FRP_CONSOLE_FRPS_PORT", 0),
        frps_token=os.environ.get("FRP_CONSOLE_FRPS_TOKEN", "").strip(),
        frps_version=os.environ.get("FRP_CONSOLE_FRPS_VERSION", "").strip(),
    )
