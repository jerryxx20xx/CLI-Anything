"""Backend: finds, launches, inspects and stops the real Chrome/Chromium.

Everything the harness does goes through a real browser process started with
``--remote-debugging-port``. This module owns that process and Chrome's small
HTTP endpoints (``/json/version``, ``/json/list`` ...); page-level work happens
over WebSocket in :mod:`cli_anything.chrome.core.page`.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional, Sequence
from urllib.parse import quote

from cli_anything.chrome.utils.cdp import CDPConnection
from cli_anything.chrome.utils.errors import ChromeNotFound, ProfileInUse

ENV_CHROME_PATH = ("CLI_ANYTHING_CHROME_PATH", "CHROME_PATH", "CHROME_BIN")

_PATH_CANDIDATES = (
    "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
    "chrome", "microsoft-edge", "microsoft-edge-stable", "brave-browser",
)

_MAC_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
)

_WIN_SUFFIXES = (
    r"Google\Chrome\Application\chrome.exe",
    r"Chromium\Application\chrome.exe",
    r"Microsoft\Edge\Application\msedge.exe",
)

INSTALL_HINT = (
    "Chrome/Chromium was not found. Install it:\n"
    "  Debian/Ubuntu:  sudo apt install chromium   (or install google-chrome-stable)\n"
    "  macOS:          brew install --cask google-chrome\n"
    "  Windows:        winget install Google.Chrome\n"
    "or point CLI_ANYTHING_CHROME_PATH at an existing Chrome/Chromium/Edge binary."
)

# One opener that never goes through HTTP(S)_PROXY: the endpoint is local.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ── locating Chrome ──────────────────────────────────────────────


def find_chrome(explicit: Optional[str] = None) -> str:
    """Return the path of a Chrome-family executable or raise RuntimeError."""
    if explicit:
        resolved = shutil.which(explicit) or explicit
        if os.path.isfile(resolved) and os.access(resolved, os.X_OK):
            return resolved
        raise ChromeNotFound(f"Chrome executable not found or not executable: {explicit}")

    for var in ENV_CHROME_PATH:
        value = os.environ.get(var)
        if value:
            resolved = shutil.which(value) or value
            if os.path.isfile(resolved) and os.access(resolved, os.X_OK):
                return resolved
            raise ChromeNotFound(f"{var} points to a missing or non-executable file: {value}")

    for name in _PATH_CANDIDATES:
        found = shutil.which(name)
        if found:
            return found

    if sys.platform == "darwin":
        for path in _MAC_CANDIDATES:
            if os.path.isfile(path):
                return path
    elif os.name == "nt":
        for base_var in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(base_var)
            if not base:
                continue
            for suffix in _WIN_SUFFIXES:
                path = os.path.join(base, suffix)
                if os.path.isfile(path):
                    return path

    raise ChromeNotFound(INSTALL_HINT)


# ── processes ────────────────────────────────────────────────────

def pid_alive(pid: Optional[int]) -> bool:
    """True when ``pid`` is a live (non-zombie, when it is our child) process."""
    if not pid or pid <= 0:
        return False
    if os.name == "nt":  # pragma: no cover - exercised on Windows only
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == 259  # STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        # Reap it if it is our own exited child, otherwise it would look alive.
        reaped, _ = os.waitpid(pid, os.WNOHANG)
        if reaped == pid:
            return False
    except ChildProcessError:
        pass
    except OSError:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def terminate_pid(pid: Optional[int], grace: float = 5.0) -> bool:
    """Terminate ``pid`` (SIGTERM, then SIGKILL). True when it is gone."""
    if not pid_alive(pid):
        return True
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.1)
    try:
        os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
    except OSError:
        pass
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.1)
    return not pid_alive(pid)


def spawn_detached(argv: Sequence[str], log_path: Optional[str] = None,
                   env: Optional[dict] = None) -> subprocess.Popen:
    """Start a process that outlives the current one."""
    kwargs: dict = {"stdin": subprocess.DEVNULL, "env": env}
    log_file = None
    if log_path:
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        log_file = open(log_path, "ab")
        kwargs.update(stdout=log_file, stderr=subprocess.STDOUT)
    else:
        kwargs.update(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if os.name == "nt":  # pragma: no cover
        kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED | NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    try:
        return subprocess.Popen(list(argv), **kwargs)
    finally:
        if log_file is not None:
            log_file.close()


# ── Chrome's HTTP endpoints ──────────────────────────────────────

def _base_url(host: str, port: int) -> str:
    shown = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"http://{shown}:{int(port)}"


def http_json(host: str, port: int, path: str, method: str = "GET",
              timeout: float = 5.0):
    """Call one of Chrome's ``/json/*`` endpoints and parse the reply."""
    request = urllib.request.Request(_base_url(host, port) + path, method=method)
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace").strip()
        raise RuntimeError(f"Chrome rejected {path}: {detail or exc.reason}") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise RuntimeError(
            f"Chrome is not reachable at {host}:{port} ({getattr(exc, 'reason', exc)})"
        ) from exc
    try:
        return json.loads(body)
    except ValueError:
        return body


