"""Auto-run user scripts: JavaScript injected into every matching page load.

This is the "Tampermonkey" part of the harness. Scripts live in a per-session
JSON store and reach pages in two complementary ways:

1. Every command that attaches to a tab registers the enabled scripts with
   ``Page.addScriptToEvaluateOnNewDocument`` before doing anything else, so
   navigations made by that command always run them.
2. A small background *injector* process (``autorun watch``) stays attached to
   every tab — including tabs opened later — so scripts also run for
   navigations nobody is waiting on (link clicks, redirects, ``window.open``).
   It is started automatically while a browser is running and at least one
   script is enabled, and exits when the browser does.

A per-document guard makes double registration harmless: each script runs at
most once per document.

Changes are synchronous from the caller's point of view: commands that edit
the store wait until the injector reports (in ``<session>.state.json``) that it
applied them, so "disable, then reload" never races. The injector decides to
exit while holding the store lock, which is what makes "clear, then add"
safe: the add either happens before that decision (the injector stays) or
after it (the add sees ``exiting`` and starts a fresh injector).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from cli_anything.chrome.core.session import Session, _locked_save_json, load_json
from cli_anything.chrome.utils import chrome_backend as backend
from cli_anything.chrome.utils.cdp import CDPClosed, CDPConnection, CDPError, CDPTimeout

RUN_AT = ("start", "end", "idle")
MAX_SOURCE_BYTES = 2 * 1024 * 1024
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,63}$")
GUARD_PROPERTY = "__cliAnythingChromeAutorun"


# ── URL patterns ─────────────────────────────────────────────────

def glob_to_regex(pattern: str) -> str:
    """Convert a URL glob (``*`` = any characters) to an anchored regex source.

    ``*`` and ``<all_urls>`` match every URL.
    """
    if not isinstance(pattern, str) or not pattern.strip():
        raise ValueError("URL pattern must be a non-empty string")
    pattern = pattern.strip()
    if pattern in ("*", "<all_urls>"):
        return "^.*$"
    return "^" + ".*".join(re.escape(part) for part in pattern.split("*")) + "$"


def url_matches(url: str, match: list[str], exclude: Optional[list[str]] = None) -> bool:
    """Python mirror of the in-page matching. ``about:blank`` never matches."""
    if url in ("about:blank", "about:srcdoc", ""):
        return False
    if not any(re.match(glob_to_regex(p), url) for p in match):
        return False
    return not any(re.match(glob_to_regex(p), url) for p in (exclude or []))


def build_injection(script: dict) -> str:
    """Wrap a stored script into the source registered with Chrome."""
    include = [glob_to_regex(p) for p in (script.get("match") or ["*"])]
    exclude = [glob_to_regex(p) for p in (script.get("exclude") or [])]
    run_at = script.get("run_at", "end")
    label = json.dumps(script.get("name") or script["id"])
    # The user source is embedded verbatim (not eval'ed) so it also works on
    # pages whose Content-Security-Policy forbids eval / new Function.
    return (
        "(() => {\n"
        f"  const id = {json.dumps(script['id'])};\n"
        "  try {\n"
        f"    if (!{json.dumps(bool(script.get('all_frames')))} && window.top !== window) return;\n"
        "    const href = location.href;\n"
        # A popup's initial about:blank shares its window object with the page
        # it is about to load; running (and setting the guard) there would
        # make the real page look "already done".
        "    if (href === 'about:blank' || href === 'about:srcdoc') return;\n"
        f"    const include = {json.dumps(include)}, exclude = {json.dumps(exclude)};\n"
        "    if (!include.some((s) => new RegExp(s).test(href))) return;\n"
        "    if (exclude.some((s) => new RegExp(s).test(href))) return;\n"
        f"    if (!Object.prototype.hasOwnProperty.call(window, {json.dumps(GUARD_PROPERTY)})) {{\n"
        f"      Object.defineProperty(window, {json.dumps(GUARD_PROPERTY)}, {{value: Object.create(null)}});\n"
        "    }\n"
        f"    const seen = window[{json.dumps(GUARD_PROPERTY)}];\n"
        "    if (seen[id]) return;\n"
        "    seen[id] = true;\n"
        "  } catch (e) { return; }\n"
        "  const run = () => {\n"
        "    try {\n"
        "      (function () {\n"
        f"{script['source']}\n"
        "      })();\n"
        f"    }} catch (e) {{ console.error('[cli-anything-chrome autorun ' + {label} + ']', e); }}\n"
        "  };\n"
        f"  const when = {json.dumps(run_at)};\n"
        "  if (when === 'start') run();\n"
        "  else if (when === 'idle') {\n"
        "    if (document.readyState === 'complete') run(); else window.addEventListener('load', run, {once: true});\n"
        "  } else if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', run, {once: true});\n"
        "  else run();\n"
        "})();\n"
        f"//# sourceURL=cli-anything-autorun/{script['id']}.js\n"
    )


def syntax_probe(source: str) -> str:
    """Source to compile-check: the user code in the same wrapper shape."""
    return "(function () {\n" + source + "\n})"


# ── store ────────────────────────────────────────────────────────

class AutorunStore:
    """File-backed list of auto-run scripts for one session."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.state_path = self.path.with_name(self.path.stem + ".state.json")
        self._lock_path = self.path.with_name(self.path.stem + ".store.lock")
        self._lock_depth = 0

    @contextmanager
    def locked(self):
        """Exclusive cross-process lock for read-modify-write (re-entrant per instance)."""
        if self._lock_depth:
            self._lock_depth += 1
            try:
                yield
            finally:
                self._lock_depth -= 1
            return
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._lock_path, "a+") as handle:
            locked = False
            try:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                locked = True
            except (ImportError, OSError):
                pass                              # Windows / unsupported FS: proceed unlocked
            self._lock_depth = 1
            try:
                yield
            finally:
                self._lock_depth = 0
                if locked:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    # -- injector state (written by the injector, read by commands) --

    def read_state(self) -> dict:
        state = load_json(self.state_path, {})
        return state if isinstance(state, dict) else {}

    def write_state(self, **fields) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        _locked_save_json(self.state_path, fields)

    def _load(self) -> list[dict]:
        with self.locked():           # never observe a half-written store
            data = load_json(self.path, {})
        scripts = data.get("scripts", []) if isinstance(data, dict) else []
        return [s for s in scripts if isinstance(s, dict) and s.get("id") and "source" in s]

    def _save(self, scripts: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _locked_save_json(self.path, {"version": 1, "scripts": scripts}, indent=2)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def list(self) -> list[dict]:
        return self._load()

    def enabled(self) -> list[dict]:
        return [s for s in self._load() if s.get("enabled", True)]

    def injections(self) -> list[str]:
        return [build_injection(s) for s in self.enabled()]

    def fingerprint(self) -> str:
        """Changes whenever the set of enabled scripts (or their content) changes."""
        digest = hashlib.sha256()
        for script in self.enabled():
            digest.update(json.dumps(
                [script["id"], script.get("sha256"), script.get("match"), script.get("exclude"),
                 script.get("run_at"), script.get("all_frames")], sort_keys=True).encode())
        return digest.hexdigest()

    def find(self, ref: str) -> dict:
        scripts = self._load()
        for script in scripts:
            if script["id"] == ref:
                return script
        named = [s for s in scripts if s.get("name") == ref]
        if len(named) == 1:
            return named[0]
        if len(named) > 1:
            raise ValueError(f"Several scripts are named {ref!r}; use the id instead")
        raise ValueError(f"No auto-run script with id or name {ref!r}")

    def add(self, source: str, name: Optional[str] = None, match: Optional[list[str]] = None,
            exclude: Optional[list[str]] = None, run_at: str = "end",
            all_frames: bool = False, enabled: bool = True,
            origin: Optional[str] = None, replace: bool = False) -> dict:
        if not isinstance(source, str) or not source.strip():
            raise ValueError("Script source is empty")
        if len(source.encode("utf-8")) > MAX_SOURCE_BYTES:
            raise ValueError(f"Script is larger than {MAX_SOURCE_BYTES // 1024} KiB")
        if run_at not in RUN_AT:
            raise ValueError(f"run_at must be one of {', '.join(RUN_AT)}")
        match = [m for m in (match or ["*"]) if m]
        exclude = [m for m in (exclude or []) if m]
        for pattern in match + exclude:
            glob_to_regex(pattern)
        if name is not None and not _NAME_RE.match(name):
            raise ValueError("Script name must be 1-64 characters: letters, digits, space, '_', '-', '.'")

        with self.locked():
            scripts = self._load()
            existing = next((s for s in scripts if name and s.get("name") == name), None)
            if existing and not replace:
                raise ValueError(f"A script named {name!r} already exists (id {existing['id']}); "
                                 "pass --replace to overwrite it")
            script = {
                "id": existing["id"] if existing else uuid.uuid4().hex[:8],
                "name": name,
                "match": match,
                "exclude": exclude,
                "run_at": run_at,
                "all_frames": bool(all_frames),
                "enabled": bool(enabled),
                "sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
                "origin": origin,
                "added_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "source": source,
            }
            if existing:
                scripts = [script if s["id"] == existing["id"] else s for s in scripts]
            else:
                scripts.append(script)
            self._save(scripts)
            return script

    def remove(self, ref: str) -> dict:
        with self.locked():
            target = self.find(ref)
            self._save([s for s in self._load() if s["id"] != target["id"]])
            return target

    def set_enabled(self, ref: str, enabled: bool) -> dict:
        with self.locked():
            target = self.find(ref)
            scripts = self._load()
            for script in scripts:
                if script["id"] == target["id"]:
                    script["enabled"] = bool(enabled)
                    target = script
            self._save(scripts)
            return target

    def clear(self) -> int:
        with self.locked():
            count = len(self._load())
            self._save([])
            return count


def summarize(script: dict, with_source: bool = False) -> dict:
    """Public view of a stored script (source omitted unless asked for)."""
    out = {k: script.get(k) for k in
           ("id", "name", "enabled", "match", "exclude", "run_at", "all_frames", "origin", "added_at")}
    out["bytes"] = len(script.get("source", "").encode("utf-8"))
    out["sha256"] = (script.get("sha256") or "")[:12]
    if with_source:
        out["source"] = script.get("source", "")
    return out


# ── background injector ──────────────────────────────────────────

class AutorunInjector:
    """Keeps enabled scripts registered on every tab of a running browser."""

    AUTO_ATTACH = {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True}
    FRAME_TYPES = ("page", "iframe")

    def __init__(self, session_name: str, home: Optional[Path] = None,
                 log: Optional[Callable[[str], None]] = None):
        self.session_name = session_name
        self.home = home
        self._log = log or (lambda message: None)
        self._registered: dict[str, list[str]] = {}   # CDP sessionId -> script identifiers
        self._targets: dict[str, str] = {}            # targetId -> CDP sessionId
        self._fingerprint = ""
        self._filter_supported = True

    def log(self, message: str) -> None:
        self._log(f"{datetime.now().strftime('%H:%M:%S')} {message}")

    # -- per-target work --

    def _register(self, conn: CDPConnection, sid: str, sources: list[str]) -> None:
        for identifier in self._registered.get(sid, []):
            try:
                conn.send("Page.removeScriptToEvaluateOnNewDocument",
                          {"identifier": identifier}, session_id=sid, timeout=5)
            except (CDPError, CDPTimeout):
                pass
        if sid not in self._registered:
            # Chrome only evaluates new-document scripts while the Page agent is on.
            conn.send("Page.enable", session_id=sid, timeout=5)
        identifiers = []
        for source in sources:
            result = conn.send("Page.addScriptToEvaluateOnNewDocument",
                               {"source": source}, session_id=sid, timeout=5)
            identifiers.append(result.get("identifier"))
        self._registered[sid] = [i for i in identifiers if i]

    def _auto_attach(self, conn: CDPConnection, session_id: Optional[str] = None) -> None:
        params = dict(self.AUTO_ATTACH)
        if self._filter_supported:
            params["filter"] = [{"type": t, "exclude": False} for t in self.FRAME_TYPES] + [{"exclude": True}]
        try:
            conn.send("Target.setAutoAttach", params, session_id=session_id, timeout=5)
        except CDPError:
            if not self._filter_supported:
                raise
            self._filter_supported = False       # older Chrome: no filter support
            conn.send("Target.setAutoAttach", dict(self.AUTO_ATTACH), session_id=session_id, timeout=5)

    def _on_attached(self, conn: CDPConnection, params: dict, sources: list[str]) -> None:
        sid = params.get("sessionId")
        info = params.get("targetInfo", {})
        try:
            if info.get("type") in self.FRAME_TYPES:
                self._targets[info.get("targetId", "")] = sid
                self._register(conn, sid, sources)
                self._auto_attach(conn, sid)     # out-of-process iframes of this page
        except (CDPError, CDPTimeout) as exc:
            self.log(f"could not set up target {info.get('targetId', '?')[:8]}: {exc}")
        finally:
            # Never leave a new tab paused, whatever happened above.
            if params.get("waitingForDebugger"):
                conn.send_nowait("Runtime.runIfWaitingForDebugger", session_id=sid)

    def _on_navigated(self, conn: CDPConnection, event: dict, scripts: list[dict]) -> None:
        """Fallback for documents Chrome did not run new-document scripts in.

        The first navigation of a ``window.open`` popup reuses the popup's
        initial window object, and Chrome skips new-document scripts for it.
        Evaluating the same wrapped source here covers that case; everywhere
        else the per-document guard turns it into a no-op.
        """
        sid = event.get("sessionId")
        frame = event.get("params", {}).get("frame", {})
        if not sid or sid not in self._registered or frame.get("parentId"):
            return
        url = frame.get("url", "") + frame.get("urlFragment", "")
        for script in scripts:
            try:
                if url_matches(url, script.get("match") or ["*"], script.get("exclude")):
                    conn.send_nowait("Runtime.evaluate",
                                     {"expression": build_injection(script)}, session_id=sid)
            except ValueError:
                pass

    def _on_detached(self, params: dict) -> None:
        sid = params.get("sessionId")
        self._registered.pop(sid, None)
        for target_id, known in list(self._targets.items()):
            if known == sid:
                del self._targets[target_id]

    # -- main loop --

    POLL_SECONDS = 0.2

    def _report(self, store: "AutorunStore", exiting: bool = False) -> None:
        store.write_state(pid=os.getpid(), applied=self._fingerprint, exiting=exiting,
                          at=datetime.now(timezone.utc).isoformat(timespec="seconds"))

    def _may_exit(self, store: "AutorunStore") -> bool:
        """Decide to exit because nothing is enabled, atomically with store edits."""
        with store.locked():
            if store.enabled():
                return False
            self._fingerprint = store.fingerprint()
            self._report(store, exiting=True)
            return True

    def _serve(self, session: Session, store: "AutorunStore", should_stop: Callable[[], bool],
               exit_when_empty: bool) -> str:
        host, port = session.host, session.port
        self._registered.clear()
        self._targets.clear()
        fingerprint = store.fingerprint()
        scripts = store.enabled()
        sources = [build_injection(script) for script in scripts]
        with CDPConnection(backend.browser_ws_url(host, port), timeout=10) as conn:
            self._auto_attach(conn)
            conn.pump(0.2)  # Chrome announces already-open tabs right away
            for event in conn.take_events("Target.attachedToTarget"):
                self._on_attached(conn, event.get("params", {}), sources)
            # Belt and braces: attach to any page auto-attach did not report.
            for info in conn.send("Target.getTargets").get("targetInfos", []):
                if info.get("type") == "page" and info.get("targetId") not in self._targets:
                    try:
                        conn.send("Target.attachToTarget",
                                  {"targetId": info["targetId"], "flatten": True}, timeout=5)
                    except (CDPError, CDPTimeout):
                        pass
            conn.pump(0.05)
            for event in conn.take_events("Target.attachedToTarget"):
                self._on_attached(conn, event.get("params", {}), sources)
            self._fingerprint = fingerprint
            self._report(store)
            self.log(f"attached to browser at {host}:{port}; {len(sources)} script(s) active")

            last_check = 0.0
            while not should_stop():
                event = conn.next_event(self.POLL_SECONDS)
                if event is not None:
                    method = event.get("method")
                    if method == "Target.attachedToTarget":
                        self._on_attached(conn, event.get("params", {}), sources)
                    elif method == "Target.detachedFromTarget":
                        self._on_detached(event.get("params", {}))
                    elif method == "Page.frameNavigated":
                        self._on_navigated(conn, event, scripts)
                if time.monotonic() - last_check >= self.POLL_SECONDS:
                    last_check = time.monotonic()
                    fingerprint = store.fingerprint()
                    if fingerprint != self._fingerprint:
                        scripts = store.enabled()
                        sources = [build_injection(script) for script in scripts]
                        for sid in list(self._registered):
                            try:
                                self._register(conn, sid, sources)
                            except (CDPError, CDPTimeout):
                                pass
                        self._fingerprint = fingerprint
                        self._report(store)
                        self.log(f"scripts changed; {len(sources)} script(s) active")
                    if exit_when_empty and not sources and self._may_exit(store):
                        return "no-scripts"
        return "stopped"

    def run(self, should_stop: Optional[Callable[[], bool]] = None,
            exit_when_empty: bool = True) -> str:
        """Run until the browser goes away. Returns the reason for stopping."""
        should_stop = should_stop or (lambda: False)
        misses = 0
        while not should_stop():
            session = Session(self.session_name, home=self.home)
            store = AutorunStore(session.autorun_path)
            if not session.is_running():
                misses += 1
                if misses >= 3:
                    self.log("browser is gone; exiting")
                    return "browser-gone"
                time.sleep(0.5)
                continue
            misses = 0
            if exit_when_empty and self._may_exit(store):
                self.log("no enabled scripts; exiting")
                return "no-scripts"
            try:
                reason = self._serve(session, store, should_stop, exit_when_empty)
                if reason == "no-scripts":
                    self.log("no enabled scripts; exiting")
                return reason
            except (CDPClosed, CDPTimeout, CDPError, RuntimeError) as exc:
                self.log(f"connection lost ({exc}); retrying")
                time.sleep(0.5)
        return "stopped"


def _acquire_single_instance(lock_path: Path, wait: float = 5.0):
    """Return an open handle holding an exclusive lock, or None when taken.

    Waits a little: a previous injector may be in the middle of exiting.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+")
    try:
        import fcntl
    except ImportError:      # Windows: no flock; allow (duplicates are harmless)
        return handle
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return handle
        except OSError:
            if time.monotonic() >= deadline:
                handle.close()
                return None
            time.sleep(0.05)


def run_injector(session_name: str, home: Optional[Path] = None,
                 log: Optional[Callable[[str], None]] = None,
                 exit_when_empty: bool = True,
                 should_stop: Optional[Callable[[], bool]] = None) -> str:
    """Foreground entry point used by ``autorun watch``."""
    session = Session(session_name, home=home)
    store = AutorunStore(session.autorun_path)
    lock = _acquire_single_instance(session.home / "autorun" / f"{session.name}.lock")
    if lock is None:
        return "already-running"
    try:
        return AutorunInjector(session_name, home=home, log=log).run(
            should_stop=should_stop, exit_when_empty=exit_when_empty)
    finally:
        try:
            state = store.read_state()
            if state.get("pid") == os.getpid() and not state.get("exiting"):
                store.write_state(**{**state, "exiting": True})
        finally:
            lock.close()


def injector_disabled() -> bool:
    return os.environ.get("CLI_ANYTHING_CHROME_NO_INJECTOR", "").strip().lower() in ("1", "true", "yes")


def _live_state(store: AutorunStore) -> Optional[dict]:
    state = store.read_state()
    if state.get("exiting") or not backend.pid_alive(state.get("pid")):
        return None
    return state


def injector_running(session: Session) -> bool:
    return _live_state(AutorunStore(session.autorun_path)) is not None


def _spawn_injector(session: Session):
    env = dict(os.environ)
    env["CLI_ANYTHING_CHROME_HOME"] = str(session.home)
    # Make sure the child can import this package even when it is run from a
    # source checkout that is not installed.
    package_root = str(Path(__file__).resolve().parents[3])
    env["PYTHONPATH"] = os.pathsep.join(
        [package_root] + [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p])
    return backend.spawn_detached(
        [sys.executable, "-m", "cli_anything.chrome", "--session", session.name, "autorun", "watch"],
        log_path=str(session.injector_log_path), env=env,
    )


def ensure_injector(session: Session, wait: float = 6.0) -> bool:
    """Bring the background injector in line with the store.

    Starts it when scripts are enabled and a browser is running, then waits
    (up to ``wait`` seconds) until it reports having applied the current set of
    scripts. Returns True when the injector is running and in sync.
    """
    if injector_disabled():
        return False
    store = AutorunStore(session.autorun_path)
    session.reload()
    if not session.is_running():
        return False
    spawned = None
    deadline = time.monotonic() + wait
    while True:
        wanted = store.fingerprint()
        state = _live_state(store)
        if state is None:
            if not store.enabled():
                return False                       # nothing to inject, nothing running
            if spawned is None or spawned.poll() is not None:
                spawned = _spawn_injector(session)
        elif state.get("applied") == wanted:
            return True
        if time.monotonic() >= deadline:
            return state is not None
        time.sleep(0.05)


def stop_injector(session: Session) -> None:
    store = AutorunStore(session.autorun_path)
    state = store.read_state()
    pid = state.get("pid")
    if pid and not state.get("exiting") and backend.pid_alive(pid):
        backend.terminate_pid(pid, grace=2.0)
    if state:
        store.write_state(**{**state, "exiting": True})
