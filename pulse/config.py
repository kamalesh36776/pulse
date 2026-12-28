"""Configuration: environment + ``/data/.env`` handling (stdlib only).

Data layout is unchanged from the original stack so existing installs
carry over untouched::

    BOT_BASE_DIR (/data)   telegram.session, jobs.db, web.json, .env, logs/, smb.cred
    LIBRARY_ROOT (/library) movies/ series/ anime/ 4k/ songs/
"""

from __future__ import annotations

import logging
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

LIBRARY_FOLDERS = ("movies", "series", "anime", "4k", "songs")
FOLDER_COMMANDS = {f"/{name}": name for name in LIBRARY_FOLDERS}

# Keys the panel/bot understand, in the order they are written to .env.
ENV_KEYS = (
    "TG_API_ID", "TG_API_HASH", "TG_PHONE", "TG_CHANNEL_ID", "TG_BOT_TOKEN",
    "JELLYFIN_URL", "JELLYFIN_KEY", "ARIA2_SECRET",
    "TORRENT_ENGINE", "QBIT_URL", "QBIT_USERNAME", "QBIT_PASSWORD",
    "QBIT_LIBRARY_ROOT", "QBIT_DOWNLOADS_ROOT",
    "STALL_TIMEOUT_MINS", "QBIT_UID", "QBIT_GID",
)

DEFAULT_JELLYFIN_URL = "http://192.168.1.38:8096"


def parse_channel_ids(raw: str | None) -> list[int]:
    """Parse ``TG_CHANNEL_ID`` (comma/space/semicolon separated ints)."""
    ids: list[int] = []
    for part in re.split(r"[\s,;]+", raw or ""):
        if part:
            ids.append(int(part))
    return ids


def read_env_file(path: Path) -> dict[str, str]:
    """Read a simple ``KEY=value`` .env file (comments/blank lines skipped)."""
    out: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            out[key.strip()] = value.strip()
    return out


def write_env_file(path: Path, values: dict[str, str]) -> None:
    """Write .env atomically-ish with owner-only permissions."""
    lines = [f"{key}={values.get(key, '')}" for key in ENV_KEYS]
    lines += [f"{k}={v}" for k, v in values.items() if k not in ENV_KEYS]
    tmp = path.with_suffix(".env.tmp")
    tmp.write_text("\n".join(lines) + "\n")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def secure_permissions(data_dir: Path) -> None:
    """chmod 600 the files that hold secrets/sessions, if they exist."""
    for name in ("telegram.session", "telegram.session-journal",
                 ".env", "web.json", "smb.cred"):
        path = data_dir / name
        try:
            if path.exists() and stat.S_IMODE(path.stat().st_mode) != 0o600:
                os.chmod(path, 0o600)
                log.info("Tightened permissions on %s to 600", path.name)
        except OSError as exc:
            log.warning("Could not chmod %s: %s", path, exc)