def get_version(host: str, port: int, timeout: float = 5.0) -> dict:
    data = http_json(host, port, "/json/version", timeout=timeout)
    if not isinstance(data, dict):
        raise RuntimeError(f"Unexpected reply from Chrome at {host}:{port}")
    return data


def is_alive(host: Optional[str], port: Optional[int], timeout: float = 2.0) -> bool:
    if not host or not port:
        return False
    try:
        get_version(host, port, timeout=timeout)
        return True
    except RuntimeError:
        return False


def list_targets(host: str, port: int, pages_only: bool = True) -> list[dict]:
    data = http_json(host, port, "/json/list")
    targets = data if isinstance(data, list) else []
    if pages_only:
        targets = [t for t in targets if t.get("type") == "page"]
    return targets


def new_target(host: str, port: int, url: str = "about:blank") -> dict:
    path = "/json/new?" + quote(url, safe="")
    try:
        data = http_json(host, port, path, method="PUT")
    except RuntimeError:
        data = http_json(host, port, path, method="GET")  # Chrome < 111
    if not isinstance(data, dict) or "id" not in data:
        raise RuntimeError("Chrome did not create a new tab")
    return data


def activate_target(host: str, port: int, target_id: str) -> None:
    http_json(host, port, f"/json/activate/{quote(target_id, safe='')}")


def close_target(host: str, port: int, target_id: str) -> None:
    http_json(host, port, f"/json/close/{quote(target_id, safe='')}")


def page_ws_url(host: str, port: int, target_id: str) -> str:
    shown = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"ws://{shown}:{int(port)}/devtools/page/{target_id}"


def browser_ws_url(host: str, port: int) -> str:
    """Browser-level WebSocket URL, rewritten to the host/port we dial."""
    url = get_version(host, port).get("webSocketDebuggerUrl", "")
    if not url:
        raise RuntimeError("Chrome did not report a browser WebSocket URL")
    path = url.split("/devtools/", 1)[-1]
    shown = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"ws://{shown}:{int(port)}/devtools/{path}"


# ── launching ────────────────────────────────────────────────────

def want_no_sandbox(explicit: Optional[bool] = None) -> bool:
    if explicit is not None:
        return bool(explicit)
    if os.environ.get("CLI_ANYTHING_CHROME_NO_SANDBOX", "").strip().lower() in ("1", "true", "yes"):
        return True
    geteuid = getattr(os, "geteuid", None)
    return bool(geteuid and geteuid() == 0)  # Chrome refuses to sandbox as root


def parse_window_size(value: Optional[str]) -> Optional[tuple[int, int]]:
    if not value:
        return None
    parts = str(value).lower().replace(",", "x").split("x")
    try:
        width, height = int(parts[0]), int(parts[1])
    except (IndexError, ValueError):
        raise ValueError(f"Invalid window size {value!r}; expected WIDTHxHEIGHT, e.g. 1280x800")
    if len(parts) != 2 or not (100 <= width <= 16384 and 100 <= height <= 16384):
        raise ValueError(f"Invalid window size {value!r}; expected WIDTHxHEIGHT, e.g. 1280x800")
    return width, height


