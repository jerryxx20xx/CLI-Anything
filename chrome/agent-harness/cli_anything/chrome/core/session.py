"""Persistent session state: which Chrome a session name refers to.

A *session* is a named handle on one running browser. One-shot CLI commands,
the script runner and the HTTP API all find the browser through this file, so
state survives between separate process invocations::

    ~/.cli-anything-chrome/
        sessions/<name>.json     this file (port, pid, active tab ...)
        profiles/<name>/         Chrome user data dir (cookies, logins)
        autorun/<name>.json      auto-run user scripts
        logs/<name>.log          Chrome stdout/stderr

Set ``CLI_ANYTHING_CHROME_HOME`` to relocate the whole tree.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Optional

from cli_anything.chrome.utils import chrome_backend as backend
from cli_anything.chrome.utils.security import validate_name
from cli_anything.chrome.utils.errors import BrowserNotRunning

DEFAULT_SESSION = "default"

# Fields that describe a *running* browser and are cleared on stop.
RUNTIME_FIELDS = (
    "host", "port", "pid", "owned", "chrome_path", "user_data_dir", "temp_profile",
    "headless", "log_path", "started_at", "active_target", "browser",
)


NOT_RUNNING_HINT = (
    "Browser is not running for session '{name}'. Start it with: "
    "cli-anything-chrome browser start   (or attach with: browser connect --port 9222)"
)


def home_dir() -> Path:
    override = os.environ.get("CLI_ANYTHING_CHROME_HOME")
    return Path(override).expanduser() if override else Path.home() / ".cli-anything-chrome"


def _ensure_private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _locked_save_json(path, data, **dump_kwargs) -> None:
    """Atomically write JSON with exclusive file locking."""
    try:
        f = open(path, "r+", encoding="utf-8")   # no truncation on open
    except FileNotFoundError:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        f = open(path, "w", encoding="utf-8")    # first save — file doesn't exist yet
    with f:
        _locked = False
        try:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            _locked = True
        except (ImportError, OSError):
            pass                                 # Windows / unsupported FS — proceed unlocked
        try:
            f.seek(0)
            f.truncate()                         # truncate INSIDE the lock
            json.dump(data, f, **dump_kwargs)
            f.flush()
        finally:
            if _locked:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
        return json.loads(text) if text.strip() else default
    except FileNotFoundError:
        return default
    except (OSError, ValueError):
        return default


class Session:
    """Named, file-backed handle on one Chrome instance."""

    def __init__(self, name: str = DEFAULT_SESSION, home: Optional[Path] = None):
        self.name = validate_name(name or DEFAULT_SESSION, "session name")
        self.home = Path(home) if home else home_dir()
        self.data: dict[str, Any] = {}
        self.reload()

    # ── paths ────────────────────────────────────────────────────

    @property
    def path(self) -> Path:
        return self.home / "sessions" / f"{self.name}.json"

    @property
    def default_profile_dir(self) -> Path:
        return self.home / "profiles" / self.name

    @property
    def log_path(self) -> Path:
        return self.home / "logs" / f"{self.name}.log"

    @property
    def injector_log_path(self) -> Path:
        return self.home / "logs" / f"{self.name}.autorun.log"

    @property
    def autorun_path(self) -> Path:
        return self.home / "autorun" / f"{self.name}.json"

    # ── persistence ──────────────────────────────────────────────

    def reload(self) -> "Session":
        data = load_json(self.path, {})
        self.data = data if isinstance(data, dict) else {}
        return self

    def save(self) -> None:
        _ensure_private_dir(self.home)
        _ensure_private_dir(self.path.parent)
        self.data["name"] = self.name
        _locked_save_json(self.path, self.data, indent=2, sort_keys=True)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def update(self, **fields) -> None:
        # Re-read first so concurrent commands do not clobber each other's fields.
        self.reload()
        self.data.update(fields)
        self.save()

    def clear_runtime(self) -> None:
        self.reload()
        for field in RUNTIME_FIELDS:
            self.data.pop(field, None)
        self.save()

    # ── accessors ────────────────────────────────────────────────

    def get(self, key: str, default=None):
        return self.data.get(key, default)

    @property
    def host(self) -> Optional[str]:
        return self.data.get("host")

    @property
    def port(self) -> Optional[int]:
        return self.data.get("port")

    def is_running(self) -> bool:
        return backend.is_alive(self.host, self.port)

    def require_running(self) -> tuple[str, int]:
        if not self.host or not self.port or not self.is_running():
            raise BrowserNotRunning(NOT_RUNNING_HINT.format(name=self.name))
        return self.host, int(self.port)
