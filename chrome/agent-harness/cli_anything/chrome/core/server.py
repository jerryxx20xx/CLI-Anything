"""HTTP API: Chrome as a local web service.

Routes (JSON in, JSON out)::

    GET  /health                         liveness probe (no auth)
    GET  /v1/actions                     every action with its parameters
    POST /v1/<group>/<command>           run an action, body = its parameters
    GET  /v1/<group>/<command>?k=v       same, for read-only actions
    POST /v1/script/run                  run an inline script {"script": {...}, "vars": {...}}
    GET  /v1/scripts                     scripts available in --scripts-dir
    POST /v1/scripts/<name>/run          run a stored script {"vars": {...}}

Responses are ``{"ok": true, "result": ...}`` or
``{"ok": false, "error": {"type": ..., "message": ...}}``.

Security model:

* Bearer-token auth is on by default (``Authorization: Bearer <token>`` or
  ``X-API-Key``). ``--no-auth`` is only accepted on a loopback bind, and then
  the ``Host`` header must be a loopback name (DNS-rebinding defence).
* Bodies must be ``Content-Type: application/json``, so a web page cannot
  drive the API with a simple cross-site form post. No CORS headers are sent.
* Parameters that touch the host (file paths, Chrome executable, extra
  flags) are refused unless the server runs with ``--allow-local-params``.
  Scripts stored in ``--scripts-dir`` are operator-owned and exempt.
"""

from __future__ import annotations

import base64
import hmac
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qsl, urlparse

from cli_anything.chrome import __version__
from cli_anything.chrome.core import script as script_mod
from cli_anything.chrome.core.actions import (
    ACTIONS, ActionContext, describe_actions, get_action, prepare_params,
)
from cli_anything.chrome.core.session import Session
from cli_anything.chrome.utils.security import validate_name
from cli_anything.chrome.utils.errors import classify

MAX_BODY_BYTES = 10 * 1024 * 1024
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
SCRIPT_SUFFIXES = (".json", ".yaml", ".yml")


class ApiError(Exception):
    def __init__(self, status: int, kind: str, message: str):
        super().__init__(message)
        self.status = status
        self.kind = kind
        self.message = message


def is_loopback(host: str) -> bool:
    return host.strip("[]").lower() in LOOPBACK_HOSTS


def host_only(header: Optional[str]) -> str:
    """Strip the port from a Host header value (IPv6 literals keep no brackets)."""
    value = (header or "").strip()
    if value.startswith("["):
        return value[1:].split("]", 1)[0]
    return value.rsplit(":", 1)[0] if ":" in value else value


def error_status(exc: Exception) -> tuple[int, str]:
    """Map an exception from an action to (HTTP status, error type)."""
    if isinstance(exc, ApiError):
        return exc.status, exc.kind
    return classify(exc)