def build_args(user_data_dir: str, port: int = 0, headless: bool = True,
               window_size: Optional[str] = None, user_agent: Optional[str] = None,
               proxy: Optional[str] = None, no_sandbox: Optional[bool] = None,
               extra_args: Sequence[str] = (), url: Optional[str] = None) -> list[str]:
    """Chrome command-line arguments (without the executable)."""
    args = [
        f"--remote-debugging-port={int(port)}",
        f"--user-data-dir={user_data_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-default-apps",
        "--disable-popup-blocking",
        "--password-store=basic",
        "--use-mock-keychain",
    ]
    if headless:
        args.append("--headless")
    if sys.platform.startswith("linux"):
        args.append("--disable-dev-shm-usage")
    if want_no_sandbox(no_sandbox):
        args.append("--no-sandbox")
    size = parse_window_size(window_size)
    if size:
        args.append(f"--window-size={size[0]},{size[1]}")
    if user_agent:
        args.append(f"--user-agent={user_agent}")
    if proxy:
        args.append(f"--proxy-server={proxy}")
    for extra in extra_args:
        if not str(extra).startswith("--"):
            raise ValueError(f"Extra Chrome arguments must start with '--': {extra!r}")
        if str(extra).startswith(("--remote-debugging-", "--user-data-dir")):
            raise ValueError(f"{str(extra).split('=')[0]} is managed by cli-anything-chrome")
        args.append(str(extra))
    args.append(url or "about:blank")
    return args


def _tail(path: Optional[str], lines: int = 15) -> str:
    if not path:
        return ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return "".join(handle.readlines()[-lines:]).strip()
    except OSError:
        return ""


# How long to keep looking for the debugging endpoint after the launched
# process exited with code 0 (Chrome on Windows does that when it hands the
# launch over to another process).
HANDOVER_GRACE = 5.0


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def _profile_pids_windows(user_data_dir: str) -> list[int]:  # pragma: no cover - Windows only
    # The needle travels in an environment variable so no quoting can break it;
    # [char]34 is a double quote (the argument is quoted when the path has spaces).
    script = (
        "$n = [regex]::Escape($env:CLI_ANYTHING_CHROME_NEEDLE) + '(' + [char]34 + '|\\s|$)'; "
        "Get-CimInstance Win32_Process | "
        "Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -match $n } | "
        "ForEach-Object { $_.ProcessId }"
    )
    env = dict(os.environ, CLI_ANYTHING_CHROME_NEEDLE=f"--user-data-dir={user_data_dir}")
    out = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, timeout=20, env=env, stdin=subprocess.DEVNULL,
        creationflags=0x08000000,  # CREATE_NO_WINDOW
    ).stdout
    return [int(line) for line in out.split() if line.strip().isdigit()]


def _profile_pids_posix(user_data_dir: str) -> list[int]:
    wanted = "--user-data-dir="
    pids: list[int] = []
    proc_root = Path("/proc")
    if proc_root.is_dir() and (proc_root / "self" / "cmdline").exists():
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                argv = (entry / "cmdline").read_bytes().split(b"\0")
            except OSError:
                continue
            for arg in argv:
                text = arg.decode("utf-8", "replace")
                if text.startswith(wanted) and _same_path(text[len(wanted):], user_data_dir):
                    pids.append(int(entry.name))
                    break
        return pids
    out = subprocess.run(["ps", "-e", "-ww", "-o", "pid=", "-o", "args="],   # macOS / BSD
                         capture_output=True, text=True, timeout=10,
                         stdin=subprocess.DEVNULL).stdout
    needle = wanted + user_data_dir
    for line in out.splitlines():
        pid, _, args = line.strip().partition(" ")
        at = args.find(needle)
        if pid.isdigit() and at >= 0 and args[at + len(needle):at + len(needle) + 1] in ("", " "):
            pids.append(int(pid))
    return pids


def profile_processes(user_data_dir: Optional[str]) -> list[int]:
    """PIDs of processes started with exactly ``--user-data-dir=<user_data_dir>``.

    Chrome allows one browser per profile directory, so these are the
    processes of *the* browser that owns the profile. Best effort: any failure
    to inspect the process table yields an empty list.
    """
    if not user_data_dir:
        return []
    try:
        pids = (_profile_pids_windows(user_data_dir) if os.name == "nt"
                else _profile_pids_posix(user_data_dir))
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    return sorted(pid for pid in set(pids) if pid != os.getpid())


def read_devtools_port(user_data_dir: str) -> Optional[int]:
    """The port Chrome wrote to ``<profile>/DevToolsActivePort``, if any."""
    try:
        first_line = (Path(user_data_dir) / "DevToolsActivePort").read_text(
            encoding="utf-8").splitlines()[0].strip()
        return int(first_line) or None
    except (OSError, IndexError, ValueError):
        return None