@dataclass
class Settings:
    """Resolved runtime settings for bot and panel."""

    data_dir: Path = field(default_factory=lambda: Path(os.getenv("BOT_BASE_DIR", "/data")))
    library_root: Path = field(default_factory=lambda: Path(os.getenv("LIBRARY_ROOT", "/library")))
    aria2_host: str = field(default_factory=lambda: os.getenv("ARIA2_HOST", "localhost"))
    aria2_port: int = field(default_factory=lambda: int(os.getenv("ARIA2_PORT", "6800")))
    web_port: int = field(default_factory=lambda: int(os.getenv("WEB_PORT", "8787")))
    max_workers: int = field(default_factory=lambda: int(os.getenv("MAX_WORKERS", "3")))
    max_retries: int = field(default_factory=lambda: int(os.getenv("MAX_RETRIES", "3")))
    min_free_gb: int = field(default_factory=lambda: int(os.getenv("MIN_FREE_GB", "5")))
    ui_secs: float = field(default_factory=lambda: float(os.getenv("UI_SECS", "4")))
    tg_parallel: int = field(default_factory=lambda: max(1, min(8, int(os.getenv("TG_PARALLEL", "4")))))
    default_folder: str = field(default_factory=lambda: os.getenv("LIB_DEFAULT", ""))

    # -- paths ---------------------------------------------------------
    @property
    def env_path(self) -> Path:
        return self.data_dir / ".env"

    @property
    def web_path(self) -> Path:
        return self.data_dir / "web.json"

    @property
    def session_file(self) -> Path:
        return self.data_dir / "telegram.session"

    @property
    def jobs_db(self) -> Path:
        return self.data_dir / "jobs.db"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def bot_log(self) -> Path:
        return self.log_dir / "bot.log"

    # -- env values ----------------------------------------------------
    def env_values(self) -> dict[str, str]:
        """Merged settings: /data/.env wins, process env fills gaps."""
        values = read_env_file(self.env_path)
        for key in ENV_KEYS:
            if not values.get(key) and os.getenv(key):
                values[key] = os.environ[key]
        values.setdefault("JELLYFIN_URL", os.getenv("JELLYFIN_URL", DEFAULT_JELLYFIN_URL))
        values.setdefault("QBIT_URL", os.getenv("QBIT_URL", "http://192.168.1.17:8080"))
        values.setdefault("TORRENT_ENGINE", os.getenv("TORRENT_ENGINE", "aria2"))
        values.setdefault("QBIT_LIBRARY_ROOT", os.getenv("QBIT_LIBRARY_ROOT", "/pulse-library"))
        return values

    def update_env(self, update: dict[str, str | None]) -> dict[str, str]:
        """Merge ``update`` into /data/.env and return the new values."""
        current = self.env_values()
        current.update({k: str(v) for k, v in update.items() if v is not None})
        self.data_dir.mkdir(parents=True, exist_ok=True)
        write_env_file(self.env_path, current)
        return current

    # -- library -------------------------------------------------------
    def folder_path(self, folder: str) -> Path:
        """Absolute path for a library folder name (whitelisted)."""
        if folder not in LIBRARY_FOLDERS:
            raise ValueError(f"Unknown library folder: {folder!r}")
        override = os.getenv(f"LIB_{folder.upper()}")
        return Path(override) if override else self.library_root / folder

    def folder_commands(self) -> dict[str, Path]:
        """Map of ``/movies`` etc. to destination paths."""
        return {cmd: self.folder_path(name) for cmd, name in FOLDER_COMMANDS.items()}

    def initial_folder(self) -> Path:
        """Default download folder (LIB_DEFAULT may be a path or a name)."""
        if self.default_folder:
            if self.default_folder in LIBRARY_FOLDERS:
                return self.folder_path(self.default_folder)
            return Path(self.default_folder)
        return self.folder_path("movies")

    def ensure_dirs(self) -> None:
        """Create data/log/library directories and lock down secret files."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        for name in LIBRARY_FOLDERS:
            try:
                self.folder_path(name).mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                log.warning("Could not create library folder %s: %s", name, exc)
        secure_permissions(self.data_dir)

    # -- bot readiness -------------------------------------------------
    def session_ok(self) -> bool:
        return self.session_file.exists() and self.session_file.stat().st_size > 0

    def configured(self) -> bool:
        """True when the bot has everything it needs to start."""
        env = self.env_values()
        return bool(
            env.get("TG_API_ID") and env.get("TG_API_HASH")
            and env.get("TG_PHONE") and env.get("TG_CHANNEL_ID")
            and self.session_ok()
        )


PANEL_SETTINGS_DEFAULTS = {
    "workers": 3, "speed_limit_kbps": 0,
    "cleanup_complete_secs": 30, "cleanup_transient_secs": 10,
    "tg_parallel": 4,
}


def load_panel_settings(data_dir: Path) -> dict:
    """Panel settings from web.json (validated, defaults filled)."""
    import json
    out = dict(PANEL_SETTINGS_DEFAULTS)
    try:
        cfg = json.loads((Path(data_dir) / "web.json").read_text())
        raw = cfg.get("settings") or {}
    except Exception:
        raw = {}
    ranges = {"workers": (1, 8), "speed_limit_kbps": (0, 1_000_000),
              "cleanup_complete_secs": (0, 3600),
              "cleanup_transient_secs": (0, 3600), "tg_parallel": (1, 8)}
    for key, (lo, hi) in ranges.items():
        try:
            out[key] = max(lo, min(hi, int(raw[key])))
        except Exception:
            pass
    return out


def rotate_log(path: Path, max_bytes: int = 10 * 1024 * 1024,
               keep: int = 5) -> None:
    """Size-based rotation for bot/aria2 logs (called at startup)."""
    try:
        if not path.exists() or path.stat().st_size < max_bytes:
            return
        for i in range(keep - 1, 0, -1):
            src = path.with_name(f"{path.name}.{i}")
            if src.exists():
                src.replace(path.with_name(f"{path.name}.{i + 1}"))
        path.replace(path.with_name(f"{path.name}.1"))
    except OSError:
        pass
