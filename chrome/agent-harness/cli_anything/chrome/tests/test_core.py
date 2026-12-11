"""Unit tests for cli-anything-chrome.

No browser is needed: everything here runs against synthetic data, a fake
WebSocket, or the pure-Python layers (validation, registry, script engine,
HTTP routing).
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
import types
import urllib.error
import urllib.request

import pytest
from click.testing import CliRunner

from cli_anything.chrome import __version__
from cli_anything.chrome.core import actions as actions_mod
from cli_anything.chrome.core import autorun as autorun_mod
from cli_anything.chrome.core import script as script_mod
from cli_anything.chrome.core import server as server_mod
from cli_anything.chrome.core.actions import (
    ACTIONS, Action, ActionContext, GROUP_HELP, Param, describe_actions, get_action,
    prepare_params,
)
from cli_anything.chrome.core.page import js_call, parse_key
from cli_anything.chrome.core.session import Session, home_dir
from cli_anything.chrome.utils import cdp as cdp_mod
from cli_anything.chrome.utils import chrome_backend as backend
from cli_anything.chrome.utils import errors, security


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Every test gets its own state directory and a clean environment."""
    home = tmp_path / "home"
    monkeypatch.setenv("CLI_ANYTHING_CHROME_HOME", str(home))
    for var in ("CLI_ANYTHING_CHROME_ALLOWED_SCHEMES", "CLI_ANYTHING_CHROME_BLOCK_PRIVATE",
                "CLI_ANYTHING_CHROME_SESSION", "CLI_ANYTHING_CHROME_TOKEN",
                "CLI_ANYTHING_CHROME_NO_SANDBOX"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CLI_ANYTHING_CHROME_NO_INJECTOR", "1")
    return home


# ── security ─────────────────────────────────────────────────────

class TestUrlValidation:
    @pytest.mark.parametrize("url", [
        "https://example.com", "http://example.com/a?b=c#d", "about:blank",
        "http://127.0.0.1:8080/", "  https://example.com  ",
    ])
    def test_allowed(self, url):
        assert security.validate_url(url) == url.strip()

    @pytest.mark.parametrize("url,fragment", [
        ("javascript:alert(1)", "Blocked URL scheme: javascript"),
        ("JavaScript:alert(1)", "Blocked URL scheme: javascript"),
        ("chrome://settings", "Blocked URL scheme: chrome"),
        ("devtools://devtools/bundled/inspector.html", "Blocked URL scheme"),
        ("file:///etc/passwd", "not allowed"),
        ("data:text/html,<h1>x</h1>", "not allowed"),
        ("ftp://example.com", "not allowed"),
        ("example.com", "no scheme"),
        ("", "non-empty"),
        ("http://", "no host"),
        ("https://exa\nmple.com", "control characters"),
    ])
    def test_rejected(self, url, fragment):
        with pytest.raises(ValueError, match=fragment):
            security.validate_url(url)

    def test_non_string_rejected(self):
        with pytest.raises(ValueError):
            security.validate_url(None)

    def test_file_scheme_opt_in(self, monkeypatch):
        monkeypatch.setenv("CLI_ANYTHING_CHROME_ALLOWED_SCHEMES", "http, https, FILE")
        assert security.validate_url("file:///tmp/x.html") == "file:///tmp/x.html"

    def test_javascript_never_allowed_even_when_listed(self, monkeypatch):
        monkeypatch.setenv("CLI_ANYTHING_CHROME_ALLOWED_SCHEMES", "http,javascript")
        with pytest.raises(ValueError, match="Blocked URL scheme"):
            security.validate_url("javascript:1")

    @pytest.mark.parametrize("url", [
        "http://localhost/", "http://127.0.0.1/", "http://10.1.2.3/", "http://192.168.1.1/",
        "http://172.16.0.9/", "http://169.254.169.254/latest/meta-data", "http://[::1]/",
        "http://0.0.0.0/", "http://app.localhost/",
    ])
    def test_private_networks_blocked_on_request(self, monkeypatch, url):
        monkeypatch.setenv("CLI_ANYTHING_CHROME_BLOCK_PRIVATE", "1")
        with pytest.raises(ValueError, match="Private network"):
            security.validate_url(url)

    def test_public_host_allowed_with_private_blocking(self, monkeypatch):
        monkeypatch.setenv("CLI_ANYTHING_CHROME_BLOCK_PRIVATE", "true")
        assert security.validate_url("https://example.com/")

    @pytest.mark.parametrize("name", ["default", "work-1", "a.b_c", "X" * 64])
    def test_valid_names(self, name):
        assert security.validate_name(name) == name

    @pytest.mark.parametrize("name", ["", "../x", "a/b", "a b", ".hidden", "X" * 65, "a..b", None])
    def test_invalid_names(self, name):
        with pytest.raises(ValueError):
            security.validate_name(name)


# ── backend (no browser launched) ────────────────────────────────

class TestBackendArgs:
    def test_defaults_are_headless_with_managed_flags(self):
        args = backend.build_args("/tmp/profile")
        assert "--remote-debugging-port=0" in args
        assert "--user-data-dir=/tmp/profile" in args
        assert "--headless" in args
        assert args[-1] == "about:blank"

    def test_headed_window_size_user_agent_proxy_url(self):
        args = backend.build_args("/p", port=9222, headless=False, window_size="1280x800",
                                  user_agent="UA/1.0", proxy="socks5://h:1", url="https://x.test/")
        assert "--headless" not in args
        assert "--remote-debugging-port=9222" in args
        assert "--window-size=1280,800" in args
        assert "--user-agent=UA/1.0" in args
        assert "--proxy-server=socks5://h:1" in args
        assert args[-1] == "https://x.test/"

    def test_no_sandbox_explicit_and_env(self, monkeypatch):
        assert "--no-sandbox" in backend.build_args("/p", no_sandbox=True)
        monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
        assert "--no-sandbox" not in backend.build_args("/p")
        monkeypatch.setenv("CLI_ANYTHING_CHROME_NO_SANDBOX", "1")
        assert "--no-sandbox" in backend.build_args("/p")

    def test_root_implies_no_sandbox(self, monkeypatch):
        monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
        assert backend.want_no_sandbox() is True
        assert backend.want_no_sandbox(False) is False

    def test_extra_args_validated(self):
        assert "--lang=zh-CN" in backend.build_args("/p", extra_args=["--lang=zh-CN"])
        with pytest.raises(ValueError, match="must start with"):
            backend.build_args("/p", extra_args=["lang=zh"])
        with pytest.raises(ValueError, match="managed by"):
            backend.build_args("/p", extra_args=["--remote-debugging-address=0.0.0.0"])
        with pytest.raises(ValueError, match="managed by"):
            backend.build_args("/p", extra_args=["--user-data-dir=/other"])

    @pytest.mark.parametrize("value,expected", [
        ("1280x800", (1280, 800)), ("1920,1080", (1920, 1080)), ("800X600", (800, 600)), (None, None),
    ])
    def test_parse_window_size(self, value, expected):
        assert backend.parse_window_size(value) == expected

    @pytest.mark.parametrize("value", ["big", "100", "10x10", "1280x800x2", "99999x100"])
    def test_parse_window_size_invalid(self, value):
        with pytest.raises(ValueError, match="WIDTHxHEIGHT"):
            backend.parse_window_size(value)

    def test_ws_urls(self):
        assert backend.page_ws_url("127.0.0.1", 9222, "ABC") == "ws://127.0.0.1:9222/devtools/page/ABC"
        assert backend.page_ws_url("::1", 9222, "ABC") == "ws://[::1]:9222/devtools/page/ABC"


class TestFindChrome:
    def _fake_binary(self, tmp_path, name="chrome"):
        path = tmp_path / name
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
        return str(path)

    def test_explicit_path(self, tmp_path):
        binary = self._fake_binary(tmp_path)
        assert backend.find_chrome(binary) == binary

    def test_explicit_missing(self, tmp_path):
        with pytest.raises(RuntimeError, match="not found or not executable"):
            backend.find_chrome(str(tmp_path / "nope"))

    def test_env_var_wins(self, tmp_path, monkeypatch):
        binary = self._fake_binary(tmp_path)
        monkeypatch.setenv("CLI_ANYTHING_CHROME_PATH", binary)
        assert backend.find_chrome() == binary

    def test_env_var_pointing_nowhere_is_an_error(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CLI_ANYTHING_CHROME_PATH", str(tmp_path / "gone"))
        with pytest.raises(RuntimeError, match="CLI_ANYTHING_CHROME_PATH"):
            backend.find_chrome()

    def test_install_hint_when_nothing_found(self, monkeypatch):
        for var in backend.ENV_CHROME_PATH:
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setattr(backend.shutil, "which", lambda name: None)
        monkeypatch.setattr(backend.sys, "platform", "linux")
        with pytest.raises(RuntimeError, match="was not found"):
            backend.find_chrome()

    def test_path_lookup(self, tmp_path, monkeypatch):
        for var in backend.ENV_CHROME_PATH:
            monkeypatch.delenv(var, raising=False)
        binary = self._fake_binary(tmp_path, "chromium")
        monkeypatch.setattr(backend.shutil, "which",
                            lambda name: binary if name == "chromium" else None)
        assert backend.find_chrome() == binary


@pytest.mark.skipif(os.name == "nt", reason="POSIX process semantics")
class TestProcessHelpers:
    def test_pid_alive_for_self_and_garbage(self):
        assert backend.pid_alive(os.getpid()) is True
        assert backend.pid_alive(None) is False
        assert backend.pid_alive(0) is False
        assert backend.pid_alive(-5) is False

    def test_exited_child_is_not_alive(self):
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        assert backend.pid_alive(proc.pid) is False

    def test_zombie_child_is_reaped(self):
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        time.sleep(0.5)                      # exited but not waited for → zombie
        assert backend.pid_alive(proc.pid) is False

    def test_terminate_pid(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        assert backend.pid_alive(proc.pid)
        assert backend.terminate_pid(proc.pid, grace=3) is True
        assert backend.pid_alive(proc.pid) is False

    def test_spawn_detached_writes_log(self, tmp_path):
        log = tmp_path / "logs" / "out.log"
        proc = backend.spawn_detached([sys.executable, "-c", "print('hello-detached')"],
                                      log_path=str(log))
        proc.wait(timeout=10)
        assert "hello-detached" in log.read_text()

    def test_unreachable_endpoint(self):
        assert backend.is_alive("127.0.0.1", 1) is False
        assert backend.is_alive(None, None) is False
        with pytest.raises(RuntimeError, match="not reachable"):
            backend.get_version("127.0.0.1", 1, timeout=1)


# ── a profile that is already in use ─────────────────────────────

class _FakeDevTools:
    """Answers ``/json/version`` like a browser's debugging endpoint."""

    def __enter__(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps({"Browser": "FakeChrome/1.0"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


def _fake_chrome(tmp_path, body: str) -> str:
    """An executable that stands in for chrome and runs ``body`` (Python)."""
    path = tmp_path / "fake-chrome"
    path.write_text(f"#!{sys.executable}\nimport os, sys\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


posix_only = pytest.mark.skipif(os.name == "nt", reason="uses a #! script as the fake browser")


class TestProfileInUse:
    def test_profile_processes_matches_the_exact_directory(self, tmp_path):
        profile = tmp_path / "profiles" / "default"
        sibling = tmp_path / "profiles" / "default2"
        sleeper = "import time; time.sleep(60)"
        mine = subprocess.Popen([sys.executable, "-c", sleeper, f"--user-data-dir={profile}"])
        other = subprocess.Popen([sys.executable, "-c", sleeper, f"--user-data-dir={sibling}"])
        try:
            time.sleep(0.3)
            assert backend.profile_processes(str(profile)) == [mine.pid]
            assert backend.profile_processes(str(sibling)) == [other.pid]
            assert backend.profile_processes(str(tmp_path / "profiles")) == []
            assert backend.profile_processes(None) == []
        finally:
            for proc in (mine, other):
                proc.kill()
                proc.wait()
        assert backend.profile_processes(str(profile)) == []

    def test_profile_processes_survives_an_unreadable_process_table(self, monkeypatch):
        def boom(_):
            raise OSError("no process table")
        monkeypatch.setattr(backend, "_profile_pids_posix", boom)
        monkeypatch.setattr(backend, "_profile_pids_windows", boom)
        assert backend.profile_processes("/some/profile") == []

    def test_windows_process_query(self, monkeypatch):
        """Pin the PowerShell query: it cannot be run here, so check what is sent."""
        import re
        sent = {}

        def fake_run(argv, **kwargs):
            sent["argv"], sent["kwargs"] = argv, kwargs
            return types.SimpleNamespace(stdout="  1234\r\n5678\r\n\r\nnoise\r\n")

        monkeypatch.setattr(backend.subprocess, "run", fake_run)
        profile = r"C:\Users\My Name\.cli-anything-chrome\profiles\default"
        assert backend._profile_pids_windows(profile) == [1234, 5678]

        argv, script = sent["argv"], sent["argv"][-1]
        assert argv[:4] == ["powershell", "-NoProfile", "-NonInteractive", "-Command"]
        assert '"' not in script, "a double quote would need escaping on the command line"
        assert "$_.ProcessId -ne $PID" in script            # never report the query itself
        needle = sent["kwargs"]["env"]["CLI_ANYTHING_CHROME_NEEDLE"]
        assert needle == "--user-data-dir=" + profile        # passed by environment, not by quoting
        # the same boundary rule, replayed in Python: quote, whitespace or end of line
        assert "'(' + [char]34 + '|\\s|$)'" in script
        rule = re.compile(re.escape(needle) + r'("|\s|$)', re.IGNORECASE)
        assert rule.search(f'chrome.exe "--user-data-dir={profile}" --no-first-run')
        assert rule.search(f"chrome.exe --user-data-dir={profile.lower()}")
        assert not rule.search(f'chrome.exe "--user-data-dir={profile}2" --no-first-run')

    def test_adopt_running_needs_a_live_endpoint(self, tmp_path):
        assert backend.adopt_running(str(tmp_path)) is None              # no port file
        (tmp_path / "DevToolsActivePort").write_text("1\n/devtools/browser/x\n")
        assert backend.adopt_running(str(tmp_path)) is None              # stale port file
        (tmp_path / "DevToolsActivePort").write_text("not a port\n")
        assert backend.adopt_running(str(tmp_path)) is None
        with _FakeDevTools() as fake:
            (tmp_path / "DevToolsActivePort").write_text(f"{fake.port}\n/devtools/browser/x\n")
            found = backend.adopt_running(str(tmp_path))
        assert found == {"pid": None, "host": "127.0.0.1", "port": fake.port,
                         "version": {"Browser": "FakeChrome/1.0"}}

    @posix_only
    def test_launch_reports_profile_in_use_when_chrome_exits_zero(self, tmp_path, monkeypatch):
        monkeypatch.setattr(backend, "HANDOVER_GRACE", 0.4)
        chrome = _fake_chrome(tmp_path, "sys.exit(0)")
        profile = tmp_path / "profile"
        started = time.monotonic()
        with pytest.raises(errors.ProfileInUse) as caught:
            backend.launch(chrome, str(profile), timeout=20)
        assert time.monotonic() - started < 5, "must not wait for the full timeout"
        message = str(caught.value)
        assert "exit code 0" in message and str(profile) in message
        assert "already using this profile" in message
        assert caught.value.user_data_dir == str(profile) and caught.value.pids == []
        assert errors.classify(caught.value) == (500, "runtime_error")

    @posix_only
    def test_launch_follows_a_hand_over(self, tmp_path, monkeypatch):
        """The launched process exits 0, another one serves the endpoint."""
        monkeypatch.setattr(backend, "HANDOVER_GRACE", 5.0)
        profile = tmp_path / "profile"
        with _FakeDevTools() as fake:
            chrome = _fake_chrome(tmp_path, (
                "profile = [a for a in sys.argv if a.startswith('--user-data-dir=')][0].split('=', 1)[1]\n"
                f"open(os.path.join(profile, 'DevToolsActivePort'), 'w').write('{fake.port}\\n')\n"
                "sys.exit(0)"))
            info = backend.launch(chrome, str(profile), timeout=20)
        assert info["port"] == fake.port and info["pid"] is None
        assert info["version"] == {"Browser": "FakeChrome/1.0"}

    @posix_only
    def test_launch_reports_a_crash_with_its_exit_code_and_log(self, tmp_path):
        chrome = _fake_chrome(tmp_path, "print('cannot open display'); sys.exit(3)")
        with pytest.raises(RuntimeError) as caught:
            backend.launch(chrome, str(tmp_path / "profile"), log_path=str(tmp_path / "c.log"), timeout=20)
        assert not isinstance(caught.value, errors.ProfileInUse)
        assert "exit code 3" in str(caught.value) and "cannot open display" in str(caught.value)

    def _start(self, session, monkeypatch, tmp_path, **params):
        monkeypatch.setattr(backend, "find_chrome", lambda explicit=None: "/nonexistent/chrome")
        monkeypatch.setattr(autorun_mod, "ensure_injector", lambda *a, **k: False)
        monkeypatch.setattr(backend, "list_targets", lambda host, port, pages_only=True: [{"id": "T1"}])
        with ActionContext(session) as ctx:
            return actions_mod.run_action(ctx, "browser.start", params)

    def test_start_adopts_a_browser_already_serving_the_profile(self, tmp_path, monkeypatch):
        session = Session("default", home=tmp_path)
        session.default_profile_dir.mkdir(parents=True)
        launched = []
        monkeypatch.setattr(backend, "launch", lambda *a, **k: launched.append(a) or {})
        with _FakeDevTools() as fake:
            (session.default_profile_dir / "DevToolsActivePort").write_text(f"{fake.port}\n")
            result = self._start(session, monkeypatch, tmp_path)
            assert launched == [], "must not launch a second browser on the same profile"
            assert result["adopted"] is True and result["already_running"] is True
            assert result["port"] == fake.port and result["pid"] is None and result["owned"] is True

    def test_start_clears_leftovers_only_for_the_sessions_own_profile(self, tmp_path, monkeypatch):
        killed, seen = [], []

        def fake_launch(chrome, user_data_dir, **kwargs):
            seen.append(user_data_dir)
            raise errors.ProfileInUse("in use", user_data_dir=user_data_dir, pids=[4242])

        monkeypatch.setattr(backend, "launch", fake_launch)
        monkeypatch.setattr(backend, "profile_processes", lambda d: [4242])
        monkeypatch.setattr(backend, "terminate_pid", lambda pid, grace=5.0: killed.append(pid) or True)

        session = Session("default", home=tmp_path)
        with pytest.raises(errors.ProfileInUse):
            self._start(session, monkeypatch, tmp_path)
        assert killed == [4242] and seen == [str(session.default_profile_dir)]

        killed.clear()
        custom = tmp_path / "my-everyday-profile"
        with pytest.raises(errors.ProfileInUse):
            self._start(session, monkeypatch, tmp_path, profile=str(custom))
        assert killed == [], "a profile the user chose may be their own browser: never kill it"


# ── CDP client against a fake WebSocket ──────────────────────────

class FakeTimeout(Exception):
    pass


class FakeClosed(Exception):
    pass


class FakeWebSocket:
    """Scripted WebSocket: replies are produced by ``responder(sent_message)``."""

    def __init__(self, responder):
        self.responder = responder
        self.inbox: list[str] = []
        self.sent: list[dict] = []
        self.connected = True
        self.timeout = None

    def settimeout(self, value):
        self.timeout = value

    def send(self, raw):
        message = json.loads(raw)
        self.sent.append(message)
        for reply in self.responder(message) or []:
            self.inbox.append(json.dumps(reply))

    def recv(self):
        if not self.connected:
            raise FakeClosed("closed")
        if not self.inbox:
            raise FakeTimeout("timeout")
        return self.inbox.pop(0)

    def close(self):
        self.connected = False


@pytest.fixture
def fake_ws(monkeypatch):
    """Install a fake ``websocket`` module and return a connection factory."""
    holder = {}

    def install(responder):
        socket = FakeWebSocket(responder)
        module = types.ModuleType("websocket")
        module.WebSocketTimeoutException = FakeTimeout
        module.WebSocketConnectionClosedException = FakeClosed
        module.create_connection = lambda url, **kwargs: holder.update(kwargs=kwargs) or socket
        monkeypatch.setitem(sys.modules, "websocket", module)
        conn = cdp_mod.CDPConnection("ws://fake/devtools/page/1", timeout=0.2)
        return conn, socket, holder

    return install


class TestCDPConnection:
    def test_send_returns_result_and_never_sends_origin(self, fake_ws):
        conn, socket, holder = fake_ws(lambda m: [{"id": m["id"], "result": {"ok": 1}}])
        assert conn.send("Page.enable") == {"ok": 1}
        assert socket.sent[0] == {"id": 1, "method": "Page.enable"}
        assert holder["kwargs"]["suppress_origin"] is True

    def test_params_and_session_id_are_forwarded(self, fake_ws):
        conn, socket, _ = fake_ws(lambda m: [{"id": m["id"], "result": {}}])
        conn.send("Runtime.evaluate", {"expression": "1"}, session_id="S1")
        assert socket.sent[0]["params"] == {"expression": "1"}
        assert socket.sent[0]["sessionId"] == "S1"

    def test_events_before_the_reply_are_buffered(self, fake_ws):
        conn, _, _ = fake_ws(lambda m: [
            {"method": "Page.frameNavigated", "params": {"n": 1}},
            {"id": m["id"], "result": {}},
        ])
        conn.send("Page.navigate", {"url": "x"})
        event = conn.wait_for_event("Page.frameNavigated", timeout=0.1)
        assert event["params"] == {"n": 1}
        with pytest.raises(cdp_mod.CDPTimeout):
            conn.wait_for_event("Page.frameNavigated", timeout=0.05)   # consumed

    def test_protocol_error(self, fake_ws):
        conn, _, _ = fake_ws(lambda m: [{"id": m["id"], "error": {"code": -32000, "message": "nope", "data": "why"}}])
        with pytest.raises(cdp_mod.CDPError, match=r"Foo.bar failed: nope \(why\)") as info:
            conn.send("Foo.bar")
        assert info.value.code == -32000

    def test_timeout(self, fake_ws):
        conn, _, _ = fake_ws(lambda m: [])
        with pytest.raises(cdp_mod.CDPTimeout, match="timed out after 0.05s"):
            conn.send("Slow.call", timeout=0.05)

    def test_replies_to_send_nowait_are_ignored(self, fake_ws):
        def responder(message):
            if message["method"] == "Page.handleJavaScriptDialog":
                return [{"id": message["id"], "error": {"message": "No dialog is showing"}}]
            return [{"id": message["id"], "result": {"value": 42}}]
        conn, _, _ = fake_ws(responder)
        conn.send_nowait("Page.handleJavaScriptDialog", {"accept": True})
        assert conn.send("Runtime.evaluate") == {"value": 42}

    def test_wait_for_event_predicate(self, fake_ws):
        conn, socket, _ = fake_ws(lambda m: [])
        socket.inbox.extend(json.dumps({"method": "Page.lifecycleEvent", "params": {"name": n}})
                            for n in ("init", "DOMContentLoaded", "load"))
        event = conn.wait_for_event("Page.lifecycleEvent", lambda p: p["name"] == "load", timeout=0.1)
        assert event["params"]["name"] == "load"
        assert [e["params"]["name"] for e in conn.take_events()] == ["init", "DOMContentLoaded"]

    def test_handlers_see_every_event_and_cannot_break_the_connection(self, fake_ws):
        conn, socket, _ = fake_ws(lambda m: [{"method": "A.b", "params": {}}, {"id": m["id"], "result": {}}])
        seen = []
        conn.add_handler(lambda e: seen.append(e["method"]))
        conn.add_handler(lambda e: 1 / 0)
        conn.send("X.y")
        assert seen == ["A.b"]

    def test_take_events_by_method_and_clear(self, fake_ws):
        conn, socket, _ = fake_ws(lambda m: [])
        socket.inbox.extend(json.dumps({"method": m, "params": {}}) for m in ("A.a", "B.b", "A.a"))
        conn.pump(0.05)
        assert len(conn.take_events("A.a")) == 2
        assert [e["method"] for e in conn.take_events()] == ["B.b"]
        conn.clear_events()
        assert conn.next_event(0.01) is None

    def test_lost_connection(self, fake_ws):
        conn, socket, _ = fake_ws(lambda m: [])
        socket.connected = False
        with pytest.raises(cdp_mod.CDPClosed):
            conn.send("Page.enable")
        assert conn.closed
        with pytest.raises(cdp_mod.CDPClosed):
            conn.send("Page.enable")

    def test_connect_failure_is_a_clean_error(self, monkeypatch):
        module = types.ModuleType("websocket")
        module.WebSocketTimeoutException = FakeTimeout
        module.WebSocketConnectionClosedException = FakeClosed

        def refuse(url, **kwargs):
            raise ConnectionRefusedError("refused")
        module.create_connection = refuse
        monkeypatch.setitem(sys.modules, "websocket", module)
        with pytest.raises(cdp_mod.CDPClosed, match="Cannot connect to Chrome"):
            cdp_mod.CDPConnection("ws://127.0.0.1:1/devtools/page/x")


# ── keys and JS wrapping ─────────────────────────────────────────

class TestKeysAndJs:
    def test_named_key(self):
        key = parse_key("Enter")
        assert (key["key"], key["code"], key["windowsVirtualKeyCode"], key["text"]) == ("Enter", "Enter", 13, "\r")

    def test_named_keys_are_case_insensitive(self):
        assert parse_key("escape")["key"] == "Escape"
        assert parse_key("F5")["windowsVirtualKeyCode"] == 116
        assert parse_key("ArrowDown")["windowsVirtualKeyCode"] == 40

    def test_character(self):
        key = parse_key("a")
        assert (key["key"], key["code"], key["windowsVirtualKeyCode"], key["text"], key["modifiers"]) == ("a", "KeyA", 65, "a", 0)
        assert parse_key("7")["code"] == "Digit7"

    def test_shortcut_has_no_text(self):
        key = parse_key("Control+A")
        assert key["modifiers"] == 2 and key["text"] == "" and key["code"] == "KeyA"
        assert key["key"] == "a"                      # what a real Ctrl+A reports
        assert parse_key("Control+Shift+a")["key"] == "A"
        assert parse_key("Ctrl+Shift+Tab")["modifiers"] == 10

    def test_shift_keeps_text(self):
        assert parse_key("Shift+A")["text"] == "A"

    def test_plus_key(self):
        assert parse_key("+")["key"] == "+"
        assert parse_key("Control++")["key"] == "+"

    @pytest.mark.parametrize("spec", ["", "Hyper+A", "NotAKey", "Control+", None])
    def test_invalid(self, spec):
        with pytest.raises(ValueError):
            parse_key(spec)

    def test_js_call_embeds_args_as_json(self):
        source = js_call("return args.selector;", selector="a[title=\"x'y\"]", n=3)
        assert source.startswith("(async () => {") and source.endswith("})()")
        assert json.dumps({"selector": "a[title=\"x'y\"]", "n": 3}) in source

    def test_js_call_keeps_unicode(self):
        assert "你好" in js_call("return 1;", text="你好")


# ── session store ────────────────────────────────────────────────

class TestSession:
    def test_home_dir_follows_env(self, isolated_home):
        assert home_dir() == isolated_home

    def test_roundtrip_and_paths(self, isolated_home):
        session = Session("work")
        session.update(host="127.0.0.1", port=9222, pid=123)
        again = Session("work")
        assert (again.host, again.port, again.get("pid")) == ("127.0.0.1", 9222, 123)
        assert again.path == isolated_home / "sessions" / "work.json"
        assert again.default_profile_dir == isolated_home / "profiles" / "work"
        assert again.autorun_path == isolated_home / "autorun" / "work.json"

    def test_sessions_are_independent(self):
        Session("a").update(port=1)
        Session("b").update(port=2)
        assert Session("a").port == 1 and Session("b").port == 2

    def test_update_merges_with_concurrent_writes(self):
        first, second = Session("s"), Session("s")
        first.update(port=1)
        second.update(active_target="T")       # must not drop 'port'
        assert Session("s").data["port"] == 1
        assert Session("s").data["active_target"] == "T"

    def test_clear_runtime_keeps_other_fields(self):
        session = Session("s")
        session.update(port=1, pid=2, custom="keep")
        session.clear_runtime()
        data = Session("s").data
        assert "port" not in data and "pid" not in data and data["custom"] == "keep"

    @pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
    def test_state_is_private(self, isolated_home):
        session = Session("s")
        session.update(port=1)
        assert stat.S_IMODE(session.path.stat().st_mode) == 0o600
        assert stat.S_IMODE(isolated_home.stat().st_mode) == 0o700

    def test_corrupt_file_is_tolerated(self):
        session = Session("s")
        session.path.parent.mkdir(parents=True)
        session.path.write_text("{not json")
        assert Session("s").data == {}

    def test_invalid_name(self):
        with pytest.raises(ValueError, match="session name"):
            Session("../evil")

    def test_require_running_explains_how_to_start(self):
        with pytest.raises(RuntimeError, match="browser start"):
            Session("s").require_running()

    def test_stale_port_is_not_running(self):
        session = Session("s")
        session.update(host="127.0.0.1", port=1)
        assert session.is_running() is False


# ── autorun ──────────────────────────────────────────────────────

class TestAutorunPatterns:
    @pytest.mark.parametrize("pattern,url,expected", [
        ("*", "https://a.test/x", True),
        ("<all_urls>", "http://b.test/", True),
        ("https://*.example.com/*", "https://www.example.com/a/b", True),
        ("https://*.example.com/*", "https://example.com/a", False),
        ("https://example.com/*", "https://example.com/", True),
        ("https://example.com/*", "http://example.com/", False),
        ("https://example.com/a.b", "https://example.com/aXb", False),   # '.' is literal
        ("https://example.com/?q=*", "https://example.com/?q=1", True),  # '?' is literal
        ("*://*/login*", "https://x.test/login?next=/", True),
        ("https://example.com/", "https://example.com/more", False),     # anchored
    ])
    def test_globs(self, pattern, url, expected):
        assert autorun_mod.url_matches(url, [pattern]) is expected

    def test_exclude_wins(self):
        assert autorun_mod.url_matches("https://a.test/admin", ["*"], ["*/admin*"]) is False
        assert autorun_mod.url_matches("https://a.test/home", ["*"], ["*/admin*"]) is True

    def test_about_blank_never_matches(self):
        assert autorun_mod.url_matches("about:blank", ["*"]) is False

    def test_empty_pattern_rejected(self):
        with pytest.raises(ValueError):
            autorun_mod.glob_to_regex("  ")


class TestAutorunStore:
    @pytest.fixture
    def store(self, tmp_path):
        return autorun_mod.AutorunStore(tmp_path / "autorun" / "s.json")

    def test_add_and_list(self, store):
        script = store.add("console.log(1)", name="hello", match=["https://a.test/*"])
        assert len(script["id"]) == 8 and script["enabled"] is True and script["run_at"] == "end"
        listed = store.list()
        assert [s["name"] for s in listed] == ["hello"]
        assert listed[0]["match"] == ["https://a.test/*"]

    def test_defaults_match_everything(self, store):
        assert store.add("1")["match"] == ["*"]

    def test_find_by_id_and_name(self, store):
        script = store.add("1", name="one")
        assert store.find(script["id"])["id"] == script["id"]
        assert store.find("one")["id"] == script["id"]
        with pytest.raises(ValueError, match="No auto-run script"):
            store.find("missing")

    def test_duplicate_name_needs_replace(self, store):
        first = store.add("1", name="dup")
        with pytest.raises(ValueError, match="already exists"):
            store.add("2", name="dup")
        replaced = store.add("2", name="dup", replace=True)
        assert replaced["id"] == first["id"] and store.find("dup")["source"] == "2"
        assert len(store.list()) == 1

    def test_enable_disable_remove_clear(self, store):
        a = store.add("1", name="a")
        store.add("2", name="b")
        store.set_enabled("a", False)
        assert [s["name"] for s in store.enabled()] == ["b"]
        store.set_enabled(a["id"], True)
        assert len(store.enabled()) == 2
        assert store.remove("a")["name"] == "a"
        assert store.clear() == 1 and store.list() == []

    def test_fingerprint_tracks_enabled_content(self, store):
        empty = store.fingerprint()
        script = store.add("1", name="a")
        added = store.fingerprint()
        assert added != empty
        store.set_enabled("a", False)
        assert store.fingerprint() == empty
        store.set_enabled("a", True)
        assert store.fingerprint() == added
        store.add("2", name="a", replace=True)
        assert store.fingerprint() != added
        assert script["id"] == store.find("a")["id"]

    @pytest.mark.parametrize("kwargs,fragment", [
        ({"source": "   "}, "empty"),
        ({"source": "1", "run_at": "later"}, "run_at"),
        ({"source": "1", "name": "bad/name"}, "name"),
        ({"source": "x" * (autorun_mod.MAX_SOURCE_BYTES + 1)}, "larger"),
    ])
    def test_invalid_scripts(self, store, kwargs, fragment):
        with pytest.raises(ValueError, match=fragment):
            store.add(**kwargs)

    def test_summary_hides_source_by_default(self, store):
        script = store.add("secret()", name="s")
        assert "source" not in autorun_mod.summarize(script)
        assert autorun_mod.summarize(script, with_source=True)["source"] == "secret()"

    @pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
    def test_store_file_is_private(self, store):
        store.add("1")
        assert stat.S_IMODE(store.path.stat().st_mode) == 0o600


class TestBuildInjection:
    def _script(self, **overrides):
        base = {"id": "abc12345", "name": "demo", "source": "window.x = 1;",
                "match": ["https://a.test/*"], "exclude": ["*admin*"], "run_at": "end",
                "all_frames": False}
        base.update(overrides)
        return base

    def test_embeds_source_verbatim_and_patterns(self):
        source = autorun_mod.build_injection(self._script())
        assert "window.x = 1;" in source
        assert json.dumps([autorun_mod.glob_to_regex("https://a.test/*")]) in source
        assert json.dumps([autorun_mod.glob_to_regex("*admin*")]) in source
        assert autorun_mod.GUARD_PROPERTY in source
        assert "sourceURL=cli-anything-autorun/abc12345.js" in source

    def test_no_eval_so_strict_csp_pages_work(self):
        source = autorun_mod.build_injection(self._script())
        assert "new Function" not in source and "eval(" not in source

    def test_run_at_and_frames(self):
        assert 'const when = "start"' in autorun_mod.build_injection(self._script(run_at="start"))
        top_only = autorun_mod.build_injection(self._script())
        all_frames = autorun_mod.build_injection(self._script(all_frames=True))
        assert "if (!false && window.top !== window) return;" in top_only
        assert "if (!true && window.top !== window) return;" in all_frames

    def test_skips_about_blank(self):
        assert "about:blank" in autorun_mod.build_injection(self._script())

    def test_injector_opt_out(self, monkeypatch):
        monkeypatch.setenv("CLI_ANYTHING_CHROME_NO_INJECTOR", "1")
        session = Session("s")
        autorun_mod.AutorunStore(session.autorun_path).add("1")
        assert autorun_mod.ensure_injector(session) is False

    def test_injector_not_started_without_browser(self, monkeypatch):
        monkeypatch.delenv("CLI_ANYTHING_CHROME_NO_INJECTOR")
        session = Session("s")
        autorun_mod.AutorunStore(session.autorun_path).add("1")
        assert autorun_mod.ensure_injector(session) is False
        assert autorun_mod.injector_running(session) is False


class TestInjectorHandOver:
    """The state-file protocol that keeps store edits and the injector in step."""

    @pytest.fixture
    def store(self, tmp_path):
        return autorun_mod.AutorunStore(tmp_path / "autorun" / "s.json")

    def test_state_roundtrip_and_paths(self, store):
        assert store.read_state() == {}
        store.write_state(pid=1, applied="abc", exiting=False)
        assert store.read_state() == {"pid": 1, "applied": "abc", "exiting": False}
        assert store.state_path.name == "s.state.json"

    def test_running_means_alive_and_not_exiting(self, store):
        assert autorun_mod._live_state(store) is None
        store.write_state(pid=os.getpid(), applied="x", exiting=False)
        assert autorun_mod._live_state(store)["applied"] == "x"
        store.write_state(pid=os.getpid(), applied="x", exiting=True)
        assert autorun_mod._live_state(store) is None
        store.write_state(pid=2 ** 22 + 12345, applied="x", exiting=False)     # no such process
        assert autorun_mod._live_state(store) is None

    def test_injector_exits_only_when_nothing_is_enabled(self, store):
        injector = autorun_mod.AutorunInjector("s")
        store.add("1", name="a")
        assert injector._may_exit(store) is False
        assert store.read_state() == {}                    # no exit announced
        store.set_enabled("a", False)
        assert injector._may_exit(store) is True
        state = store.read_state()
        assert state["exiting"] is True and state["pid"] == os.getpid()
        assert state["applied"] == store.fingerprint()

    def test_lock_is_reentrant_within_one_store(self, store):
        with store.locked():
            with store.locked():
                store.add("1", name="nested")
            assert store._lock_depth == 1
        assert store._lock_depth == 0
        assert [s["name"] for s in store.list()] == ["nested"]

    @pytest.mark.skipif(os.name == "nt", reason="flock")
    def test_lock_excludes_other_processes(self, store):
        store.add("1", name="a")
        code = (
            "import sys, time; from pathlib import Path;"
            "from cli_anything.chrome.core.autorun import AutorunStore;"
            "s = AutorunStore(Path(sys.argv[1])); t = time.monotonic();"
            "s.set_enabled('a', False); print(time.monotonic() - t)"
        )
        with store.locked():
            proc = subprocess.Popen([sys.executable, "-c", code, str(store.path)],
                                    stdout=subprocess.PIPE, text=True)
            time.sleep(0.6)
            assert proc.poll() is None, "the other process should be waiting for the lock"
            assert store.enabled(), "and must not have changed anything yet"
        waited = float(proc.communicate(timeout=10)[0])
        assert waited >= 0.3 and store.enabled() == []

    @pytest.mark.skipif(os.name == "nt", reason="flock")
    def test_single_instance_lock(self, tmp_path):
        path = tmp_path / "autorun" / "s.lock"
        first = autorun_mod._acquire_single_instance(path, wait=0)
        assert first is not None
        started = time.monotonic()
        assert autorun_mod._acquire_single_instance(path, wait=0.3) is None
        assert time.monotonic() - started >= 0.3            # it waited for a hand-over
        first.close()
        second = autorun_mod._acquire_single_instance(path, wait=0)
        assert second is not None
        second.close()

    def test_stop_injector_marks_state(self, isolated_home):
        session = Session("s")
        store = autorun_mod.AutorunStore(session.autorun_path)
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        store.write_state(pid=proc.pid, applied="x", exiting=False)
        assert autorun_mod.injector_running(session) is True
        autorun_mod.stop_injector(session)
        assert autorun_mod.injector_running(session) is False
        assert store.read_state()["exiting"] is True
        assert proc.wait(timeout=5) is not None


# ── action registry ──────────────────────────────────────────────

class TestActionRegistry:
    def test_every_action_is_well_formed(self):
        assert len(ACTIONS) >= 40
        for name, spec in ACTIONS.items():
            assert name.count(".") == 1, name
            assert spec.group in GROUP_HELP, name
            assert spec.help.endswith("."), name
            names = [p.name for p in spec.all_params()]
            assert len(names) == len(set(names)), name
            for param in spec.all_params():
                assert param.help, f"{name}.{param.name} has no help"
                assert param.type in (str, int, float, bool, "json")
            if spec.primary:
                assert isinstance(spec.primary, str)

    def test_function_signatures_accept_declared_params(self):
        import inspect
        for name, spec in ACTIONS.items():
            accepted = set(inspect.signature(spec.func).parameters) - {"ctx"}
            declared = {p.name for p in spec.all_params()}
            assert declared == accepted, f"{name}: declared {declared} != accepted {accepted}"

    def test_readonly_actions_need_no_local_params(self):
        for name, spec in ACTIONS.items():
            if spec.readonly:
                assert not any(p.local and p.required for p in spec.params), name

    def test_page_actions_accept_tab(self):
        assert any(p.name == "tab" for p in ACTIONS["page.open"].all_params())
        assert not any(p.name == "tab" for p in ACTIONS["browser.status"].all_params())

    def test_describe_actions(self):
        described = {a["action"]: a for a in describe_actions()}
        opened = described["page.open"]
        assert opened["http"] == {"method": "POST", "path": "/v1/page/open"}
        assert opened["cli"] == "page open"
        url = next(p for p in opened["params"] if p["name"] == "url")
        assert url["required"] is True and url["type"] == "string"
        assert described["page.info"]["http"]["method"] == "GET"
        assert described["dom.text"]["save_as_value"] == "text"
        assert described["autorun.add"]["cli"] == "autorun add"
        json.dumps(described)   # must be serializable

    def test_unknown_action_suggests_alternatives(self):
        with pytest.raises(ValueError, match="Did you mean: page.open"):
            get_action("page.opn")

    def test_prepare_params_coerces_types(self):
        kwargs = prepare_params(ACTIONS["dom.click"],
                                {"selector": "#a", "count": "2", "force": "true", "timeout": "1.5"})
        assert kwargs == {"selector": "#a", "count": 2, "force": True, "timeout": 1.5}

    def test_prepare_params_drops_none(self):
        assert prepare_params(ACTIONS["page.info"], {"tab": None}) == {}

    @pytest.mark.parametrize("params,fragment", [
        ({}, "missing required parameter 'selector'"),
        ({"selector": "#a", "nope": 1}, "unknown parameter"),
        ({"selector": "#a", "count": "two"}, "must be a integer"),
        ({"selector": "#a", "count": 1.5}, "must be a integer"),
        ({"selector": "#a", "button": "side"}, "must be one of"),
        ({"selector": "#a", "force": "maybe"}, "must be a boolean"),
        ({"selector": {"a": 1}}, "must be a string"),
    ])
    def test_prepare_params_rejects(self, params, fragment):
        with pytest.raises(ValueError, match=fragment):
            prepare_params(ACTIONS["dom.click"], params)

    def test_multiple_params_accept_scalar_or_list(self):
        spec = ACTIONS["autorun.add"]
        assert prepare_params(spec, {"code": "1", "match": "a"})["match"] == ["a"]
        assert prepare_params(spec, {"code": "1", "match": ["a", "b"]})["match"] == ["a", "b"]
        assert "match" not in prepare_params(spec, {"code": "1", "match": []})

    def test_json_params_pass_through(self):
        kwargs = prepare_params(ACTIONS["js.run"], {"code": "return 1", "args": {"a": [1, 2]}})
        assert kwargs["args"] == {"a": [1, 2]}

    def test_local_params_can_be_forbidden(self):
        spec = ACTIONS["capture.screenshot"]
        assert prepare_params(spec, {"output": "/tmp/x.png"})["output"] == "/tmp/x.png"
        with pytest.raises(PermissionError, match="touches the host machine"):
            prepare_params(spec, {"output": "/tmp/x.png"}, allow_local=False)
        assert prepare_params(spec, {"full_page": True}, allow_local=False) == {"full_page": True}

    def test_dangerous_browser_start_params_are_local(self):
        local = {p.name for p in ACTIONS["browser.start"].params if p.local}
        assert {"chrome_path", "profile", "arg"} <= local

    def test_match_target(self):
        targets = [{"id": "AAAA1111"}, {"id": "AAAA2222"}, {"id": "BBBB3333"}]
        match = ActionContext.match_target
        assert match(targets, "BBBB3333")["id"] == "BBBB3333"
        assert match(targets, "1")["id"] == "AAAA2222"
        assert match(targets, "bbbb")["id"] == "BBBB3333"
        with pytest.raises(ValueError, match="ambiguous"):
            match(targets, "AAAA")
        with pytest.raises(ValueError, match="No tab matches"):
            match(targets, "ZZZZ")
        with pytest.raises(ValueError, match="No tab matches"):
            match(targets, "9")

    def test_actions_fail_cleanly_without_browser(self):
        with ActionContext(Session("s")) as ctx:
            with pytest.raises(RuntimeError, match="Browser is not running"):
                actions_mod.run_action(ctx, "page.info", {})
            status = actions_mod.run_action(ctx, "browser.status", {})
            assert status["running"] is False and status["autorun"]["scripts"] == 0
            stopped = actions_mod.run_action(ctx, "browser.stop", {})
            assert stopped["was_running"] is False and stopped["stopped"] is False

    def test_bad_url_is_rejected_before_touching_the_browser(self):
        with ActionContext(Session("s")) as ctx:
            with pytest.raises(ValueError, match="Blocked URL scheme"):
                actions_mod.run_action(ctx, "page.open", {"url": "javascript:alert(1)"})

    def test_autorun_actions_work_without_browser(self, tmp_path):
        source = tmp_path / "hello.js"
        source.write_text("console.log('hi')")
        with ActionContext(Session("s")) as ctx:
            added = actions_mod.run_action(ctx, "autorun.add",
                                           {"file": str(source), "match": ["https://a.test/*"]})
            assert added["name"] == "hello" and added["syntax_checked"] is False
            assert added["origin"] == str(source.resolve())
            listed = actions_mod.run_action(ctx, "autorun.list", {})
            assert listed["count"] == 1 and "source" not in listed["scripts"][0]
            shown = actions_mod.run_action(ctx, "autorun.show", {"script": "hello"})
            assert shown["source"] == "console.log('hi')"
            assert actions_mod.run_action(ctx, "autorun.disable", {"script": "hello"})["enabled"] is False
            assert actions_mod.run_action(ctx, "autorun.remove", {"script": added["id"]})["removed"] == added["id"]
            with pytest.raises(ValueError, match="exactly one of file or code"):
                actions_mod.run_action(ctx, "autorun.add", {})
            with pytest.raises(ValueError, match="not found"):
                actions_mod.run_action(ctx, "autorun.add", {"file": str(tmp_path / "nope.js")})


# ── script engine ────────────────────────────────────────────────

class FakePage:
    def __init__(self, values=None):
        self.values = values or {}
        self.evaluated = []

    def evaluate(self, expression, timeout=None):
        self.evaluated.append(expression)
        for key, value in self.values.items():
            if key in expression:
                return value
        return None


class FakeContext:
    def __init__(self, page=None):
        self._page = page or FakePage()
        self.calls = []

    def page(self, tab=None):
        return self._page

    def collected_console(self):
        return [{"level": "log", "text": "from page"}]

    def collected_dialogs(self):
        return []


@pytest.fixture
def fake_actions(monkeypatch):
    """Register throwaway actions so the runner can be tested without a browser."""
    state = {"flaky": 0}

    def echo(ctx, value=None, timeout=None):
        ctx.calls.append(("echo", value, timeout))
        return {"value": value, "timeout": timeout}

    def boom(ctx, message="boom"):
        ctx.calls.append(("boom", message))
        raise RuntimeError(message)

    def flaky(ctx, succeed_on=2):
        state["flaky"] += 1
        ctx.calls.append(("flaky", state["flaky"]))
        if state["flaky"] < succeed_on:
            raise RuntimeError(f"attempt {state['flaky']} failed")
        return {"attempt": state["flaky"]}

    def save(ctx, output):
        return {"output": output}

    monkeypatch.setitem(ACTIONS, "test.echo", Action(
        "test.echo", echo, "Echo.", [Param("value", "json", help="v"), Param("timeout", float, help="t")],
        primary="value"))
    monkeypatch.setitem(ACTIONS, "test.boom", Action(
        "test.boom", boom, "Fail.", [Param("message", help="m")]))
    monkeypatch.setitem(ACTIONS, "test.flaky", Action(
        "test.flaky", flaky, "Flaky.", [Param("succeed_on", int, help="n")]))
    monkeypatch.setitem(ACTIONS, "test.save", Action(
        "test.save", save, "Save.", [Param("output", required=True, local=True, help="o")]))
    return state


class TestScriptValidation:
    def test_example_script_is_valid(self):
        from cli_anything.chrome.chrome_cli import EXAMPLE_SCRIPT
        assert script_mod.validate_script(EXAMPLE_SCRIPT) == []

    def test_bare_list_is_accepted(self):
        assert script_mod.validate_script([{"action": "page.info"}]) == []

    @pytest.mark.parametrize("script,fragment", [
        ("nope", "must be an object"),
        ({"steps": []}, "non-empty list"),
        ({"steps": "x"}, "non-empty list"),
        ({"steps": [{"action": "page.info"}], "extra": 1}, "Unknown top-level"),
        ({"steps": [{"action": "page.info"}], "vars": []}, "'vars' must be an object"),
        ({"steps": [{"action": "page.info"}], "defaults": {"on_error": "explode"}}, "defaults.on_error"),
        ({"steps": [{"action": "page.info"}], "defaults": {"speed": 1}}, "Unknown key"),
        ({"steps": ["page.info"]}, "step 1: must be an object"),
        ({"steps": [{"url": "x"}]}, "step 1: missing 'action'"),
        ({"steps": [{"action": "page.opn", "url": "x"}]}, "Did you mean: page.open"),
        ({"steps": [{"action": "dom.click"}]}, "missing required parameter\\(s\\) selector"),
        ({"steps": [{"action": "dom.click", "selector": "a", "speed": 1}]}, "unknown parameter"),
        ({"steps": [{"action": "dom.click", "selector": "a", "count": "many"}]}, "must be a integer"),
        ({"steps": [{"action": "dom.wait", "selector": "a", "state": "gone"}]}, "must be one of"),
        ({"steps": [{"action": "page.info", "on_error": "panic"}]}, "on_error"),
        ({"steps": [{"action": "page.info", "save_as": "1bad"}]}, "save_as"),
        ({"steps": [{"action": "page.info", "retry": -1}]}, "retry"),
        ({"steps": [{"action": "page.info", "retry": True}]}, "retry"),
        ({"steps": [{"action": "sleep"}]}, "needs 'seconds'"),
        ({"steps": [{"action": "assert"}]}, "needs 'expression'"),
        ({"steps": [{"action": "log", "level": "x"}]}, "unknown parameter"),
    ])
    def test_problems(self, script, fragment):
        import re
        problems = script_mod.validate_script(script)
        assert any(re.search(fragment, p) for p in problems), problems

    def test_templated_values_are_checked_at_run_time_only(self):
        script = {"steps": [{"action": "dom.click", "selector": "${sel}", "count": "${n}"}]}
        assert script_mod.validate_script(script) == []

    def test_every_problem_is_reported(self):
        script = {"steps": [{"action": "nope.x"}, {"action": "dom.click"}, {"action": "sleep"}]}
        assert len(script_mod.validate_script(script)) == 3

    def test_local_params_blocked_for_untrusted_scripts(self):
        script = {"steps": [{"action": "capture.pdf", "output": "/tmp/${name}.pdf"}]}
        assert script_mod.validate_script(script) == []
        problems = script_mod.validate_script(script, allow_local=False)
        assert problems and "output" in problems[0] and "host machine" in problems[0]

    def test_too_many_steps(self):
        script = {"steps": [{"action": "page.info"}] * (script_mod.MAX_STEPS + 1)}
        assert any("Too many steps" in p for p in script_mod.validate_script(script))


class TestSubstitution:
    variables = {"name": "Ada", "n": 3, "flag": False, "user": {"id": 7, "tags": ["a", "b"]},
                 "items": [10, 20], "nothing": None}

    def test_whole_reference_keeps_type(self):
        assert script_mod.substitute("${n}", self.variables) == 3
        assert script_mod.substitute("${user}", self.variables) == {"id": 7, "tags": ["a", "b"]}
        assert script_mod.substitute("${flag}", self.variables) is False

    def test_interpolation(self):
        assert script_mod.substitute("Hi ${name}, #${n}!", self.variables) == "Hi Ada, #3!"
        assert script_mod.substitute("u=${user}", self.variables) == 'u={"id": 7, "tags": ["a", "b"]}'
        assert script_mod.substitute("[${nothing}]", self.variables) == "[]"
        assert script_mod.substitute("${flag}!", self.variables) == "false!"

    def test_paths(self):
        assert script_mod.substitute("${user.id}", self.variables) == 7
        assert script_mod.substitute("${user.tags.1}", self.variables) == "b"
        assert script_mod.substitute("${items.-1}", self.variables) == 20

    def test_nested_structures(self):
        value = {"a": ["${name}", {"b": "${n}"}], "c": 5}
        assert script_mod.substitute(value, self.variables) == {"a": ["Ada", {"b": 3}], "c": 5}

    def test_env(self, monkeypatch):
        monkeypatch.setenv("CAC_TEST_SECRET", "s3cret")
        assert script_mod.substitute("${env:CAC_TEST_SECRET}", {}) == "s3cret"
        monkeypatch.delenv("CAC_TEST_SECRET")
        with pytest.raises(script_mod.StepFailed, match="is not set"):
            script_mod.substitute("${env:CAC_TEST_SECRET}", {})

    def test_unknown_variable_and_field(self):
        with pytest.raises(script_mod.StepFailed, match="Unknown variable"):
            script_mod.substitute("${missing}", self.variables)
        with pytest.raises(script_mod.StepFailed, match="has no field 'email'"):
            script_mod.substitute("${user.email}", self.variables)
        with pytest.raises(script_mod.StepFailed, match="has no field '5'"):
            script_mod.substitute("${items.5}", self.variables)

    def test_plain_text_untouched(self):
        assert script_mod.substitute("no refs $here {x}", {}) == "no refs $here {x}"

    @pytest.mark.parametrize("value,expected", [
        (True, True), (1, True), ("yes", True), ("0.0", True), ([1], True),
        (False, False), (0, False), ("", False), ("false", False), ("0", False), ("No", False),
        (None, False), ([], False), ("null", False),
    ])
    def test_truthy(self, value, expected):
        assert script_mod.truthy(value) is expected

    def test_parse_var_assignments(self):
        parsed = script_mod.parse_var_assignments(["a=1", "b=text", 'c={"x": [1]}', "d=true", "e=a=b"])
        assert parsed == {"a": 1, "b": "text", "c": {"x": [1]}, "d": True, "e": "a=b"}
        with pytest.raises(script_mod.ScriptError, match="NAME=VALUE"):
            script_mod.parse_var_assignments(["oops"])
        with pytest.raises(script_mod.ScriptError, match="variable name"):
            script_mod.parse_var_assignments(["1x=2"])


class TestScriptRunner:
    def run(self, steps, variables=None, ctx=None, **options):
        ctx = ctx or FakeContext()
        script = steps if isinstance(steps, dict) else {"name": "t", "steps": steps}
        return script_mod.run_script(ctx, script, variables, **options), ctx

    def test_values_flow_between_steps(self, fake_actions):
        report, ctx = self.run([
            {"action": "test.echo", "value": {"id": 5}, "save_as": "first"},
            {"action": "test.echo", "value": "id=${first.id}", "save_as": "second"},
        ])
        assert report["ok"] is True and report["steps_ok"] == 2
        assert report["vars"] == {"first": {"id": 5}, "second": "id=5"}
        assert ctx.calls[1][1] == "id=5"
        assert report["steps"][0]["saved_as"] == "first"

    def test_variable_precedence(self, fake_actions):
        script = {"vars": {"a": "script", "b": "script"},
                  "steps": [{"action": "test.echo", "value": "${a}/${b}", "save_as": "out"}]}
        report, _ = self.run(script, variables={"b": "cli"})
        assert report["vars"]["out"] == "script/cli"

    def test_failure_stops_and_skips_the_rest(self, fake_actions):
        report, ctx = self.run([
            {"action": "test.echo", "value": 1},
            {"action": "test.boom", "message": "kaput", "id": "breaker"},
            {"action": "test.echo", "value": 2},
        ])
        assert report["ok"] is False
        assert [s["status"] for s in report["steps"]] == ["ok", "failed", "skipped"]
        assert report["error"] == "step 2 (test.boom): kaput"
        assert report["steps"][1]["id"] == "breaker"
        assert report["steps"][1]["error_type"] == "runtime_error"
        assert report["steps"][2]["reason"] == "an earlier step failed"
        assert len(ctx.calls) == 2

    def test_on_error_continue_keeps_going_but_fails_the_run(self, fake_actions):
        report, ctx = self.run([
            {"action": "test.boom", "on_error": "continue"},
            {"action": "test.echo", "value": 2},
        ])
        assert report["ok"] is False
        assert [s["status"] for s in report["steps"]] == ["failed", "ok"]
        assert report["steps_failed"] == 1 and report["steps_ignored"] == 0

    def test_on_error_ignore_does_not_fail_the_run(self, fake_actions):
        report, _ = self.run([
            {"action": "test.boom", "on_error": "ignore"},
            {"action": "test.echo", "value": 2},
        ])
        assert report["ok"] is True and "error" not in report
        assert report["steps"][0]["status"] == "failed" and report["steps"][0]["ignored"] is True
        assert report["steps_failed"] == 0 and report["steps_ignored"] == 1

    def test_default_on_error_applies_to_every_step(self, fake_actions):
        script = {"defaults": {"on_error": "continue"},
                  "steps": [{"action": "test.boom"}, {"action": "test.boom"}, {"action": "test.echo"}]}
        report, _ = self.run(script)
        assert [s["status"] for s in report["steps"]] == ["failed", "failed", "ok"]

    def test_continue_on_error_option(self, fake_actions):
        report, _ = self.run([{"action": "test.boom"}, {"action": "test.echo"}],
                             continue_on_error=True)
        assert report["ok"] is False and report["steps"][1]["status"] == "ok"

    def test_retry_until_success(self, fake_actions):
        report, ctx = self.run([{"action": "test.flaky", "succeed_on": 3, "retry": 3, "retry_delay": 0}])
        assert report["ok"] is True and report["steps"][0]["attempts"] == 3
        assert len(ctx.calls) == 3

    def test_retry_exhausted(self, fake_actions):
        report, _ = self.run([{"action": "test.flaky", "succeed_on": 9, "retry": 1, "retry_delay": 0}])
        assert report["ok"] is False and report["steps"][0]["attempts"] == 2
        assert "attempt 2 failed" in report["steps"][0]["error"]

    def test_conditional_steps(self, fake_actions):
        report, ctx = self.run([
            {"action": "test.echo", "value": "", "save_as": "empty"},
            {"action": "test.echo", "value": "skipped", "if": "${empty}"},
            {"action": "test.echo", "value": "ran", "if": "${flag}"},
        ], variables={"flag": "yes"})
        assert [s["status"] for s in report["steps"]] == ["ok", "skipped", "ok"]
        assert report["ok"] is True and report["steps_skipped"] == 1
        assert [c[1] for c in ctx.calls] == ["", "ran"]

    def test_default_timeout_is_injected_unless_set(self, fake_actions):
        script = {"defaults": {"timeout": 7}, "steps": [
            {"action": "test.echo", "value": 1},
            {"action": "test.echo", "value": 2, "timeout": 1},
            {"action": "test.boom", "on_error": "ignore"},          # has no timeout param
        ]}
        report, ctx = self.run(script)
        assert ctx.calls[0][2] == 7.0 and ctx.calls[1][2] == 1.0
        assert report["ok"] is True

    def test_unknown_variable_fails_the_step(self, fake_actions):
        report, _ = self.run([{"action": "test.echo", "value": "${nope}"}])
        assert report["ok"] is False and "Unknown variable" in report["steps"][0]["error"]

    def test_runtime_type_errors_are_step_failures(self, fake_actions):
        report, _ = self.run([{"action": "test.flaky", "succeed_on": "${n}"}], variables={"n": "abc"})
        assert report["ok"] is False and "must be a integer" in report["steps"][0]["error"]

    def test_builtin_set_log_sleep(self, fake_actions):
        started = time.monotonic()
        report, _ = self.run([
            {"action": "set", "name": "a", "value": 1},
            {"action": "set", "vars": {"b": "two", "c": [3]}},
            {"action": "log", "message": "a=${a} b=${b}"},
            {"action": "sleep", "seconds": 0.05},
        ])
        assert report["ok"] is True
        assert report["vars"] == {"a": 1, "b": "two", "c": [3]}
        assert report["steps"][2]["result"] == {"message": "a=1 b=two"}
        assert time.monotonic() - started >= 0.05

    @pytest.mark.parametrize("step,passes", [
        ({"value": "hello world", "contains": "world"}, True),
        ({"value": "hello", "contains": "xyz"}, False),
        ({"value": 5, "equals": 5}, True),
        ({"value": "5", "equals": 5}, True),
        ({"value": 5, "equals": 6}, False),
        ({"value": "a", "not_equals": "b"}, True),
        ({"value": "a", "not_equals": "a"}, False),
        ({"value": "order-1234", "matches": r"^order-\d+$"}, True),
        ({"value": "order-x", "matches": r"^order-\d+$"}, False),
        ({"value": ["a", "b"], "contains": "b"}, True),
        ({"value": "yes"}, True),
        ({"value": ""}, False),
        ({"value": 0}, False),
    ])
    def test_assert_on_values(self, fake_actions, step, passes):
        report, _ = self.run([{"action": "assert", **step}])
        assert report["ok"] is passes
        if not passes:
            assert "Assertion failed" in report["error"]

    def test_assert_message_and_expression(self, fake_actions):
        ctx = FakeContext(FakePage({"document.title": "Home"}))
        report, _ = self.run([
            {"action": "assert", "expression": "document.title", "equals": "Home", "save_as": "title"},
            {"action": "assert", "expression": "window.missing", "message": "widget not loaded"},
        ], ctx=ctx)
        assert report["vars"]["title"] == "Home"
        assert report["ok"] is False and "widget not loaded" in report["error"]
        assert "document.title" in ctx._page.evaluated[0]

    def test_report_shape_and_console(self, fake_actions):
        report, _ = self.run([{"action": "test.echo", "value": 1}])
        assert set(report) >= {"name", "ok", "started_at", "duration_ms", "steps_total", "steps_ok",
                               "steps_failed", "steps_ignored", "steps_skipped", "steps", "vars", "console"}
        assert report["console"] == [{"level": "log", "text": "from page"}]
        json.dumps(report)

    def test_long_values_are_shortened_in_the_report_only(self, fake_actions):
        big = "x" * 5000
        report, _ = self.run([
            {"action": "test.echo", "value": big, "save_as": "big"},
            {"action": "test.echo", "value": "${big}", "save_as": "copy"},
        ])
        shown = report["steps"][0]["result"]["value"]
        assert len(shown) < 2100 and shown.endswith("[5000 chars]")
        assert report["steps"][1]["status"] == "ok"

    def test_step_callback(self, fake_actions):
        seen = []
        self.run([{"action": "test.echo"}, {"action": "test.boom"}, {"action": "test.echo"}],
                 on_step=lambda record: seen.append((record["index"], record["status"])))
        assert seen == [(1, "ok"), (2, "failed"), (3, "skipped")]

    def test_invalid_script_is_rejected_before_running(self, fake_actions):
        ctx = FakeContext()
        with pytest.raises(script_mod.ScriptError, match="Invalid script"):
            script_mod.run_script(ctx, {"steps": [{"action": "test.echo"}, {"action": "nope.x"}]})
        assert ctx.calls == []

    def test_untrusted_scripts_cannot_use_local_params(self, fake_actions):
        steps = [{"action": "test.save", "output": "/tmp/x"}]
        report, _ = self.run(steps)
        assert report["ok"] is True
        with pytest.raises(script_mod.ScriptError, match="host machine"):
            self.run(steps, allow_local=False)

    def test_script_dir_variable(self, fake_actions):
        report, _ = self.run([{"action": "test.echo", "value": "${script_dir}/a.js", "save_as": "p"}],
                             script_dir="/opt/flows")
        assert report["vars"]["p"] == "/opt/flows/a.js"
        assert "script_dir" not in report["vars"]


class TestLoadScript:
    def test_json_file_gets_a_default_name(self, tmp_path):
        path = tmp_path / "flow.json"
        path.write_text(json.dumps({"steps": [{"action": "page.info"}]}))
        script = script_mod.load_script(str(path))
        assert script["name"] == "flow" and len(script["steps"]) == 1

    def test_list_file(self, tmp_path):
        path = tmp_path / "steps.json"
        path.write_text(json.dumps([{"action": "page.info"}]))
        assert script_mod.load_script(str(path))["steps"] == [{"action": "page.info"}]

    def test_yaml_file(self, tmp_path):
        pytest.importorskip("yaml")
        path = tmp_path / "flow.yaml"
        path.write_text("name: y\nsteps:\n  - action: page.open\n    url: https://example.com\n")
        script = script_mod.load_script(str(path))
        assert script["name"] == "y" and script["steps"][0]["url"] == "https://example.com"
        assert script_mod.validate_script(script) == []

    def test_errors(self, tmp_path):
        with pytest.raises(script_mod.ScriptError, match="not found"):
            script_mod.load_script(str(tmp_path / "missing.json"))
        bad = tmp_path / "bad.json"
        bad.write_text("{oops")
        with pytest.raises(script_mod.ScriptError, match="Invalid JSON"):
            script_mod.load_script(str(bad))
        scalar = tmp_path / "scalar.json"
        scalar.write_text("42")
        with pytest.raises(script_mod.ScriptError, match="must be an object"):
            script_mod.load_script(str(scalar))


# ── HTTP API (routing and security, no browser) ──────────────────

TOKEN = "unit-test-token-0123456789"


def api_call(api, method, path, body=None, token=TOKEN, headers=None):
    """Call the API's router directly; returns (status, payload) like the server would."""
    all_headers = {}
    if token:
        all_headers["Authorization"] = f"Bearer {token}"
    raw = None
    if body is not None:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        all_headers["Content-Type"] = "application/json"
    all_headers.update(headers or {})
    try:
        return api.handle(method, path, all_headers, raw)
    except Exception as exc:
        status, kind = server_mod.error_status(exc)
        return status, {"ok": False, "error": {"type": kind, "message": str(exc)}}


class TestApiRouting:
    @pytest.fixture
    def api(self, tmp_path):
        scripts = tmp_path / "scripts"
        scripts.mkdir()
        (scripts / "hello.json").write_text(json.dumps({
            "description": "demo", "vars": {"who": "x"},
            "steps": [{"action": "log", "message": "hi ${who}"}]}))
        (scripts / "broken.json").write_text("{nope")
        (scripts / "notes.txt").write_text("ignored")
        return server_mod.ChromeApi("api", token=TOKEN, scripts_dir=str(scripts))

    def test_health_needs_no_token(self, api):
        status, payload = api_call(api, "GET", "/health", token=None)
        assert status == 200 and payload["ok"] is True and payload["version"] == __version__

    def test_token_required_everywhere_else(self, api):
        for path in ("/v1/actions", "/v1/page/info", "/v1/scripts", "/nope"):
            status, payload = api_call(api, "GET", path, token=None)
            assert status == 401 and payload["error"]["type"] == "unauthorized", path
        status, _ = api_call(api, "GET", "/v1/actions", token="wrong-token-wrong-token")
        assert status == 401

    def test_token_via_x_api_key(self, api):
        status, _ = api_call(api, "GET", "/v1/actions", token=None, headers={"X-API-Key": TOKEN})
        assert status == 200

    def test_actions_listing(self, api):
        status, payload = api_call(api, "GET", "/v1/actions")
        assert status == 200
        result = payload["result"]
        assert result["local_params_allowed"] is False
        assert {"page.open", "dom.click", "js.eval"} <= {a["action"] for a in result["actions"]}

    def test_unknown_paths(self, api):
        assert api_call(api, "GET", "/v2/page/info")[0] == 404
        assert api_call(api, "POST", "/v1/page/teleport", {})[0] == 404
        assert api_call(api, "GET", "/v1/a/b/c/d")[0] == 404

    def test_state_changing_actions_reject_get(self, api):
        status, payload = api_call(api, "GET", "/v1/page/open?url=https://example.com")
        assert status == 405 and "use POST" in payload["error"]["message"]

    def test_body_must_be_json(self, api):
        status, payload = api_call(api, "POST", "/v1/page/open", b"url=https://example.com",
                                   headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert status == 415 and payload["error"]["type"] == "unsupported_media_type"
        assert api_call(api, "POST", "/v1/page/open", b"{oops")[0] == 400
        assert api_call(api, "POST", "/v1/page/open", b"[1, 2]")[0] == 400

    def test_validation_errors_are_400(self, api):
        status, payload = api_call(api, "POST", "/v1/dom/click", {})
        assert status == 400 and "missing required parameter" in payload["error"]["message"]
        status, payload = api_call(api, "POST", "/v1/page/open", {"url": "https://x.test", "zoom": 2})
        assert status == 400 and "unknown parameter" in payload["error"]["message"]

    def test_local_params_are_forbidden_by_default(self, api):
        status, payload = api_call(api, "POST", "/v1/capture/screenshot", {"output": "/tmp/x.png"})
        assert status == 403 and payload["error"]["type"] == "forbidden"
        status, _ = api_call(api, "POST", "/v1/browser/start", {"chrome_path": "/bin/sh"})
        assert status == 403
        status, _ = api_call(api, "POST", "/v1/browser/start", {"arg": ["--disable-web-security"]})
        assert status == 403

    def test_browser_not_running_is_409(self, api):
        status, payload = api_call(api, "GET", "/v1/page/info")
        assert status == 409 and payload["error"]["type"] == "browser_not_running"
        status, payload = api_call(api, "POST", "/v1/page/open", {"url": "https://example.com"})
        assert status == 409

    def test_browser_status_works_without_browser(self, api):
        status, payload = api_call(api, "GET", "/v1/browser/status")
        assert status == 200 and payload["result"] == {
            "session": "api", "running": False,
            "autorun": {"scripts": 0, "enabled": 0, "injector_running": False}}

    def test_dashes_in_paths_map_to_underscores(self, api, monkeypatch):
        monkeypatch.setitem(ACTIONS, "test.two_words", Action(
            "test.two_words", lambda ctx: {"hit": True}, "Demo.", readonly=True))
        status, payload = api_call(api, "GET", "/v1/test/two-words")
        assert status == 200 and payload["result"] == {"hit": True}

    def test_get_query_params_are_coerced(self, api, monkeypatch):
        monkeypatch.setitem(ACTIONS, "test.q", Action(
            "test.q", lambda ctx, n=0, flag=False: {"n": n, "flag": flag}, "Demo.",
            [Param("n", int, help="n"), Param("flag", bool, help="f")], readonly=True))
        status, payload = api_call(api, "GET", "/v1/test/q?n=5&flag=true")
        assert status == 200 and payload["result"] == {"n": 5, "flag": True}

    def test_binary_results_honour_accept_header(self, api, monkeypatch):
        import base64
        data = base64.b64encode(b"\x89PNG fake").decode()
        monkeypatch.setitem(ACTIONS, "test.image", Action(
            "test.image", lambda ctx: {"data_base64": data, "mime_type": "image/png"}, "Demo."))
        status, payload = api_call(api, "POST", "/v1/test/image", {}, headers={"Accept": "image/png"})
        assert status == 200 and payload == (b"\x89PNG fake", "image/png")
        status, payload = api_call(api, "POST", "/v1/test/image", {})
        assert payload["result"]["data_base64"] == data

    def test_inline_script_runs_builtins(self, api):
        status, payload = api_call(api, "POST", "/v1/script/run", {
            "steps": [{"action": "set", "name": "x", "value": "${y}"},
                      {"action": "assert", "value": "${x}", "equals": 2}],
            "vars": {"y": 2}})
        assert status == 200 and payload["ok"] is True
        assert payload["result"]["vars"] == {"y": 2, "x": 2}

    def test_failed_script_reports_ok_false(self, api):
        status, payload = api_call(api, "POST", "/v1/script/run",
                                   {"script": {"steps": [{"action": "assert", "value": ""}]}})
        assert status == 200 and payload["ok"] is False and "Assertion failed" in payload["result"]["error"]

    def test_inline_script_validation(self, api):
        status, payload = api_call(api, "POST", "/v1/script/run", {})
        assert status == 400
        status, payload = api_call(api, "POST", "/v1/script/run", {"steps": [{"action": "nope"}]})
        assert status == 400 and payload["error"]["type"] == "invalid_script"
        status, payload = api_call(api, "POST", "/v1/script/run",
                                   {"steps": [{"action": "capture.pdf", "output": "/tmp/x.pdf"}]})
        assert status == 400 and "host machine" in payload["error"]["message"]
        status, payload = api_call(api, "POST", "/v1/script/run",
                                   {"steps": [{"action": "log", "message": "x"}], "vars": [1]})
        assert status == 400
        assert api_call(api, "GET", "/v1/script/run")[0] == 405

    def test_stored_scripts(self, api):
        status, payload = api_call(api, "GET", "/v1/scripts")
        scripts = {s["name"]: s for s in payload["result"]["scripts"]}
        assert set(scripts) == {"hello", "broken"}
        assert scripts["hello"]["steps"] == 1 and scripts["hello"]["vars"] == ["who"]
        assert "error" in scripts["broken"]

        status, payload = api_call(api, "POST", "/v1/scripts/hello/run", {"vars": {"who": "api"}})
        assert status == 200 and payload["ok"] is True
        assert payload["result"]["steps"][0]["result"]["message"] == "hi api"

    @pytest.mark.parametrize("name", ["missing", "..%2Fhello", "hello.json%00", ".."])
    def test_stored_script_lookup_is_confined(self, api, name):
        status, _ = api_call(api, "POST", f"/v1/scripts/{name}/run", {})
        assert status in (400, 404)

    def test_no_scripts_dir(self):
        api = server_mod.ChromeApi("api", token=TOKEN)
        assert api_call(api, "GET", "/v1/scripts")[1]["result"] == {"scripts": []}
        assert api_call(api, "POST", "/v1/scripts/hello/run", {})[0] == 404

    def test_error_status_mapping(self):
        assert server_mod.error_status(ValueError("x")) == (400, "invalid_request")
        assert server_mod.error_status(PermissionError("x")) == (403, "forbidden")
        assert server_mod.error_status(errors.PageTimeout("Timed out after 3s waiting")) == (504, "timeout")
        assert server_mod.error_status(errors.JSError("boom")) == (422, "javascript_error")
        assert server_mod.error_status(errors.ElementNotFound("x")) == (404, "element_not_found")
        assert server_mod.error_status(errors.NavigationError("x")) == (502, "navigation_error")
        assert server_mod.error_status(errors.BrowserNotRunning("x")) == (409, "browser_not_running")
        assert server_mod.error_status(errors.ChromeNotFound("x")) == (503, "dependency_error")
        assert server_mod.error_status(script_mod.ScriptError("x")) == (400, "invalid_script")
        assert server_mod.error_status(cdp_mod.CDPTimeout("slow")) == (504, "timeout")
        assert server_mod.error_status(cdp_mod.CDPClosed("gone")) == (502, "browser_error")
        assert server_mod.error_status(RuntimeError("other")) == (500, "runtime_error")
        assert server_mod.error_status(KeyError("x")) == (500, "internal_error")

    def test_host_helpers(self):
        assert server_mod.host_only("127.0.0.1:8787") == "127.0.0.1"
        assert server_mod.host_only("localhost") == "localhost"
        assert server_mod.host_only("[::1]:8787") == "::1"
        assert server_mod.host_only(None) == ""
        assert server_mod.is_loopback("LOCALHOST") and server_mod.is_loopback("[::1]")
        assert not server_mod.is_loopback("0.0.0.0") and not server_mod.is_loopback("evil.test")


class TestApiServer:
    """Real sockets on an ephemeral port (still no browser)."""

    def _serve(self, **kwargs):
        httpd, api, token = server_mod.create_server(port=0, session_name="srv", quiet=True, **kwargs)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        return httpd, token, f"http://127.0.0.1:{httpd.server_address[1]}"

    def _request(self, url, method="GET", body=None, headers=None):
        request = urllib.request.Request(url, data=body, method=method, headers=headers or {})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=10) as response:
                return response.status, json.loads(response.read()), dict(response.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read()), dict(exc.headers)

    def test_token_is_generated_and_enforced(self):
        httpd, token, base = self._serve()
        try:
            assert len(token) >= 32
            assert self._request(base + "/health")[0] == 200
            assert self._request(base + "/v1/actions")[0] == 401
            status, payload, headers = self._request(
                base + "/v1/browser/status", headers={"Authorization": f"Bearer {token}"})
            assert status == 200 and payload["result"]["running"] is False
            assert headers["Content-Type"].startswith("application/json")
            assert headers["Cache-Control"] == "no-store"
            assert "Access-Control-Allow-Origin" not in headers
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_no_auth_checks_host_header(self):
        httpd, token, base = self._serve(no_auth=True)
        try:
            assert token is None
            assert self._request(base + "/v1/browser/status")[0] == 200
            status, payload, _ = self._request(base + "/v1/browser/status", headers={"Host": "evil.test"})
            assert status == 403 and "loopback" in payload["error"]["message"]
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_preflight_other_methods_and_big_bodies(self):
        httpd, token, base = self._serve()
        auth = {"Authorization": f"Bearer {token}"}
        try:
            status, _, headers = self._request(base + "/v1/page/open", method="OPTIONS", headers={
                "Origin": "https://evil.test", "Access-Control-Request-Method": "POST"})
            assert status == 405 and "Access-Control-Allow-Origin" not in headers
            assert self._request(base + "/v1/page/open", method="DELETE", headers=auth)[0] == 405
            # Declare an oversized body without sending it: the server must answer
            # 413 from the Content-Length alone instead of reading 10 MiB first.
            import socket
            with socket.create_connection(httpd.server_address[:2], timeout=10) as raw:
                raw.sendall((
                    "POST /v1/page/open HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                    f"Authorization: Bearer {token}\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {server_mod.MAX_BODY_BYTES + 1}\r\n\r\n").encode())
                response = b""
                while b"payload_too_large" not in response:
                    chunk = raw.recv(4096)
                    if not chunk:
                        break
                    response += chunk
            assert response.startswith(b"HTTP/1.1 413") or response.startswith(b"HTTP/1.0 413")
            assert b"payload_too_large" in response
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_create_server_refuses_unsafe_configs(self):
        with pytest.raises(ValueError, match="--no-auth is only allowed"):
            server_mod.create_server(host="0.0.0.0", port=0, no_auth=True)
        with pytest.raises(ValueError, match="at least 16 characters"):
            server_mod.create_server(port=0, token="short")
        with pytest.raises(ValueError, match="Scripts directory not found"):
            server_mod.create_server(port=0, scripts_dir="/definitely/not/here")

    def test_port_in_use(self):
        httpd, _, base = self._serve()
        try:
            with pytest.raises(RuntimeError, match="Cannot listen"):
                server_mod.create_server(port=httpd.server_address[1])
        finally:
            httpd.shutdown()
            httpd.server_close()


# ── CLI surface ──────────────────────────────────────────────────

class TestCli:
    @pytest.fixture
    def cli(self):
        from cli_anything.chrome.chrome_cli import cli
        runner = CliRunner()

        def invoke(*args):
            return runner.invoke(cli, list(args), catch_exceptions=False)
        return invoke

    def test_help_lists_every_group(self, cli):
        result = cli("--help")
        assert result.exit_code == 0
        for group in list(GROUP_HELP) + ["script", "serve", "repl"]:
            assert group in result.output

    def test_version(self, cli):
        assert __version__ in cli("--version").output

    def test_every_action_has_a_command(self, cli):
        from cli_anything.chrome.chrome_cli import cli as root
        for name, spec in ACTIONS.items():
            group = root.commands[spec.group]
            assert spec.command.replace("_", "-") in group.commands, name
        result = cli("dom", "click", "--help")
        assert result.exit_code == 0 and "--wait-nav" in result.output and "--tab" in result.output

    def test_boolean_flag_shapes(self, cli):
        start = cli("browser", "start", "--help").output
        assert "--headless / --headed" in start and "--no-sandbox" in start
        assert "--background / --no-background" in cli("capture", "pdf", "--help").output

    def test_status_json_when_stopped(self, cli):
        result = cli("--json", "browser", "status")
        assert result.exit_code == 0
        assert json.loads(result.output)["running"] is False

    def test_errors_are_json_with_exit_code_1(self, cli):
        result = cli("--json", "page", "info")
        assert result.exit_code == 1
        payload = json.loads(result.output)
        assert payload["type"] == "browser_not_running" and "browser start" in payload["error"]

    def test_errors_in_human_mode_go_to_stderr(self, cli):
        result = cli("page", "open", "javascript:alert(1)")
        assert result.exit_code == 1 and "Blocked URL scheme" in result.stderr

    def test_missing_argument_is_a_usage_error(self, cli):
        assert cli("page", "open").exit_code == 2

    def test_invalid_session_name(self, cli):
        result = cli("--session", "../evil", "browser", "status")
        assert result.exit_code == 2 and "session name" in result.output + result.stderr

    def test_session_from_environment(self, cli, monkeypatch):
        monkeypatch.setenv("CLI_ANYTHING_CHROME_SESSION", "from-env")
        assert json.loads(cli("--json", "browser", "status").output)["session"] == "from-env"
        assert json.loads(cli("--json", "-s", "flag", "browser", "status").output)["session"] == "flag"

    def test_autorun_lifecycle_without_browser(self, cli, tmp_path):
        source = tmp_path / "tweak.js"
        source.write_text("document.title = 'x'")
        added = json.loads(cli("--json", "autorun", "add", str(source),
                               "--match", "https://a.test/*", "--match", "https://b.test/*",
                               "--run-at", "start").output)
        assert added["match"] == ["https://a.test/*", "https://b.test/*"] and added["run_at"] == "start"
        assert json.loads(cli("--json", "autorun", "list").output)["count"] == 1
        assert cli("autorun", "show", "tweak").output.strip() == "document.title = 'x'"
        assert cli("--json", "autorun", "add", str(source)).exit_code == 1      # duplicate name
        assert cli("--json", "autorun", "add", str(source), "--replace").exit_code == 0
        assert json.loads(cli("--json", "autorun", "remove", "tweak").output)["name"] == "tweak"
        assert json.loads(cli("--json", "autorun", "list").output)["count"] == 0

    def test_json_option_is_parsed(self, cli):
        result = cli("--json", "js", "run", "--code", "return 1", "--args", "{not json")
        assert result.exit_code == 1 and "not valid JSON" in json.loads(result.output)["error"]

    def test_script_example_is_runnable_input(self, cli, tmp_path):
        example = cli("script", "example").output
        path = tmp_path / "example.json"
        path.write_text(example)
        result = cli("--json", "script", "validate", str(path))
        assert result.exit_code == 0 and json.loads(result.output)["valid"] is True

    def test_script_validate_reports_problems(self, cli, tmp_path):
        path = tmp_path / "bad.json"
        path.write_text(json.dumps({"steps": [{"action": "page.opn"}, {"action": "dom.click"}]}))
        result = cli("--json", "script", "validate", str(path))
        payload = json.loads(result.output)
        assert result.exit_code == 1 and payload["valid"] is False and len(payload["problems"]) == 2

    def test_script_run_rejects_invalid_scripts(self, cli, tmp_path):
        path = tmp_path / "bad.json"
        path.write_text(json.dumps({"steps": [{"action": "nope.x"}]}))
        result = cli("--json", "script", "run", str(path))
        assert result.exit_code == 1 and json.loads(result.output)["type"] == "invalid_script"

    def test_script_run_builtins_only(self, cli, tmp_path):
        path = tmp_path / "flow.json"
        report_path = tmp_path / "out" / "report.json"
        path.write_text(json.dumps({"vars": {"who": "nobody"}, "steps": [
            {"action": "log", "message": "hello ${who} x${n}"},
            {"action": "assert", "value": "${n}", "equals": 3},
        ]}))
        result = cli("--json", "script", "run", str(path), "-v", "who=world", "-v", "n=3",
                     "--report", str(report_path))
        assert result.exit_code == 0
        report = json.loads(result.output)
        assert report["ok"] is True and report["steps"][0]["result"]["message"] == "hello world x3"
        assert json.loads(report_path.read_text())["name"] == "flow"

    def test_script_run_failure_exit_code_and_human_output(self, cli, tmp_path):
        path = tmp_path / "flow.json"
        path.write_text(json.dumps({"steps": [
            {"action": "assert", "value": "", "message": "empty"},
            {"action": "log", "message": "never"},
        ]}))
        result = cli("script", "run", str(path))
        assert result.exit_code == 1
        assert "✗" in result.output and "FAILED: 0/2 steps ok" in result.output

    def test_script_run_repeat_emits_json_lines(self, cli, tmp_path):
        path = tmp_path / "flow.json"
        path.write_text(json.dumps({"steps": [{"action": "log", "message": "tick"}]}))
        result = cli("--json", "script", "run", str(path), "--repeat", "3", "--every", "0.01")
        lines = [json.loads(line) for line in result.output.strip().splitlines()]
        assert result.exit_code == 0 and [line["run"] for line in lines] == [1, 2, 3]

    def test_script_run_vars_file(self, cli, tmp_path):
        path = tmp_path / "flow.json"
        path.write_text(json.dumps({"steps": [{"action": "assert", "value": "${a}${b}", "equals": "12"}]}))
        vars_file = tmp_path / "vars.json"
        vars_file.write_text(json.dumps({"a": 1, "b": 9}))
        assert cli("--json", "script", "run", str(path), "--vars-file", str(vars_file),
                   "-v", "b=2").exit_code == 0

    def test_script_actions_listing(self, cli):
        payload = json.loads(cli("--json", "script", "actions").output)
        assert len(payload["actions"]) == len(ACTIONS)
        assert {b["action"] for b in payload["builtins"]} == set(script_mod.BUILTINS)
        assert "save_as" in payload["step_options"]
        only_js = json.loads(cli("--json", "script", "actions", "--group", "js").output)
        assert {a["action"] for a in only_js["actions"]} == {"js.eval", "js.run"}
        assert cli("--json", "script", "actions", "--group", "nope").exit_code == 1

    def test_serve_refuses_no_auth_on_public_bind(self, cli):
        result = cli("--json", "serve", "--host", "0.0.0.0", "--port", "0", "--no-auth")
        assert result.exit_code == 1 and "--no-auth is only allowed" in json.loads(result.output)["error"]

class TestOutputEncoding:
    """Captured output on Windows uses a legacy code page; nothing may crash."""

    SCRIPT = {"name": "enc", "steps": [
        {"action": "set", "name": "v", "value": "中文 ไทย ✓ 😀"},
        {"action": "log", "message": "got ${v}"},
    ]}

    def _run(self, tmp_path, encoding, *args):
        path = tmp_path / "enc.json"
        path.write_text(json.dumps(self.SCRIPT), encoding="utf-8")
        env = dict(os.environ, PYTHONIOENCODING=encoding,
                   CLI_ANYTHING_CHROME_HOME=str(tmp_path / "home"))
        argv = [sys.executable, "-m", "cli_anything.chrome", *args, "script", "run", str(path)]
        return subprocess.run(argv, capture_output=True, env=env, timeout=60)

    @pytest.mark.parametrize("encoding", ["cp874", "cp936", "cp1252", "ascii"])
    def test_json_survives_legacy_code_page(self, tmp_path, encoding):
        proc = self._run(tmp_path, encoding, "--json")
        assert proc.returncode == 0, proc.stderr.decode(encoding, "replace")
        report = json.loads(proc.stdout.decode(encoding))
        assert report["ok"] is True
        assert report["vars"]["v"] == "中文 ไทย ✓ 😀"      # nothing lost, only escaped

    def test_json_stays_readable_on_utf8(self, tmp_path):
        proc = self._run(tmp_path, "utf-8", "--json")
        assert proc.returncode == 0
        assert "中文 ไทย ✓ 😀" in proc.stdout.decode("utf-8")

    @pytest.mark.parametrize("encoding", ["cp874", "cp936"])
    def test_human_output_uses_ascii_marks(self, tmp_path, encoding):
        proc = self._run(tmp_path, encoding)
        assert proc.returncode == 0, proc.stderr.decode(encoding, "replace")
        text = proc.stdout.decode(encoding)
        assert "> enc" in text
        assert "ok  1. set" in text
        assert "OK: 2/2 steps ok" in text

    def test_human_output_keeps_symbols_on_utf8(self, tmp_path):
        text = self._run(tmp_path, "utf-8").stdout.decode("utf-8")
        assert "▶ enc" in text and "✓  1. set" in text

    def test_json_text_falls_back_only_when_needed(self, monkeypatch):
        from cli_anything.chrome import chrome_cli as cli_mod

        class Stream:
            encoding = "cp874"
        monkeypatch.setattr(sys, "stdout", Stream())
        assert cli_mod._json_text({"a": "ไทย"}, indent=None) == '{"a": "ไทย"}'
        assert cli_mod._json_text({"a": "中"}, indent=None) == '{"a": "\\u4e2d"}'
        assert cli_mod._glyph("✓", "ok") == "ok"
        Stream.encoding = "no-such-codec"
        assert cli_mod._json_text({"a": "中"}, indent=None) == '{"a": "\\u4e2d"}'
