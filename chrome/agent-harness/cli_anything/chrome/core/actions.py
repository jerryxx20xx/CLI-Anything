"""The action registry: one vocabulary shared by the CLI, scripts and the HTTP API.

Every capability is an *action* named ``<group>.<command>`` with a declared
parameter list::

    CLI      cli-anything-chrome page open https://example.com --wait-until load
    script   {"action": "page.open", "url": "https://example.com", "wait_until": "load"}
    HTTP     POST /v1/page/open   {"url": "https://example.com", "wait_until": "load"}

The Click commands and the HTTP routes are generated from this registry, so the
three surfaces cannot drift apart.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from cli_anything.chrome.core import autorun as autorun_mod
from cli_anything.chrome.core.page import (
    IMAGE_FORMATS, PAPER_SIZES, SELECTOR_STATES, WAIT_UNTIL, PageSession,
)
from cli_anything.chrome.core.session import Session
from cli_anything.chrome.utils import chrome_backend as backend
from cli_anything.chrome.utils.security import validate_url

DEFAULT_TIMEOUT = 30.0
MAX_INLINE_CHARS = 20000

_MIME = {"png": "image/png", "jpeg": "image/jpeg", "webp": "image/webp", "pdf": "application/pdf"}


# ── registry ─────────────────────────────────────────────────────

@dataclass
class Param:
    """One action parameter.

    ``type`` is one of str, int, float, bool or the string ``"json"`` (any JSON
    value; a JSON string on the command line). ``local`` marks parameters that
    touch the machine running the browser (file paths, executables); the HTTP
    API refuses them unless started with ``--allow-local-params``.
    """
    name: str
    type: Any = str
    default: Any = None
    required: bool = False
    help: str = ""
    positional: bool = False
    choices: Optional[tuple] = None
    multiple: bool = False
    local: bool = False
    off: Optional[str] = None  # CLI name of the negative flag for bool params

    @property
    def type_name(self) -> str:
        if self.type == "json":
            return "json"
        return {str: "string", int: "integer", float: "number", bool: "boolean"}[self.type]

    def describe(self) -> dict:
        out: dict[str, Any] = {"name": self.name, "type": self.type_name, "required": self.required}
        if self.multiple:
            out["type"] = f"array<{self.type_name}>"
        if self.default is not None:
            out["default"] = self.default
        if self.choices:
            out["choices"] = list(self.choices)
        if self.local:
            out["local"] = True
        if self.help:
            out["help"] = self.help
        return out


@dataclass
class Action:
    name: str
    func: Callable
    help: str
    params: list[Param] = field(default_factory=list)
    page: bool = False        # operates on a tab → accepts the implicit ``tab`` param
    readonly: bool = False    # safe to expose as HTTP GET
    primary: Optional[str] = None  # result key printed in human mode / stored by save_as

    @property
    def group(self) -> str:
        return self.name.split(".", 1)[0]

    @property
    def command(self) -> str:
        return self.name.split(".", 1)[1]

    def all_params(self) -> list[Param]:
        return self.params + ([TAB_PARAM] if self.page else [])

    def describe(self) -> dict:
        out = {
            "action": self.name,
            "help": self.help,
            "http": {"method": "GET" if self.readonly else "POST",
                     "path": f"/v1/{self.group}/{self.command}"},
            "cli": f"{self.group} {self.command.replace('_', '-')}",
            "params": [p.describe() for p in self.all_params()],
        }
        if self.primary:
            out["save_as_value"] = self.primary
        return out


TAB_PARAM = Param("tab", help="Tab id, unique id prefix or index (default: the active tab)")

ACTIONS: dict[str, Action] = {}

GROUP_HELP = {
    "browser": "Start, stop and inspect the Chrome process.",
    "tab": "List, open, select and close tabs.",
    "page": "Navigate and read the current page.",
    "dom": "Find elements and interact with them (click, type, select ...).",
    "js": "Run JavaScript in the page.",
    "capture": "Screenshots and PDF export.",
    "cookie": "Read and write cookies.",
    "autorun": "User scripts injected automatically on matching page loads.",
}


def action(name: str, help: str, params: Optional[list[Param]] = None, page: bool = False,
           readonly: bool = False, primary: Optional[str] = None):
    def decorator(func: Callable) -> Callable:
        ACTIONS[name] = Action(name, func, help, params or [], page, readonly, primary)
        return func
    return decorator


def _coerce(param: Param, value: Any, action_name: str) -> Any:
    def one(item: Any) -> Any:
        kind = param.type
        try:
            if kind == "json":
                return item
            if kind is bool:
                if isinstance(item, bool):
                    return item
                if isinstance(item, (int, float)):
                    return bool(item)
                if isinstance(item, str) and item.strip().lower() in ("true", "1", "yes", "on"):
                    return True
                if isinstance(item, str) and item.strip().lower() in ("false", "0", "no", "off", ""):
                    return False
                raise ValueError
            if kind is int:
                if isinstance(item, bool):
                    raise ValueError
                if isinstance(item, float) and not item.is_integer():
                    raise ValueError
                return int(item)
            if kind is float:
                if isinstance(item, bool):
                    raise ValueError
                return float(item)
            if isinstance(item, (dict, list)):
                raise ValueError
            return item if isinstance(item, str) else json.dumps(item) if isinstance(item, bool) else str(item)
        except (TypeError, ValueError):
            raise ValueError(
                f"{action_name}: parameter '{param.name}' must be a {param.type_name}, got {item!r}"
            ) from None

    if param.multiple:
        items = value if isinstance(value, (list, tuple)) else [value]
        result: Any = [one(i) for i in items]
    else:
        result = one(value)
    if param.choices and result not in param.choices:
        raise ValueError(
            f"{action_name}: parameter '{param.name}' must be one of "
            f"{', '.join(map(str, param.choices))}; got {result!r}"
        )
    return result


def prepare_params(spec: Action, params: Optional[dict], allow_local: bool = True) -> dict:
    """Validate and coerce ``params`` for ``spec``; return call-ready kwargs."""
    params = dict(params or {})
    known = {p.name: p for p in spec.all_params()}
    unknown = sorted(set(params) - set(known))
    if unknown:
        raise ValueError(
            f"{spec.name}: unknown parameter(s) {', '.join(unknown)}. "
            f"Valid: {', '.join(known) or '(none)'}"
        )
    kwargs: dict[str, Any] = {}
    for name, param in known.items():
        value = params.get(name)
        if value is None or (param.multiple and isinstance(value, (list, tuple)) and not value):
            if param.required:
                raise ValueError(f"{spec.name}: missing required parameter '{name}'")
            continue
        if param.local and not allow_local:
            raise PermissionError(
                f"{spec.name}: parameter '{name}' touches the host machine and is disabled "
                "for this API (start the server with --allow-local-params to enable it)"
            )
        kwargs[name] = _coerce(param, value, spec.name)
    return kwargs


def get_action(name: str) -> Action:
    spec = ACTIONS.get(name)
    if spec is None:
        import difflib
        close = difflib.get_close_matches(str(name), list(ACTIONS), n=3)
        raise ValueError(
            f"Unknown action {name!r}." + (f" Did you mean: {', '.join(close)}?" if close else "")
        )
    return spec


def run_action(ctx: "ActionContext", name: str, params: Optional[dict] = None,
               allow_local: bool = True) -> dict:
    spec = get_action(name)
    seen = len(ctx.collected_dialogs())
    result = spec.func(ctx, **prepare_params(spec, params, allow_local=allow_local))
    dialogs = ctx.collected_dialogs()[seen:]
    if dialogs and isinstance(result, dict) and "dialogs" not in result:
        # Tell the caller that an alert/confirm/prompt popped up and how it was answered.
        result["dialogs"] = dialogs
    return result


def describe_actions() -> list[dict]:
    return [ACTIONS[name].describe() for name in sorted(ACTIONS)]


# ── context ──────────────────────────────────────────────────────

class ActionContext:
    """What an action runs against: a session plus a lazily opened tab connection.

    The connection is reused across calls (a whole script runs on one
    connection) and reopened transparently when the tab changes or drops.
    """

    def __init__(self, session: Session, tab: Optional[str] = None,
                 capture_console: bool = False, timeout: float = DEFAULT_TIMEOUT):
        self.session = session
        self.default_tab = tab
        self.capture_console = capture_console
        self.timeout = timeout
        self._page: Optional[PageSession] = None
        self._current: Optional[str] = None
        self.console: list[dict] = []
        self.dialogs: list[dict] = []

    # -- tabs --

    def targets(self) -> list[dict]:
        host, port = self.session.require_running()
        return backend.list_targets(host, port)

    @staticmethod
    def match_target(targets: list[dict], ref: str) -> dict:
        ref = str(ref).strip()
        for target in targets:
            if target["id"] == ref:
                return target
        if ref.isdigit() and int(ref) < len(targets):
            return targets[int(ref)]
        if len(ref) >= 4:
            hits = [t for t in targets if t["id"].lower().startswith(ref.lower())]
            if len(hits) == 1:
                return hits[0]
            if len(hits) > 1:
                raise ValueError(f"Tab prefix {ref!r} is ambiguous ({len(hits)} tabs match)")
        raise ValueError(f"No tab matches {ref!r}. List tabs with: tab list")

    def resolve_target(self, tab: Optional[str] = None) -> str:
        """Return the target id to operate on, creating a tab if none exist."""
        host, port = self.session.require_running()
        targets = backend.list_targets(host, port)
        explicit = tab or self.default_tab
        if explicit:
            return self.match_target(targets, explicit)["id"]
        self.session.reload()
        active = self.session.get("active_target")
        if active and any(t["id"] == active for t in targets):
            return active
        if targets:
            chosen = targets[0]["id"]
        else:
            chosen = backend.new_target(host, port)["id"]
        self.session.update(active_target=chosen)
        return chosen

    def set_active(self, target_id: Optional[str]) -> None:
        self.session.update(active_target=target_id)
        self._current = None

    def forget_tab(self) -> None:
        """Drop the cached tab so the next call re-resolves it."""
        self._current = None

    # -- page connection --

    def page(self, tab: Optional[str] = None) -> PageSession:
        if tab is None and self._page is not None and not self._page.closed and self._current:
            return self._page
        target_id = self.resolve_target(tab)
        if self._page is not None and not self._page.closed and self._page.target_id == target_id:
            if tab is None:
                self._current = target_id
            return self._page
        self.close_page()
        host, port = self.session.require_running()
        store = autorun_mod.AutorunStore(self.session.autorun_path)
        dialog = os.environ.get("CLI_ANYTHING_CHROME_DIALOG", "accept").strip().lower()
        self._page = PageSession(
            backend.page_ws_url(host, port, target_id), target_id, timeout=self.timeout,
            init_scripts=store.injections(), dialog_policy=dialog,
            capture_console=self.capture_console,
        )
        self._current = target_id if tab is None else None
        return self._page

    def close_page(self) -> None:
        if self._page is not None:
            self.console.extend(self._page.console)
            self.dialogs.extend(self._page.dialogs)
            self._page.close()
            self._page = None
        self._current = None

    def collected_console(self) -> list[dict]:
        return self.console + (self._page.console if self._page is not None else [])

    def collected_dialogs(self) -> list[dict]:
        return self.dialogs + (self._page.dialogs if self._page is not None else [])

    def close(self) -> None:
        self.close_page()

    def __enter__(self) -> "ActionContext":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()


# ── helpers ──────────────────────────────────────────────────────

def _write_output(path: str, data) -> str:
    target = Path(path).expanduser()
    if target.is_dir():
        raise ValueError(f"Output path is a directory: {path}")
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        target.write_bytes(data)
    else:
        target.write_text(data, encoding="utf-8")
    return str(target.resolve())


def _read_text(path: str, what: str = "file") -> str:
    source = Path(path).expanduser()
    if not source.is_file():
        raise ValueError(f"{what.capitalize()} not found: {path}")
    return source.read_text(encoding="utf-8")


def _clip(text: str, max_chars: Optional[int]) -> tuple[str, bool]:
    limit = MAX_INLINE_CHARS if max_chars is None else int(max_chars)
    if limit > 0 and len(text) > limit:
        return text[:limit], True
    return text, False


def _text_result(key: str, text: str, max_chars: Optional[int], output: Optional[str],
                 extra: Optional[dict] = None) -> dict:
    result = dict(extra or {})
    result["length"] = len(text)
    if output:
        result["output"] = _write_output(output, text)
        return result
    clipped, truncated = _clip(text, max_chars)
    result[key] = clipped
    result["truncated"] = truncated
    return result


def _status(session: Session) -> dict:
    session.reload()
    running = session.is_running()
    store = autorun_mod.AutorunStore(session.autorun_path)
    status: dict[str, Any] = {"session": session.name, "running": running}
    if running:
        tabs = backend.list_targets(session.host, session.port)
        status.update({
            "host": session.host, "port": session.port, "pid": session.get("pid"),
            "owned": bool(session.get("owned")), "headless": session.get("headless"),
            "browser": session.get("browser"), "user_data_dir": session.get("user_data_dir"),
            "started_at": session.get("started_at"), "tabs": len(tabs),
            "active_tab": session.get("active_target"),
        })
    status["autorun"] = {
        "scripts": len(store.list()), "enabled": len(store.enabled()),
        "injector_running": autorun_mod.injector_running(session),
    }
    return status


# ── browser ──────────────────────────────────────────────────────

@action("browser.start", "Launch Chrome with remote debugging (idempotent).", [
    Param("headless", bool, default=True, off="headed",
          help="Run without a window (default). Use --headed to show the browser."),
    Param("port", int, default=0, help="Debugging port (default: pick a free one)"),
    Param("window_size", help="Window size as WIDTHxHEIGHT, e.g. 1280x800"),
    Param("user_agent", help="Override the User-Agent string"),
    Param("proxy", help="Proxy server, e.g. http://127.0.0.1:8080 or socks5://host:1080"),
    Param("url", help="URL to open in the first tab"),
    Param("profile", local=True, help="User data dir (default: a persistent per-session profile)"),
    Param("temp_profile", bool, default=False, help="Use a throwaway profile deleted on stop"),
    Param("chrome_path", local=True, help="Chrome/Chromium executable to use"),
    Param("no_sandbox", bool, help="Pass --no-sandbox (needed as root / in most containers)"),
    Param("arg", multiple=True, local=True, help="Extra Chrome flag (repeatable), e.g. --lang=zh-CN"),
    Param("timeout", float, default=30.0, help="Seconds to wait for Chrome to come up"),
])
def browser_start(ctx, headless=True, port=0, window_size=None, user_agent=None, proxy=None,
                  url=None, profile=None, temp_profile=False, chrome_path=None,
                  no_sandbox=None, arg=None, timeout=30.0):
    session = ctx.session
    session.reload()
    if session.is_running():
        autorun_mod.ensure_injector(session)
        return {**_status(session), "already_running": True}
    if url:
        url = validate_url(url)
    chrome = backend.find_chrome(chrome_path)
    if temp_profile:
        user_data_dir = tempfile.mkdtemp(prefix="cli-anything-chrome-")
    else:
        user_data_dir = str(Path(profile).expanduser()) if profile else str(session.default_profile_dir)
    # A browser may already own this profile without the session knowing
    # (an interrupted start or stop, a deleted session file). Chrome allows one
    # browser per profile, so launching another would fail or be handed over.
    adopted = None if temp_profile else backend.adopt_running(user_data_dir)
    if adopted:
        info = adopted
    else:
        if not temp_profile and not profile:
            # The session's own profile directory: whatever still holds it is a
            # leftover of ours that can no longer be reached. Never done for a
            # --profile the user chose (it could be their everyday browser).
            for leftover in backend.profile_processes(user_data_dir):
                backend.terminate_pid(leftover)
        try:
            info = backend.launch(
                chrome, user_data_dir, port=port, headless=headless, window_size=window_size,
                user_agent=user_agent, proxy=proxy, no_sandbox=no_sandbox, extra_args=arg or (),
                url=url, log_path=str(session.log_path), timeout=timeout,
            )
        except Exception:
            if temp_profile:
                shutil.rmtree(user_data_dir, ignore_errors=True)
            raise
    targets = backend.list_targets(info["host"], info["port"])
    session.clear_runtime()
    session.update(
        host=info["host"], port=info["port"], pid=info["pid"], owned=True,
        chrome_path=chrome, user_data_dir=user_data_dir, temp_profile=bool(temp_profile),
        headless=("headless" in str(info["version"].get("Browser", "")).lower()
                  if adopted else bool(headless)),
        log_path=str(session.log_path),
        started_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        active_target=targets[0]["id"] if targets else None,
        browser=info["version"].get("Browser"),
    )
    ctx.forget_tab()
    autorun_mod.ensure_injector(session)
    result = {**_status(session), "already_running": bool(adopted)}
    if adopted:
        result["adopted"] = True   # re-attached to a browser that was already serving the profile
    return result


@action("browser.connect", "Attach to a Chrome you started yourself with --remote-debugging-port.", [
    Param("port", int, required=True, help="Remote debugging port of the running Chrome"),
    Param("host", default="127.0.0.1", local=True, help="Debugging host (default 127.0.0.1)"),
])
def browser_connect(ctx, port, host="127.0.0.1"):
    session = ctx.session
    version = backend.get_version(host, port)
    targets = backend.list_targets(host, port)
    autorun_mod.stop_injector(session)
    session.clear_runtime()
    session.update(
        host=host, port=int(port), pid=None, owned=False, headless=None,
        started_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        active_target=targets[0]["id"] if targets else None,
        browser=version.get("Browser"),
    )
    ctx.close_page()
    autorun_mod.ensure_injector(session)
    return _status(session)


@action("browser.stop", "Stop the browser (or detach from one attached with 'browser connect').")
def browser_stop(ctx):
    session = ctx.session
    ctx.close_page()
    session.reload()
    was_running = session.is_running()
    owned = bool(session.get("owned"))
    autorun_mod.stop_injector(session)
    result: dict[str, Any] = {"session": session.name, "was_running": was_running}
    if owned:
        backend.stop(session.host, session.port, session.get("pid"))
        # The recorded pid can be missing (adopted browser) or not the browser
        # itself (Chrome handed the launch over): make sure nothing is left
        # holding the profile, or the next start could not use it.
        for leftover in backend.profile_processes(session.get("user_data_dir")):
            backend.terminate_pid(leftover)
        if session.get("temp_profile") and session.get("user_data_dir"):
            shutil.rmtree(session.get("user_data_dir"), ignore_errors=True)
        result["stopped"] = was_running
    else:
        result["stopped"] = False
        result["detached"] = was_running
    session.clear_runtime()
    result["running"] = False
    return result


@action("browser.status", "Show whether the browser is running and how to reach it.", readonly=True)
def browser_status(ctx):
    return _status(ctx.session)


@action("browser.version", "Report the browser and protocol versions.", readonly=True)
def browser_version(ctx):
    host, port = ctx.session.require_running()
    version = backend.get_version(host, port)
    return {
        "browser": version.get("Browser"), "protocol": version.get("Protocol-Version"),
        "user_agent": version.get("User-Agent"), "v8": version.get("V8-Version"),
        "chrome_path": ctx.session.get("chrome_path"),
    }


# ── tabs ─────────────────────────────────────────────────────────

def _tab_view(target: dict, index: int, active: Optional[str]) -> dict:
    return {"index": index, "id": target["id"], "title": target.get("title", ""),
            "url": target.get("url", ""), "active": target["id"] == active}


@action("tab.list", "List open tabs.", readonly=True)
def tab_list(ctx):
    targets = ctx.targets()
    active = ctx.resolve_target() if targets else None
    return {"count": len(targets),
            "tabs": [_tab_view(t, i, active) for i, t in enumerate(targets)]}


@action("tab.new", "Open a new tab and make it the active tab.", [
    Param("url", positional=True, help="URL to load (default about:blank)"),
    Param("wait_until", choices=WAIT_UNTIL, default="load", help="When to consider the page loaded"),
    Param("timeout", float, default=DEFAULT_TIMEOUT, help="Seconds"),
])
def tab_new(ctx, url=None, wait_until="load", timeout=DEFAULT_TIMEOUT):
    host, port = ctx.session.require_running()
    if url:
        url = validate_url(url)
    target = backend.new_target(host, port, "about:blank")
    ctx.close_page()
    ctx.set_active(target["id"])
    result = {"id": target["id"], "url": "about:blank", "title": "", "active": True}
    if url and url != "about:blank":
        info = ctx.page().navigate(url, wait_until, timeout)
        result.update(url=info.get("url"), title=info.get("title"), status=info.get("status"))
    return result


@action("tab.select", "Make a tab the active tab (and bring it to the front).", [
    Param("target", required=True, positional=True, help="Tab id, unique id prefix or index"),
])
def tab_select(ctx, target):
    host, port = ctx.session.require_running()
    targets = backend.list_targets(host, port)
    chosen = ctx.match_target(targets, target)
    backend.activate_target(host, port, chosen["id"])
    ctx.close_page()
    ctx.set_active(chosen["id"])
    return _tab_view(chosen, targets.index(chosen), chosen["id"])


@action("tab.close", "Close a tab (default: the active tab).", [
    Param("target", positional=True, help="Tab id, unique id prefix or index"),
])
def tab_close(ctx, target=None):
    host, port = ctx.session.require_running()
    targets = backend.list_targets(host, port)
    target_id = ctx.match_target(targets, target)["id"] if target else ctx.resolve_target()
    ctx.close_page()
    backend.close_target(host, port, target_id)
    remaining = [t for t in targets if t["id"] != target_id]
    ctx.session.reload()
    if ctx.session.get("active_target") == target_id or not remaining:
        ctx.set_active(remaining[0]["id"] if remaining else None)
    return {"closed": target_id, "remaining": len(remaining),
            "active_tab": ctx.session.get("active_target")}


# ── page ─────────────────────────────────────────────────────────

_WAIT = Param("wait_until", choices=WAIT_UNTIL, default="load",
              help="When to consider navigation finished")
_TIMEOUT = Param("timeout", float, default=DEFAULT_TIMEOUT, help="Seconds before giving up")


@action("page.open", "Navigate the tab to a URL and wait for it to load.", [
    Param("url", required=True, positional=True, help="URL to open (http/https)"),
    _WAIT, _TIMEOUT,
], page=True)
def page_open(ctx, url, wait_until="load", timeout=DEFAULT_TIMEOUT, tab=None):
    url = validate_url(url)   # refuse bad URLs before touching the browser
    return ctx.page(tab).navigate(url, wait_until, timeout)


@action("page.reload", "Reload the page.", [
    Param("ignore_cache", bool, default=False, help="Bypass the HTTP cache"),
    Param("wait_until", choices=("load", "domcontentloaded", "none"), default="load",
          help="When to consider the reload finished"),
    _TIMEOUT,
], page=True)
def page_reload(ctx, ignore_cache=False, wait_until="load", timeout=DEFAULT_TIMEOUT, tab=None):
    return ctx.page(tab).reload(wait_until, timeout, ignore_cache)


@action("page.back", "Go back in the tab's history.", [
    Param("wait_until", choices=("load", "domcontentloaded", "none"), default="load",
          help="When to consider the navigation finished"),
    _TIMEOUT,
], page=True)
def page_back(ctx, wait_until="load", timeout=DEFAULT_TIMEOUT, tab=None):
    return ctx.page(tab).history_go(-1, wait_until, timeout)


@action("page.forward", "Go forward in the tab's history.", [
    Param("wait_until", choices=("load", "domcontentloaded", "none"), default="load",
          help="When to consider the navigation finished"),
    _TIMEOUT,
], page=True)
def page_forward(ctx, wait_until="load", timeout=DEFAULT_TIMEOUT, tab=None):
    return ctx.page(tab).history_go(1, wait_until, timeout)


@action("page.info", "Show the page URL, title and load state.", page=True, readonly=True)
def page_info(ctx, tab=None):
    return ctx.page(tab).info()


@action("page.text", "Get the visible text of the page.", [
    Param("max_chars", int, default=MAX_INLINE_CHARS, help="Truncate after this many characters (0 = no limit)"),
    Param("output", local=True, help="Write the full text to this file instead of returning it"),
], page=True, readonly=True, primary="text")
def page_text(ctx, max_chars=MAX_INLINE_CHARS, output=None, tab=None):
    page = ctx.page(tab)
    return _text_result("text", page.text(), max_chars, output, {"url": page.info().get("url")})


@action("page.html", "Get the page's HTML source (the live DOM).", [
    Param("max_chars", int, default=MAX_INLINE_CHARS, help="Truncate after this many characters (0 = no limit)"),
    Param("output", local=True, help="Write the full HTML to this file instead of returning it"),
], page=True, readonly=True, primary="html")
def page_html(ctx, max_chars=MAX_INLINE_CHARS, output=None, tab=None):
    page = ctx.page(tab)
    return _text_result("html", page.html(), max_chars, output, {"url": page.info().get("url")})


@action("page.wait", "Wait for a JavaScript condition, a URL or a load state.", [
    Param("expression", help="JavaScript expression that must become truthy"),
    Param("url", help="Wait until the page URL contains this text, or matches it as a glob when it has a *"),
    Param("load_state", choices=("load", "domcontentloaded"), help="Wait for this document state"),
    _TIMEOUT,
], page=True)
def page_wait(ctx, expression=None, url=None, load_state=None, timeout=DEFAULT_TIMEOUT, tab=None):
    if not (expression or url or load_state):
        raise ValueError("page.wait: provide at least one of expression, url, load_state")
    page = ctx.page(tab)
    if url:
        if "*" in url:
            test = f"new RegExp({json.dumps(autorun_mod.glob_to_regex(url))}).test(location.href)"
        else:
            test = f"location.href.includes({json.dumps(url)})"
        page.wait_for_function(test, timeout)
    if load_state:
        page.wait_ready_state(load_state, timeout)
    value = page.wait_for_function(expression, timeout) if expression else True
    return {"waited": True, "value": value, **{k: v for k, v in page.info().items() if k != "tab"}}


# ── dom ──────────────────────────────────────────────────────────

_SELECTOR = Param("selector", required=True, positional=True,
                  help="CSS selector, xpath=//..., or text=Visible text")


@action("dom.query", "List the elements matching a selector.", [
    _SELECTOR,
    Param("limit", int, default=20, help="Maximum elements to describe"),
], page=True, readonly=True)
def dom_query(ctx, selector, limit=20, tab=None):
    return ctx.page(tab).query(selector, limit)


@action("dom.text", "Get the text of the first matching element.", [
    _SELECTOR,
    Param("max_chars", int, default=MAX_INLINE_CHARS, help="Truncate after this many characters (0 = no limit)"),
], page=True, readonly=True, primary="text")
def dom_text(ctx, selector, max_chars=MAX_INLINE_CHARS, tab=None):
    return _text_result("text", ctx.page(tab).text(selector), max_chars, None, {"selector": selector})


@action("dom.html", "Get the HTML of the first matching element.", [
    _SELECTOR,
    Param("inner", bool, default=False, help="Return innerHTML instead of outerHTML"),
    Param("max_chars", int, default=MAX_INLINE_CHARS, help="Truncate after this many characters (0 = no limit)"),
], page=True, readonly=True, primary="html")
def dom_html(ctx, selector, inner=False, max_chars=MAX_INLINE_CHARS, tab=None):
    return _text_result("html", ctx.page(tab).html(selector, inner), max_chars, None,
                        {"selector": selector})


@action("dom.attr", "Get an attribute (or DOM property such as value/checked) of an element.", [
    _SELECTOR,
    Param("name", required=True, positional=True, help="Attribute or property name, e.g. href, value"),
], page=True, readonly=True, primary="value")
def dom_attr(ctx, selector, name, tab=None):
    return {"selector": selector, "name": name, "value": ctx.page(tab).attr(selector, name)}


@action("dom.wait", "Wait until a selector is visible / attached / hidden / detached.", [
    _SELECTOR,
    Param("state", choices=SELECTOR_STATES, default="visible", help="State to wait for"),
    _TIMEOUT,
], page=True)
def dom_wait(ctx, selector, state="visible", timeout=DEFAULT_TIMEOUT, tab=None):
    return ctx.page(tab).wait_for_selector(selector, state, timeout)


@action("dom.click", "Click an element with a real mouse event.", [
    _SELECTOR,
    Param("button", choices=("left", "right", "middle"), default="left", help="Mouse button"),
    Param("count", int, default=1, help="Click count (2 = double click)"),
    Param("force", bool, default=False, help="Call element.click() instead (hidden or covered elements)"),
    Param("wait_nav", bool, default=False, help="Wait for the navigation the click triggers"),
    _TIMEOUT,
], page=True)
def dom_click(ctx, selector, button="left", count=1, force=False, wait_nav=False,
              timeout=DEFAULT_TIMEOUT, tab=None):
    return ctx.page(tab).click(selector, button, count, timeout, force, wait_nav)


@action("dom.hover", "Move the mouse over an element.", [_SELECTOR, _TIMEOUT], page=True)
def dom_hover(ctx, selector, timeout=DEFAULT_TIMEOUT, tab=None):
    return ctx.page(tab).hover(selector, timeout)


@action("dom.type", "Focus an input and type text into it.", [
    _SELECTOR,
    Param("text", required=True, positional=True, help="Text to type"),
    Param("clear", bool, default=True,
          help="Replace what is in the field (default); --no-clear appends instead"),
    Param("enter", bool, default=False, help="Press Enter afterwards"),
    Param("delay", float, default=0.0, help="Seconds between characters (human-like typing)"),
    _TIMEOUT,
], page=True)
def dom_type(ctx, selector, text, clear=True, enter=False, delay=0.0,
             timeout=DEFAULT_TIMEOUT, tab=None):
    return ctx.page(tab).type_text(selector, text, clear, enter, delay, timeout)


@action("dom.press", "Press a key such as Enter, Tab, Escape, ArrowDown or Control+A.", [
    Param("key", required=True, positional=True, help="Key name, optionally with modifiers"),
    Param("selector", help="Focus this element first"),
    _TIMEOUT,
], page=True)
def dom_press(ctx, key, selector=None, timeout=DEFAULT_TIMEOUT, tab=None):
    return ctx.page(tab).press(key, selector, timeout)


@action("dom.select", "Choose an option in a <select> element.", [
    _SELECTOR,
    Param("value", help="Option value"),
    Param("label", help="Option label (visible text)"),
    Param("index", int, help="Option index (0-based)"),
    _TIMEOUT,
], page=True)
def dom_select(ctx, selector, value=None, label=None, index=None, timeout=DEFAULT_TIMEOUT, tab=None):
    return ctx.page(tab).select_option(selector, value, label, index, timeout)


@action("dom.scroll", "Scroll to an element, to the top/bottom, or by an offset.", [
    Param("selector", help="Scroll this element into view"),
    Param("to", choices=("top", "bottom"), help="Scroll to the top or bottom of the page"),
    Param("x", float, default=0.0, help="Horizontal offset in pixels"),
    Param("y", float, default=0.0, help="Vertical offset in pixels"),
], page=True)
def dom_scroll(ctx, selector=None, to=None, x=0.0, y=0.0, tab=None):
    return ctx.page(tab).scroll(selector, to, x, y)


@action("dom.upload", "Attach local files to an <input type=file>.", [
    _SELECTOR,
    Param("file", required=True, multiple=True, positional=True, local=True,
          help="File(s) to attach"),
    _TIMEOUT,
], page=True)
def dom_upload(ctx, selector, file, timeout=DEFAULT_TIMEOUT, tab=None):
    paths = []
    for item in file:
        path = Path(item).expanduser().resolve()
        if not path.is_file():
            raise ValueError(f"File not found: {item}")
        paths.append(str(path))
    return ctx.page(tab).upload(selector, paths, timeout)


# ── js ───────────────────────────────────────────────────────────

@action("js.eval", "Evaluate a JavaScript expression in the page and return its value.", [
    Param("expression", required=True, positional=True,
          help="Expression; promises are awaited, the result must be JSON-serializable"),
    _TIMEOUT,
], page=True, primary="value")
def js_eval(ctx, expression, timeout=DEFAULT_TIMEOUT, tab=None):
    return {"value": ctx.page(tab).evaluate(expression, timeout=timeout)}


@action("js.run", "Run a JavaScript file (or code) as an async function body in the page.", [
    Param("file", positional=True, local=True, help="Path to a .js file"),
    Param("code", help="Inline code instead of a file; may use 'await' and 'return'"),
    Param("args", "json", help="JSON object available to the code as 'args'"),
    _TIMEOUT,
], page=True, primary="value")
def js_run(ctx, file=None, code=None, args=None, timeout=DEFAULT_TIMEOUT, tab=None):
    if bool(file) == bool(code):
        raise ValueError("js.run: provide exactly one of file or code")
    if args is not None and not isinstance(args, dict):
        raise ValueError("js.run: args must be a JSON object")
    source = _read_text(file, "script") if file else code
    return {"value": ctx.page(tab).run_function(source, args, timeout=timeout)}


# ── capture ──────────────────────────────────────────────────────

@action("capture.screenshot", "Take a screenshot of the viewport, the full page or one element.", [
    Param("output", positional=True, local=True,
          help="File to write (.png/.jpg/.webp). Omit to get base64 data."),
    Param("full_page", bool, default=False, help="Capture the whole scrollable page"),
    Param("selector", help="Capture only this element"),
    Param("format", choices=IMAGE_FORMATS + ("jpg",), help="Image format (default: from the file extension, else png)"),
    Param("quality", int, help="JPEG/WebP quality 0-100"),
], page=True)
def capture_screenshot(ctx, output=None, full_page=False, selector=None, format=None,
                       quality=None, tab=None):
    if not format and output:
        suffix = Path(output).suffix.lower().lstrip(".")
        format = {"jpg": "jpeg"}.get(suffix, suffix) if suffix in ("png", "jpg", "jpeg", "webp") else None
    image_format = {"jpg": "jpeg"}.get(format or "png", format or "png")
    data = ctx.page(tab).screenshot(full_page, selector, image_format, quality)
    result = {"format": image_format, "mime_type": _MIME[image_format], "bytes": len(data)}
    if output:
        result["output"] = _write_output(output, data)
    else:
        result["data_base64"] = base64.b64encode(data).decode("ascii")
    return result


@action("capture.pdf", "Print the page to PDF.", [
    Param("output", positional=True, local=True, help="File to write. Omit to get base64 data."),
    Param("landscape", bool, default=False, help="Landscape orientation"),
    Param("background", bool, default=True, help="Print background graphics"),
    Param("paper", choices=tuple(sorted(PAPER_SIZES)), default="a4", help="Paper size"),
    Param("scale", float, default=1.0, help="Scale factor 0.1-2.0"),
    Param("margin", float, help="Margin on every side, in inches"),
    Param("page_ranges", help="Pages to print, e.g. 1-3,5"),
], page=True)
def capture_pdf(ctx, output=None, landscape=False, background=True, paper="a4", scale=1.0,
                margin=None, page_ranges=None, tab=None):
    data = ctx.page(tab).pdf(landscape, background, paper, scale, page_ranges, margin)
    result = {"format": "pdf", "mime_type": _MIME["pdf"], "bytes": len(data)}
    if output:
        result["output"] = _write_output(output, data)
    else:
        result["data_base64"] = base64.b64encode(data).decode("ascii")
    return result


# ── cookies ──────────────────────────────────────────────────────

@action("cookie.list", "List cookies for the current page (or every site with --all).", [
    Param("all", bool, default=False, help="Include cookies of all sites in the profile"),
    Param("name", help="Only cookies with this name"),
], page=True, readonly=True)
def cookie_list(ctx, all=False, name=None, tab=None):
    cookies = ctx.page(tab).cookies(all)
    if name:
        cookies = [c for c in cookies if c.get("name") == name]
    return {"count": len(cookies), "cookies": cookies}


@action("cookie.set", "Set a cookie (defaults to the current page's URL).", [
    Param("name", required=True, positional=True, help="Cookie name"),
    Param("value", required=True, positional=True, help="Cookie value"),
    Param("url", help="URL the cookie belongs to (default: current page)"),
    Param("domain", help="Cookie domain"),
    Param("path", help="Cookie path"),
    Param("secure", bool, default=False, help="Secure cookie"),
    Param("http_only", bool, default=False, help="HttpOnly cookie"),
    Param("same_site", choices=("Strict", "Lax", "None"), help="SameSite attribute"),
    Param("expires", float, help="Expiry as a Unix timestamp (default: session cookie)"),
], page=True)
def cookie_set(ctx, name, value, url=None, domain=None, path=None, secure=False,
               http_only=False, same_site=None, expires=None, tab=None):
    cookie: dict[str, Any] = {"name": name, "value": value}
    for key, val in (("url", url), ("domain", domain), ("path", path),
                     ("sameSite", same_site), ("expires", expires)):
        if val is not None:
            cookie[key] = val
    if secure:
        cookie["secure"] = True
    if http_only:
        cookie["httpOnly"] = True
    ctx.page(tab).set_cookie(cookie)
    return {"set": True, "name": name}


@action("cookie.delete", "Delete cookies by name (for the current page, a URL or a domain).", [
    Param("name", required=True, positional=True, help="Cookie name"),
    Param("url", help="Delete for this URL (default: current page)"),
    Param("domain", help="Delete for this domain"),
], page=True)
def cookie_delete(ctx, name, url=None, domain=None, tab=None):
    ctx.page(tab).delete_cookies(name, url, domain)
    return {"deleted": True, "name": name}


@action("cookie.clear", "Delete every cookie in the browser profile.", page=True)
def cookie_clear(ctx, tab=None):
    ctx.page(tab).clear_cookies()
    return {"cleared": True}


@action("cookie.export", "Save all cookies to a JSON file (reuse a login later).", [
    Param("output", required=True, positional=True, local=True, help="JSON file to write"),
], page=True)
def cookie_export(ctx, output, tab=None):
    cookies = ctx.page(tab).cookies(True)
    path = _write_output(output, json.dumps(cookies, indent=2))
    try:
        os.chmod(path, 0o600)   # cookies are credentials
    except OSError:
        pass
    return {"output": path, "count": len(cookies)}


@action("cookie.import", "Load cookies from a JSON file written by 'cookie export'.", [
    Param("file", positional=True, local=True, help="JSON file with a list of cookies"),
    Param("cookies", "json", help="Cookie list given inline (scripts / HTTP API)"),
], page=True)
def cookie_import(ctx, file=None, cookies=None, tab=None):
    if (file is None) == (cookies is None):
        raise ValueError("cookie.import: provide exactly one of file or cookies")
    if file is not None:
        try:
            cookies = json.loads(_read_text(file, "cookie file"))
        except ValueError as exc:
            raise ValueError(f"Cookie file is not valid JSON: {exc}") from None
    if isinstance(cookies, dict) and isinstance(cookies.get("cookies"), list):
        cookies = cookies["cookies"]
    if not isinstance(cookies, list):
        raise ValueError("cookie.import: expected a JSON list of cookies")
    return {"imported": ctx.page(tab).set_cookies(cookies)}


# ── autorun ──────────────────────────────────────────────────────

def _store(ctx) -> autorun_mod.AutorunStore:
    return autorun_mod.AutorunStore(ctx.session.autorun_path)


def _autorun_changed(ctx) -> dict:
    """Refresh live registrations after the store changed."""
    ctx.close_page()   # the next attach re-registers the current script set
    session = ctx.session
    autorun_mod.ensure_injector(session)
    return {"injector_running": autorun_mod.injector_running(session)}


@action("autorun.add", "Register a user script that runs automatically on matching pages.", [
    Param("file", positional=True, local=True, help="Path to a .js file"),
    Param("code", help="Inline JavaScript instead of a file"),
    Param("name", help="Friendly name (unique)"),
    Param("match", multiple=True, help="URL glob to run on (repeatable; default: every URL), e.g. https://*.example.com/*"),
    Param("exclude", multiple=True, help="URL glob to skip (repeatable)"),
    Param("run_at", choices=autorun_mod.RUN_AT, default="end",
          help="start = before page scripts, end = DOM ready (default), idle = after load"),
    Param("all_frames", bool, default=False, help="Also run inside iframes"),
    Param("disabled", bool, default=False, help="Add the script without enabling it"),
    Param("replace", bool, default=False, help="Overwrite an existing script with the same name"),
])
def autorun_add(ctx, file=None, code=None, name=None, match=None, exclude=None, run_at="end",
                all_frames=False, disabled=False, replace=False):
    if bool(file) == bool(code):
        raise ValueError("autorun.add: provide exactly one of file or code")
    source = _read_text(file, "script") if file else code
    if name is None and file:
        name = Path(file).stem[:64]
    checked = False
    if ctx.session.is_running():
        error = ctx.page().check_syntax(autorun_mod.syntax_probe(source))
        if error:
            raise ValueError(f"Script has a syntax error and was not added: {error}")
        checked = True
    script = _store(ctx).add(
        source, name=name, match=match, exclude=exclude, run_at=run_at, all_frames=all_frames,
        enabled=not disabled, origin=str(Path(file).expanduser().resolve()) if file else None,
        replace=replace,
    )
    return {**autorun_mod.summarize(script), "syntax_checked": checked, **_autorun_changed(ctx)}


@action("autorun.list", "List registered auto-run scripts.", readonly=True)
def autorun_list(ctx):
    scripts = _store(ctx).list()
    return {"count": len(scripts),
            "injector_running": autorun_mod.injector_running(ctx.session),
            "scripts": [autorun_mod.summarize(s) for s in scripts]}


@action("autorun.show", "Show one auto-run script including its source.", [
    Param("script", required=True, positional=True, help="Script id or name"),
], readonly=True, primary="source")
def autorun_show(ctx, script):
    return autorun_mod.summarize(_store(ctx).find(script), with_source=True)


@action("autorun.remove", "Delete an auto-run script.", [
    Param("script", required=True, positional=True, help="Script id or name"),
])
def autorun_remove(ctx, script):
    removed = _store(ctx).remove(script)
    return {"removed": removed["id"], "name": removed.get("name"), **_autorun_changed(ctx)}


@action("autorun.enable", "Enable an auto-run script.", [
    Param("script", required=True, positional=True, help="Script id or name"),
])
def autorun_enable(ctx, script):
    return {**autorun_mod.summarize(_store(ctx).set_enabled(script, True)), **_autorun_changed(ctx)}


@action("autorun.disable", "Disable an auto-run script without deleting it.", [
    Param("script", required=True, positional=True, help="Script id or name"),
])
def autorun_disable(ctx, script):
    return {**autorun_mod.summarize(_store(ctx).set_enabled(script, False)), **_autorun_changed(ctx)}


@action("autorun.clear", "Delete every auto-run script.")
def autorun_clear(ctx):
    return {"removed": _store(ctx).clear(), **_autorun_changed(ctx)}