class ChromeApi:
    """Transport-independent request handling (also used directly by tests)."""

    def __init__(self, session_name: str = "default", token: Optional[str] = None,
                 allow_local_params: bool = False, scripts_dir: Optional[str] = None,
                 home: Optional[Path] = None):
        self.session_name = session_name
        self.token = token
        self.allow_local_params = allow_local_params
        self.scripts_dir = Path(scripts_dir).expanduser().resolve() if scripts_dir else None
        self.home = home
        self.started = time.time()
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    # -- helpers --

    def _session(self) -> Session:
        return Session(self.session_name, home=self.home)

    def _lock(self, key: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(key, threading.Lock())

    def authorized(self, headers) -> bool:
        if not self.token:
            return True
        supplied = headers.get("X-API-Key") or ""
        auth = headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            supplied = auth[7:].strip()
        return bool(supplied) and hmac.compare_digest(supplied.encode(), self.token.encode())

    # -- operations --

    def run_action(self, name: str, params: dict) -> Any:
        spec = get_action(name)
        kwargs = prepare_params(spec, params, allow_local=self.allow_local_params)
        ctx = ActionContext(self._session())
        try:
            # Serialize work per tab; browser-level actions share one lock.
            key = "browser"
            if spec.page:
                key = "tab:" + ctx.resolve_target(kwargs.get("tab"))
            with self._lock(key):
                return spec.func(ctx, **kwargs)
        finally:
            ctx.close()

    def run_script(self, script: Any, variables: Optional[dict], allow_local: bool,
                   script_dir: Optional[str] = None, tab: Optional[str] = None) -> dict:
        if variables is not None and not isinstance(variables, dict):
            raise ValueError("'vars' must be an object")
        ctx = ActionContext(self._session(), tab=tab, capture_console=True)
        try:
            runner = script_mod.ScriptRunner(ctx, script, variables, allow_local=allow_local,
                                             script_dir=script_dir)
            key = "browser"
            if ctx.session.is_running():
                key = "tab:" + ctx.resolve_target()
            with self._lock(key):
                return runner.run()
        finally:
            ctx.close()

    def list_scripts(self) -> list[dict]:
        if not self.scripts_dir or not self.scripts_dir.is_dir():
            return []
        found = []
        for path in sorted(self.scripts_dir.iterdir()):
            if path.is_file() and path.suffix.lower() in SCRIPT_SUFFIXES:
                entry: dict[str, Any] = {"name": path.stem, "file": path.name}
                try:
                    script = script_mod.load_script(str(path))
                    entry["description"] = script.get("description")
                    entry["steps"] = len(script.get("steps") or [])
                    entry["vars"] = sorted((script.get("vars") or {}).keys())
                except script_mod.ScriptError as exc:
                    entry["error"] = str(exc)
                found.append(entry)
        return found

    def stored_script_path(self, name: str) -> Path:
        if not self.scripts_dir:
            raise ApiError(404, "not_found", "No scripts directory configured (--scripts-dir)")
        try:
            validate_name(name, "script name")
        except ValueError as exc:
            raise ApiError(400, "invalid_request", str(exc)) from None
        for suffix in SCRIPT_SUFFIXES:
            candidate = (self.scripts_dir / f"{name}{suffix}").resolve()
            if candidate.is_file() and candidate.parent == self.scripts_dir:
                return candidate
        raise ApiError(404, "not_found", f"No stored script named {name!r}")

    # -- routing --

    def handle(self, method: str, raw_path: str, headers, body: Optional[bytes]) -> tuple[int, Any]:
        """Return (status, payload). Payload is a dict, or (bytes, mime) for raw output."""
        parsed = urlparse(raw_path)
        path = parsed.path.rstrip("/") or "/"
        query = dict(parse_qsl(parsed.query, keep_blank_values=True))

        if path == "/health":
            return 200, {"ok": True, "service": "cli-anything-chrome", "version": __version__}
        if not self.authorized(headers):
            raise ApiError(401, "unauthorized", "Missing or invalid API token "
                           "(send 'Authorization: Bearer <token>')")

        payload: dict = {}
        if method == "POST":
            content_type = (headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if body:
                if content_type != "application/json":
                    raise ApiError(415, "unsupported_media_type",
                                   "Send the body as Content-Type: application/json")
                try:
                    payload = json.loads(body.decode("utf-8"))
                except (ValueError, UnicodeDecodeError) as exc:
                    raise ApiError(400, "invalid_json", f"Body is not valid JSON: {exc}") from None
                if not isinstance(payload, dict):
                    raise ApiError(400, "invalid_request", "Body must be a JSON object")
        elif method != "GET":
            raise ApiError(405, "method_not_allowed", f"{method} is not supported")

        parts = [p for p in path.split("/") if p]
        if not parts or parts[0] != "v1":
            raise ApiError(404, "not_found", f"Unknown path {path}. See GET /v1/actions")
        parts = parts[1:]

        if parts in ([], ["actions"]):
            return 200, {"ok": True, "result": {
                "version": __version__, "session": self.session_name,
                "local_params_allowed": self.allow_local_params,
                "actions": describe_actions(),
            }}

        if parts == ["scripts"] and method == "GET":
            return 200, {"ok": True, "result": {"scripts": self.list_scripts()}}

        if parts == ["script", "run"]:
            if method != "POST":
                raise ApiError(405, "method_not_allowed", "Use POST")
            script = payload.get("script")
            if script is None and "steps" in payload:
                script = {k: payload[k] for k in ("name", "steps", "defaults") if k in payload}
            if script is None:
                raise ApiError(400, "invalid_request", "Body needs 'script' (or 'steps')")
            report = self.run_script(script, payload.get("vars"), self.allow_local_params,
                                     tab=payload.get("tab"))
            return 200, {"ok": report["ok"], "result": report}

        if len(parts) == 3 and parts[0] == "scripts" and parts[2] == "run":
            if method != "POST":
                raise ApiError(405, "method_not_allowed", "Use POST")
            source = self.stored_script_path(parts[1])
            script = script_mod.load_script(str(source))
            # Stored scripts are operator-owned, so local parameters are allowed.
            report = self.run_script(script, payload.get("vars"), True,
                                     script_dir=str(source.parent), tab=payload.get("tab"))
            return 200, {"ok": report["ok"], "result": report}

        if len(parts) == 2:
            name = f"{parts[0]}.{parts[1].replace('-', '_')}"
            if name not in ACTIONS:
                raise ApiError(404, "not_found", f"Unknown action {name!r}. See GET /v1/actions")
            spec = ACTIONS[name]
            if method == "GET":
                if not spec.readonly:
                    raise ApiError(405, "method_not_allowed",
                                   f"{name} changes state; use POST")
                payload = query
            result = self.run_action(name, payload)
            accept = (headers.get("Accept") or "").lower()
            if isinstance(result, dict) and result.get("data_base64") and \
                    accept.startswith(("image/", "application/pdf")):
                return 200, (base64.b64decode(result["data_base64"]), result.get("mime_type"))
            return 200, {"ok": True, "result": result}

        raise ApiError(404, "not_found", f"Unknown path {path}. See GET /v1/actions")


def make_handler(api: ChromeApi, enforce_loopback_host: bool, quiet: bool = False):
    class Handler(BaseHTTPRequestHandler):
        server_version = "cli-anything-chrome/" + __version__
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # noqa: N802 - stdlib name
            if not quiet:
                super().log_message(fmt, *args)

        def _send(self, status: int, payload: Any) -> None:
            if isinstance(payload, tuple):
                data, mime = payload
            else:
                data = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
                mime = "application/json; charset=utf-8"
            self.send_response(status)
            self.send_header("Content-Type", mime or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def _fail(self, status: int, kind: str, message: str) -> None:
            self._send(status, {"ok": False, "error": {"type": kind, "message": message}})

        def _dispatch(self, method: str) -> None:
            try:
                if enforce_loopback_host and not is_loopback(host_only(self.headers.get("Host"))):
                    raise ApiError(403, "forbidden", "Host header must be a loopback name")
                body = None
                if method == "POST":
                    try:
                        length = int(self.headers.get("Content-Length") or 0)
                    except ValueError:
                        raise ApiError(400, "invalid_request", "Bad Content-Length") from None
                    if length > MAX_BODY_BYTES:
                        self.close_connection = True
                        raise ApiError(413, "payload_too_large",
                                       f"Body is larger than {MAX_BODY_BYTES} bytes")
                    body = self.rfile.read(length) if length > 0 else b""
                status, payload = api.handle(method, self.path, self.headers, body)
                self._send(status, payload)
            except Exception as exc:  # the server must answer every request
                status, kind = error_status(exc)
                self._fail(status, kind, str(exc) or type(exc).__name__)

        def do_GET(self):  # noqa: N802
            self._dispatch("GET")

        def do_POST(self):  # noqa: N802
            self._dispatch("POST")

        def do_PUT(self):  # noqa: N802
            self._fail(405, "method_not_allowed", "Use GET or POST")

        do_DELETE = do_PATCH = do_PUT  # noqa: N815

        def do_OPTIONS(self):  # noqa: N802
            # No CORS: browsers must not be able to call this API cross-origin.
            self._fail(405, "method_not_allowed", "CORS preflight is not supported")

    return Handler


def generate_token() -> str:
    return secrets.token_urlsafe(32)


def create_server(host: str = "127.0.0.1", port: int = 8787, session_name: str = "default",
                  token: Optional[str] = None, no_auth: bool = False,
                  allow_local_params: bool = False, scripts_dir: Optional[str] = None,
                  home: Optional[Path] = None, quiet: bool = False):
    """Build (server, api, token). Call ``server.serve_forever()`` to run it."""
    loopback = is_loopback(host)
    if no_auth:
        if not loopback:
            raise ValueError("--no-auth is only allowed when binding to 127.0.0.1/localhost")
        token = None
    elif not token:
        token = generate_token()
    if token is not None and len(token) < 16:
        raise ValueError("API token must be at least 16 characters")
    if scripts_dir and not Path(scripts_dir).expanduser().is_dir():
        raise ValueError(f"Scripts directory not found: {scripts_dir}")
    api = ChromeApi(session_name, token=token, allow_local_params=allow_local_params,
                    scripts_dir=scripts_dir, home=home)
    handler = make_handler(api, enforce_loopback_host=bool(no_auth), quiet=quiet)

    class Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    try:
        server = Server((host, int(port)), handler)
    except OSError as exc:
        raise RuntimeError(f"Cannot listen on {host}:{port}: {exc}") from exc
    return server, api, token


__all__ = [
    "ApiError", "ChromeApi", "create_server", "error_status", "generate_token",
    "host_only", "is_loopback", "make_handler",
]