def adopt_running(user_data_dir: str, host: str = "127.0.0.1") -> Optional[dict]:
    """Find a browser that is already serving this profile.

    Returns the same shape as :func:`launch` (with ``pid`` ``None``) when the
    profile's ``DevToolsActivePort`` points at a live endpoint, else ``None``.
    """
    port = read_devtools_port(user_data_dir)
    if not port:
        return None
    try:
        version = get_version(host, port, timeout=1.5)
    except RuntimeError:
        return None
    return {"pid": None, "host": host, "port": port, "version": version}


def profile_in_use_message(user_data_dir: str, pids: Sequence[int] = (), tail: str = "") -> str:
    lines = [
        "Chrome exited right after launch (exit code 0) without opening a debugging port.",
        "That is what Chrome does when another browser is already using this profile directory:",
        f"  {user_data_dir}",
    ]
    if pids:
        lines.append("Processes using it: " + ", ".join(str(pid) for pid in pids))
    lines.append("Close that browser (or pick another profile with --profile / --temp-profile) and retry.")
    if tail:
        lines.append(f"--- chrome log ---\n{tail}")
    return "\n".join(lines)


def launch(chrome_path: str, user_data_dir: str, port: int = 0, headless: bool = True,
           window_size: Optional[str] = None, user_agent: Optional[str] = None,
           proxy: Optional[str] = None, no_sandbox: Optional[bool] = None,
           extra_args: Sequence[str] = (), url: Optional[str] = None,
           log_path: Optional[str] = None, timeout: float = 30.0) -> dict:
    """Start Chrome detached and wait until its debugging endpoint answers.

    Returns ``{"pid", "host", "port", "version"}``. ``pid`` is ``None`` when
    the launched process handed over to another one and exited.
    Raises :class:`ProfileInUse` when the process exits with code 0 and no
    endpoint appears: another browser owns the profile.
    """
    host = "127.0.0.1"
    Path(user_data_dir).mkdir(parents=True, exist_ok=True)
    port_file = Path(user_data_dir) / "DevToolsActivePort"
    try:
        port_file.unlink()
    except OSError:
        pass

    args = build_args(user_data_dir, port=port, headless=headless, window_size=window_size,
                      user_agent=user_agent, proxy=proxy, no_sandbox=no_sandbox,
                      extra_args=extra_args, url=url)
    proc = spawn_detached([chrome_path] + args, log_path=log_path)

    deadline = time.monotonic() + timeout
    found_port = int(port) if port else 0
    handed_over = False
    while time.monotonic() < deadline:
        if not handed_over and proc.poll() is not None:
            if proc.returncode != 0:
                tail = _tail(log_path)
                hint = ""
                if "sandbox" in tail.lower():
                    hint = ("\nHint: retry with --no-sandbox (containers / root) "
                            "or set CLI_ANYTHING_CHROME_NO_SANDBOX=1.")
                raise RuntimeError(
                    f"Chrome exited during startup (exit code {proc.returncode}).{hint}"
                    + (f"\n--- chrome log ---\n{tail}" if tail else "")
                )
            # Exit code 0: the launch was passed to another process. Give that
            # one a moment to publish its endpoint before giving up.
            handed_over = True
            deadline = min(deadline, time.monotonic() + HANDOVER_GRACE)
        if not found_port:
            found_port = read_devtools_port(user_data_dir) or 0
        if found_port:
            try:
                version = get_version(host, found_port, timeout=1.0)
                return {"pid": None if handed_over else proc.pid, "host": host,
                        "port": found_port, "version": version}
            except RuntimeError:
                pass
        time.sleep(0.1)

    tail = _tail(log_path)
    if handed_over:
        pids = profile_processes(user_data_dir)
        raise ProfileInUse(profile_in_use_message(user_data_dir, pids, tail),
                           user_data_dir=user_data_dir, pids=pids)
    terminate_pid(proc.pid)
    raise RuntimeError(
        f"Chrome did not open its debugging port within {timeout:g}s."
        + (f"\n--- chrome log ---\n{tail}" if tail else "")
    )


def stop(host: Optional[str], port: Optional[int], pid: Optional[int] = None,
         timeout: float = 8.0) -> bool:
    """Close the browser gracefully, falling back to killing ``pid``."""
    if host and port and is_alive(host, port):
        try:
            with CDPConnection(browser_ws_url(host, port), timeout=5.0) as conn:
                conn.send_nowait("Browser.close")
                conn.pump(0.3)
        except RuntimeError:
            pass
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not is_alive(host, port, timeout=0.5) and not pid_alive(pid):
                break
            time.sleep(0.1)
    if pid:
        terminate_pid(pid)
    return not is_alive(host, port, timeout=0.5)
