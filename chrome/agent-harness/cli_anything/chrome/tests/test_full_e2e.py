"""End-to-end tests for cli-anything-chrome.

These drive a REAL Chrome/Chromium through the installed CLI, the script
runner, the auto-run injector and the HTTP API, against a small website served
from this process. Chrome is a hard requirement: if it is missing the tests
fail with install instructions (they are never skipped).

Point the tests at a specific binary with CLI_ANYTHING_CHROME_PATH.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


def _resolve_cli(name):
    """Resolve installed CLI command; falls back to python -m for dev.

    Set env CLI_ANYTHING_FORCE_INSTALLED=1 to require the installed command.
    """
    force = os.environ.get("CLI_ANYTHING_FORCE_INSTALLED", "").strip() == "1"
    path = shutil.which(name)
    if path:
        print(f"[_resolve_cli] Using installed command: {path}")
        return [path]
    if force:
        raise RuntimeError(f"{name} not found in PATH. Install with: pip install -e .")
    module = name.replace("cli-anything-", "cli_anything.") + "." + name.split("-")[-1] + "_cli"
    print(f"[_resolve_cli] Falling back to: {sys.executable} -m {module}")
    return [sys.executable, "-m", module]


CLI_BASE = _resolve_cli("cli-anything-chrome")
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


# ── test website ─────────────────────────────────────────────────

PAGES = {
    "/": """<!doctype html><html><head><title>Home Page</title></head><body>
<h1>Hello Chrome</h1>
<p class="item">first</p><p class="item">second</p><p class="item">third</p>
<a id="next" href="/form">Go to form</a>
<a id="popup" href="/popup-target" target="_blank">Open popup</a>
<button id="btn" onclick="document.getElementById('out').textContent='clicked ' + (++window.n)">Press</button>
<div id="out"></div>
<div id="hover" onmouseover="this.textContent='hovered'" style="width:120px;height:30px">hover me</div>
<div id="late"></div>
<div id="hidden" style="display:none">secret</div>
<script>
window.n = 0;
setTimeout(() => { document.getElementById('late').innerHTML = '<span id="arrived">here</span>'; }, 400);
console.log('home loaded');
</script>
<div style="height:3000px"></div><div id="bottom">the end</div>
</body></html>""",
    "/form": """<!doctype html><html><head><title>Form Page</title></head><body>
<form id="f" onsubmit="event.preventDefault(); document.getElementById('result').textContent =
  document.getElementById('q').value + '|' + document.getElementById('color').value">
<input id="q" name="q" value="old">
<select id="color"><option value="r">Red</option><option value="g">Green</option><option value="b">Blue</option></select>
<input id="file" type="file" onchange="document.getElementById('picked').textContent = this.files[0].name + ':' + this.files[0].size">
<textarea id="area"></textarea>
<button type="submit">Submit</button>
</form>
<div id="result"></div><div id="picked"></div><div id="keys"></div>
<script>
document.getElementById('area').addEventListener('keydown', e => {
  document.getElementById('keys').textContent += (e.ctrlKey ? 'C-' : '') + e.key + ' ';
});
</script>
</body></html>""",
    "/popup-target": """<!doctype html><html><head><title>Popup</title></head><body><h1>Popup page</h1></body></html>""",
    "/dialogs": """<!doctype html><html><head><title>Dialogs</title></head><body>
<button id="alert" onclick="alert('heads up'); document.title='after alert'">alert</button>
<button id="confirm" onclick="document.title = 'confirm:' + confirm('sure?')">confirm</button>
</body></html>""",
    "/frames": """<!doctype html><html><head><title>Frames</title></head><body>
<h1>Outer</h1><iframe id="inner" src="/popup-target"></iframe></body></html>""",
    "/csp": """<!doctype html><html><head><title>Strict CSP</title></head><body><h1>Locked down</h1></body></html>""",
    "/admin/panel": """<!doctype html><html><head><title>Admin</title></head><body><h1>Admin</h1></body></html>""",
    "/unicode": """<!doctype html><html><head><meta charset="utf-8"><title>你好</title></head>
<body><h1>浏览器自动化</h1><input id="q"></body></html>""",
}


class SiteHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/slow":
            time.sleep(1.5)
            path = "/"
        if path == "/whoami":
            body = json.dumps({"cookie": self.headers.get("Cookie", ""),
                               "user_agent": self.headers.get("User-Agent", "")}).encode()
            self._send(200, body, "application/json")
            return
        if path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/form")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        page = PAGES.get(path)
        if page is None:
            self._send(404, b"<html><head><title>Not Found</title></head><body>nope</body></html>", "text/html")
            return
        headers = {}
        if path == "/csp":
            headers["Content-Security-Policy"] = "default-src 'none'; script-src 'none'"
        self._send(200, page.encode("utf-8"), "text/html; charset=utf-8", headers)

    def _send(self, status, body, content_type, headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# ── fixtures ─────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def site():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), SiteHandler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    """Private state directory, so tests never touch the user's sessions."""
    home = tmp_path_factory.mktemp("chrome-home")
    environ = dict(os.environ)
    environ["CLI_ANYTHING_CHROME_HOME"] = str(home)
    for var in ("CLI_ANYTHING_CHROME_SESSION", "CLI_ANYTHING_CHROME_ALLOWED_SCHEMES",
                "CLI_ANYTHING_CHROME_BLOCK_PRIVATE", "CLI_ANYTHING_CHROME_NO_INJECTOR",
                "CLI_ANYTHING_CHROME_TOKEN"):
        environ.pop(var, None)
    return environ


class Cli:
    """Runs the installed command as a real user or agent would."""

    def __init__(self, environ):
        self.environ = environ

    def run(self, *args, check=True, timeout=90, input=None):
        result = subprocess.run(CLI_BASE + [str(a) for a in args], capture_output=True, text=True,
                                env=self.environ, timeout=timeout, input=input)
        if check and result.returncode != 0:
            raise AssertionError(
                f"command failed ({result.returncode}): {' '.join(map(str, args))}\n"
                f"stdout: {result.stdout}\nstderr: {result.stderr}")
        return result

    def json(self, *args, **kwargs):
        result = self.run("--json", *args, **kwargs)
        return json.loads(result.stdout)

    def fail(self, *args, **kwargs):
        result = self.run("--json", *args, check=False, **kwargs)
        assert result.returncode == 1, f"expected failure, got {result.returncode}: {result.stdout}"
        return json.loads(result.stdout)


@pytest.fixture(scope="module")
def chrome(env):
    """One real browser for the module, started and stopped through the CLI."""
    from cli_anything.chrome.utils.chrome_backend import find_chrome
    binary = find_chrome()          # raises with install instructions when Chrome is missing
    print(f"\n  Chrome binary: {binary}")
    cli = Cli(env)
    started = cli.json("browser", "start", "--window-size", "1024x768")
    assert started["running"] is True, started
    print(f"  Browser: {started.get('browser')} (pid {started.get('pid')}, port {started.get('port')})")
    yield cli
    cli.run("browser", "stop", check=False)
    time.sleep(0.3)


@pytest.fixture
def home(chrome, site):
    """Fresh home page in the active tab, with no auto-run scripts left over."""
    chrome.run("autorun", "clear")
    tabs = chrome.json("tab", "list")["tabs"]
    for tab in tabs[1:]:
        chrome.run("tab", "close", tab["id"])
    chrome.run("page", "open", site + "/")
    return chrome


def wait_until(predicate, timeout=8.0, interval=0.1):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return predicate()


# ── CLI basics ───────────────────────────────────────────────────

class TestCLISubprocess:
    def test_help(self, env):
        result = Cli(env).run("--help")
        assert "script" in result.stdout and "autorun" in result.stdout and "serve" in result.stdout

    def test_status_before_start_and_errors(self, env, tmp_path):
        environ = dict(env, CLI_ANYTHING_CHROME_HOME=str(tmp_path / "empty-home"))
        cli = Cli(environ)
        assert cli.json("browser", "status")["running"] is False
        error = cli.fail("page", "info")
        assert error["type"] == "browser_not_running"

    def test_repl_runs_piped_commands(self, home):
        result = home.run(input="page info\n--json js eval '1 + 1'\nbogus command\nquit\n")
        assert "Home Page" in result.stdout
        assert '"value": 2' in result.stdout
        assert result.returncode == 0


class TestBrowserLifecycle:
    def test_status_and_version(self, chrome):
        status = chrome.json("browser", "status")
        assert status["running"] is True and status["headless"] is True
        assert status["port"] > 0 and status["tabs"] >= 1
        version = chrome.json("browser", "version")
        assert "Chrome" in version["browser"] or "Chromium" in version["browser"] or "Edg" in version["browser"]
        print(f"\n  {version['browser']} / protocol {version['protocol']}")

    def test_start_is_idempotent(self, chrome):
        before = chrome.json("browser", "status")
        again = chrome.json("browser", "start")
        assert again["already_running"] is True and again["port"] == before["port"]

    def test_window_size_applied(self, home):
        assert home.json("js", "eval", "[window.innerWidth, window.innerHeight]")["value"] == [1024, 768]

    def test_second_session_is_isolated_and_connect_attaches(self, chrome, site):
        other = chrome.json("--session", "second", "browser", "start", "--temp-profile")
        try:
            main = chrome.json("browser", "status")
            assert other["port"] != main["port"] and other["pid"] != main["pid"]
            chrome.run("--session", "second", "page", "open", site + "/form")
            assert chrome.json("--session", "second", "page", "info")["title"] == "Form Page"
            assert chrome.json("page", "info")["title"] != "Form Page"

            # a third session attaches to the second browser instead of launching one
            attached = chrome.json("--session", "third", "browser", "connect", "--port", other["port"])
            assert attached["running"] is True and attached["owned"] is False
            assert chrome.json("--session", "third", "page", "info")["title"] == "Form Page"
            # stopping an attached session must not kill a browser it does not own
            released = chrome.json("--session", "third", "browser", "stop")
            assert released["stopped"] is False
            assert chrome.json("--session", "second", "browser", "status")["running"] is True
        finally:
            stopped = chrome.json("--session", "second", "browser", "stop")
        assert stopped["stopped"] is True
        assert chrome.json("--session", "second", "browser", "status")["running"] is False
        assert not os.path.exists(other["user_data_dir"]), "temporary profile should be deleted"
        assert chrome.json("browser", "status")["running"] is True

    def test_start_reattaches_to_a_browser_the_session_lost_track_of(self, chrome, site):
        """The session file is gone but the browser still owns the profile."""
        from cli_anything.chrome.utils import chrome_backend as backend
        home = chrome.environ["CLI_ANYTHING_CHROME_HOME"]
        first = chrome.json("--session", "lost", "browser", "start")
        profile = first["user_data_dir"]
        try:
            chrome.run("--session", "lost", "page", "open", site + "/form")
            os.remove(os.path.join(home, "sessions", "lost.json"))
            assert chrome.json("--session", "lost", "browser", "status")["running"] is False

            again = chrome.json("--session", "lost", "browser", "start")
            assert again["adopted"] is True and again["already_running"] is True
            assert again["port"] == first["port"] and again["owned"] is True
            assert len(backend.profile_processes(profile)) == 1, "no second browser on the profile"
            # same browser, same page
            assert chrome.json("--session", "lost", "page", "info")["title"] == "Form Page"
        finally:
            stopped = chrome.json("--session", "lost", "browser", "stop")
        assert stopped["stopped"] is True
        assert wait_until(lambda: backend.profile_processes(profile) == []), "browser left behind"
        print(f"\n  re-attached on port {again['port']}; nothing left after stop")

    def test_start_replaces_a_leftover_browser_it_cannot_reach(self, chrome):
        """A browser holds the profile but its debugging port is unknown."""
        from cli_anything.chrome.utils import chrome_backend as backend
        home = chrome.environ["CLI_ANYTHING_CHROME_HOME"]
        first = chrome.json("--session", "stale", "browser", "start")
        profile = first["user_data_dir"]
        try:
            os.remove(os.path.join(home, "sessions", "stale.json"))
            os.remove(os.path.join(profile, "DevToolsActivePort"))

            again = chrome.json("--session", "stale", "browser", "start")
            assert again["already_running"] is False and "adopted" not in again
            assert again["pid"] != first["pid"]
            assert backend.pid_alive(first["pid"]) is False, "the unreachable leftover must be gone"
            assert backend.profile_processes(profile) == [again["pid"]]
            assert chrome.json("--session", "stale", "js", "eval", "1 + 1")["value"] == 2
        finally:
            chrome.json("--session", "stale", "browser", "stop")
        assert wait_until(lambda: backend.profile_processes(profile) == [])


# ── navigation and reading ───────────────────────────────────────

class TestNavigation:
    def test_open_reports_status_and_title(self, chrome, site):
        result = chrome.json("page", "open", site + "/")
        assert result["status"] == 200 and result["title"] == "Home Page"
        assert result["url"] == site + "/" and result["ready_state"] == "complete"

    def test_http_error_status_is_reported(self, chrome, site):
        result = chrome.json("page", "open", site + "/does-not-exist")
        assert result["status"] == 404 and result["title"] == "Not Found"

    def test_redirect_is_followed(self, chrome, site):
        result = chrome.json("page", "open", site + "/redirect")
        assert result["url"] == site + "/form" and result["title"] == "Form Page"

    def test_history_and_reload(self, home, site):
        home.run("page", "open", site + "/form")
        assert home.json("page", "back")["title"] == "Home Page"
        assert home.json("page", "forward")["title"] == "Form Page"
        home.run("js", "eval", "window.marker = 1")
        home.run("page", "reload")
        assert home.json("js", "eval", "typeof window.marker")["value"] == "undefined"

    def test_wait_until_modes_and_timeout(self, chrome, site):
        result = chrome.json("page", "open", site + "/slow", "--wait-until", "none")
        assert result.get("status") is None or result["ready_state"] in ("loading", "complete")
        waited = chrome.json("page", "wait", "--load-state", "load", "--timeout", "10")
        assert waited["ready_state"] == "complete"
        error = chrome.fail("page", "open", site + "/slow", "--timeout", "0.3")
        assert error["type"] == "timeout"
        chrome.run("page", "open", site + "/")         # leave a settled page behind

    def test_unreachable_host_is_a_clean_error(self, chrome, site):
        error = chrome.fail("page", "open", f"http://127.0.0.1:{_free_port()}/")
        assert error["type"] == "navigation_error" and "ERR_CONNECTION_REFUSED" in error["error"]
        chrome.run("page", "open", site + "/")

    def test_blocked_schemes(self, home):
        for url in ("file:///etc/passwd", "javascript:alert(1)", "chrome://version"):
            error = home.fail("page", "open", url)
            assert error["type"] == "invalid_request", url
        assert home.json("page", "info")["title"] == "Home Page"

    def test_page_text_html_and_output_file(self, home, tmp_path):
        text = home.json("page", "text")
        assert "Hello Chrome" in text["text"] and "secret" not in text["text"]
        html = home.json("page", "html", "--max-chars", "50")
        assert html["truncated"] is True and len(html["html"]) == 50 and html["length"] > 50
        out = tmp_path / "page.html"
        saved = home.json("page", "html", "--output", out)
        assert saved["output"] == str(out) and "html" not in saved
        assert "<h1>Hello Chrome</h1>" in out.read_text()
        assert home.run("page", "text").stdout.startswith("Hello Chrome")

    def test_wait_for_expression_and_url(self, home, site):
        home.run("js", "eval", "setTimeout(() => { window.ready = 'yes' }, 300)")
        assert home.json("page", "wait", "--expression", "window.ready")["value"] == "yes"
        home.run("js", "eval", f"setTimeout(() => {{ location.href = '{site}/form' }}, 200)")
        assert home.json("page", "wait", "--url", "*/form")["url"].endswith("/form")
        error = home.fail("page", "wait", "--expression", "window.never", "--timeout", "0.3")
        assert error["type"] == "timeout"


# ── DOM ──────────────────────────────────────────────────────────

class TestDom:
    def test_query(self, home):
        result = home.json("dom", "query", ".item")
        assert result["count"] == 3
        assert [e["text"] for e in result["elements"]] == ["first", "second", "third"]
        assert result["elements"][0]["tag"] == "p" and result["elements"][0]["visible"] is True
        assert home.json("dom", "query", ".item", "--limit", "1")["elements"].__len__() == 1
        assert home.json("dom", "query", "#nope")["count"] == 0
        hidden = home.json("dom", "query", "#hidden")["elements"][0]
        assert hidden["visible"] is False

    def test_selector_dialects(self, home):
        assert home.json("dom", "text", "xpath=//p[2]")["text"] == "second"
        assert home.json("dom", "text", "text=Go to form")["text"] == "Go to form"
        assert home.json("dom", "attr", "#next", "href")["value"] == "/form"
        assert home.json("dom", "attr", "#next", "data-missing")["value"] is None
        assert home.json("dom", "html", "#next")["html"] == '<a id="next" href="/form">Go to form</a>'
        assert home.json("dom", "html", "#next", "--inner")["html"] == "Go to form"

    def test_invalid_selector_is_reported(self, home):
        error = home.fail("dom", "query", "p[[")
        assert "selector" in error["error"].lower()

    def test_click_updates_page(self, home):
        home.run("dom", "click", "#btn")
        home.run("dom", "click", "#btn", "--count", "2")
        assert home.json("dom", "text", "#out")["text"] == "clicked 3"

    def test_click_navigates(self, home, site):
        result = home.json("dom", "click", "#next", "--wait-nav")
        assert result["url"] == site + "/form"
        assert home.json("page", "info")["title"] == "Form Page"

    def test_click_scrolls_offscreen_elements_into_view(self, home):
        home.run("js", "eval", "document.getElementById('bottom').onclick = () => { document.title = 'bottom hit' }")
        home.run("dom", "click", "#bottom")
        assert home.json("page", "info")["title"] == "bottom hit"
        assert home.json("js", "eval", "window.scrollY > 1000")["value"] is True

    def test_missing_and_hidden_elements_time_out(self, home):
        assert home.fail("dom", "click", "#nope", "--timeout", "0.3")["type"] == "timeout"
        assert home.fail("dom", "click", "#hidden", "--timeout", "0.3")["type"] == "timeout"
        home.run("js", "eval", "document.getElementById('hidden').onclick = () => { document.title = 'forced' }")
        home.run("dom", "click", "#hidden", "--force")
        assert home.json("page", "info")["title"] == "forced"

    def test_wait_for_late_element(self, chrome, site):
        chrome.run("page", "open", site + "/", "--wait-until", "domcontentloaded")
        assert chrome.json("dom", "wait", "#arrived")["visible"] == 1
        assert chrome.json("dom", "text", "#arrived")["text"] == "here"
        chrome.run("js", "eval", "setTimeout(() => document.getElementById('arrived').remove(), 200)")
        assert chrome.json("dom", "wait", "#arrived", "--state", "detached")["count"] == 0
        assert chrome.json("dom", "wait", "#hidden", "--state", "attached")["count"] == 1
        assert chrome.fail("dom", "wait", "#hidden", "--state", "visible", "--timeout", "0.3")["type"] == "timeout"

    def test_hover(self, home):
        home.run("dom", "hover", "#hover")
        assert home.json("dom", "text", "#hover")["text"] == "hovered"

    def test_type_select_submit(self, chrome, site):
        chrome.run("page", "open", site + "/form")
        chrome.run("dom", "type", "#q", "hello world")
        assert chrome.json("js", "eval", "document.getElementById('q').value")["value"] == "hello world"
        chrome.run("dom", "type", "#q", " again", "--no-clear")
        assert chrome.json("js", "eval", "document.getElementById('q').value")["value"] == "hello world again"
        assert chrome.json("dom", "select", "#color", "--label", "Blue")["value"] == "b"
        chrome.run("dom", "click", "text=Submit")
        assert chrome.json("dom", "text", "#result")["text"] == "hello world again|b"
        assert chrome.json("dom", "select", "#color", "--value", "g")["value"] == "g"
        assert chrome.json("dom", "select", "#color", "--index", "0")["value"] == "r"
        assert "No matching <option>" in chrome.fail("dom", "select", "#color", "--label", "Purple")["error"]

    def test_type_enter_submits_and_unicode_survives(self, chrome, site):
        chrome.run("page", "open", site + "/form")
        chrome.run("dom", "type", "#q", "你好 Chrome ✓", "--enter")
        assert chrome.json("dom", "text", "#result")["text"] == "你好 Chrome ✓|r"
        chrome.run("page", "open", site + "/unicode")
        assert chrome.json("page", "info")["title"] == "你好"
        assert chrome.json("dom", "text", "h1")["text"] == "浏览器自动化"

    def test_press_keys_and_shortcuts(self, chrome, site):
        chrome.run("page", "open", site + "/form")
        chrome.run("dom", "press", "a", "--selector", "#area")
        chrome.run("dom", "press", "Enter")
        chrome.run("dom", "press", "Control+A")
        chrome.run("dom", "press", "ArrowLeft")
        keys = chrome.json("dom", "text", "#keys")["text"]
        assert keys.split() == ["a", "Enter", "C-a", "ArrowLeft"]
        assert chrome.json("js", "eval", "document.getElementById('area').value")["value"] == "a\n"

    def test_scroll(self, home):
        assert home.json("dom", "scroll", "--to", "bottom")["scroll_y"] > 2000
        assert home.json("dom", "scroll", "--to", "top")["scroll_y"] == 0
        assert home.json("dom", "scroll", "--y", "250")["scroll_y"] == 250
        home.run("dom", "scroll", "--selector", "#bottom")
        assert home.json("js", "eval", "window.scrollY > 2000")["value"] is True

    def test_upload(self, chrome, site, tmp_path):
        upload = tmp_path / "résumé.txt"
        upload.write_text("twelve bytes")
        chrome.run("page", "open", site + "/form")
        chrome.run("dom", "upload", "#file", upload)
        assert chrome.json("dom", "text", "#picked")["text"] == "résumé.txt:12"
        error = chrome.fail("dom", "upload", "#file", tmp_path / "missing.txt")
        assert "not found" in error["error"].lower()


# ── JavaScript ───────────────────────────────────────────────────

class TestJavaScript:
    def test_eval_value_types(self, home):
        assert home.json("js", "eval", "1 + 1")["value"] == 2
        assert home.json("js", "eval", "({a: [1, 'x', null], b: true})")["value"] == {"a": [1, "x", None], "b": True}
        assert home.json("js", "eval", "undefined")["value"] is None
        assert home.json("js", "eval", "document.querySelectorAll('.item').length")["value"] == 3
        assert home.run("js", "eval", "document.title").stdout.strip() == "Home Page"

    def test_eval_awaits_promises(self, home):
        value = home.json("js", "eval", "new Promise(r => setTimeout(() => r('done'), 200))")["value"]
        assert value == "done"
        fetched = home.json("js", "eval", "fetch('/whoami').then(r => r.json()).then(j => typeof j.user_agent)")
        assert fetched["value"] == "string"

    def test_errors_carry_the_js_message(self, home):
        error = home.fail("js", "eval", "nope.nope")
        assert error["type"] == "javascript_error"
        assert "ReferenceError" in error["error"] and "nope is not defined" in error["error"]
        error = home.fail("js", "eval", "throw new Error('custom failure')")
        assert "custom failure" in error["error"]
        error = home.fail("js", "eval", "Promise.reject(new TypeError('async failure'))")
        assert "async failure" in error["error"]
        assert home.fail("js", "eval", "let x = ;")["error"].count("SyntaxError") == 1

    def test_eval_timeout_does_not_wedge_the_tab(self, home):
        error = home.fail("js", "eval", "new Promise(() => {})", "--timeout", "0.5")
        assert error["type"] == "timeout"
        assert home.json("js", "eval", "40 + 2")["value"] == 42

    def test_run_file_with_args(self, home, tmp_path):
        script = tmp_path / "collect.js"
        script.write_text("""
            // A script file is a function body: `args` in, `return` out, await allowed.
            const items = [...document.querySelectorAll(args.selector)].map(e => e.textContent);
            await new Promise(r => setTimeout(r, 50));
            return {count: items.length, items, greeting: `hi ${args.who}`};
        """)
        result = home.json("js", "run", script, "--args", json.dumps({"selector": ".item", "who": "测试"}))
        assert result["value"] == {"count": 3, "items": ["first", "second", "third"], "greeting": "hi 测试"}

    def test_run_inline_code_and_validation(self, home, tmp_path):
        assert home.json("js", "run", "--code", "return args.a * 2", "--args", '{"a": 21}')["value"] == 42
        assert "exactly one" in home.fail("js", "run")["error"]
        assert "not found" in home.fail("js", "run", tmp_path / "missing.js")["error"].lower()

    def test_dialogs_are_handled_automatically(self, chrome, site):
        chrome.run("page", "open", site + "/dialogs")
        clicked = chrome.json("dom", "click", "#alert")
        assert chrome.json("page", "info")["title"] == "after alert"
        assert clicked["dialogs"][0]["message"] == "heads up" and clicked["dialogs"][0]["type"] == "alert"
        chrome.run("dom", "click", "#confirm")
        assert chrome.json("page", "info")["title"] == "confirm:true"

    def test_dialog_policy_dismiss(self, chrome, site, env):
        cli = Cli(dict(env, CLI_ANYTHING_CHROME_DIALOG="dismiss"))
        cli.run("page", "open", site + "/dialogs")
        cli.run("dom", "click", "#confirm")
        assert cli.json("page", "info")["title"] == "confirm:false"


# ── tabs ─────────────────────────────────────────────────────────

class TestTabs:
    def test_new_select_close(self, home, site):
        first = home.json("page", "info")["tab"]
        created = home.json("tab", "new", site + "/form")
        assert created["title"] == "Form Page" and created["id"] != first
        tabs = home.json("tab", "list")["tabs"]
        assert len(tabs) == 2
        assert [t["active"] for t in tabs if t["id"] == created["id"]] == [True]
        assert home.json("page", "info")["title"] == "Form Page"         # new tab is active

        # address another tab without switching: by id, prefix and index
        assert home.json("page", "info", "--tab", first)["title"] == "Home Page"
        assert home.json("page", "info", "--tab", first[:8])["title"] == "Home Page"
        index = next(i for i, t in enumerate(tabs) if t["id"] == first)
        assert home.json("dom", "text", "h1", "--tab", index)["text"] == "Hello Chrome"
        assert home.json("page", "info")["title"] == "Form Page"         # still active

        home.run("tab", "select", first)
        assert home.json("page", "info")["title"] == "Home Page"
        closed = home.json("tab", "close", created["id"])
        assert closed["closed"] == created["id"]
        assert len(home.json("tab", "list")["tabs"]) == 1
        assert "No tab matches" in home.fail("page", "info", "--tab", "ZZZZ")["error"]

    def test_closing_the_active_tab_falls_back(self, home, site):
        first = home.json("page", "info")["tab"]
        created = home.json("tab", "new", site + "/form")
        home.run("tab", "close")                                     # closes the active (new) tab
        assert home.json("page", "info")["tab"] == first
        assert created["id"] not in [t["id"] for t in home.json("tab", "list")["tabs"]]

    def test_popup_opened_by_the_page_is_reachable(self, home, site):
        home.run("dom", "click", "#popup")
        tabs = wait_until(lambda: [t for t in home.json("tab", "list")["tabs"]
                                   if t["url"].endswith("/popup-target")])
        assert tabs, "popup tab did not appear"
        assert home.json("dom", "text", "h1", "--tab", tabs[0]["id"])["text"] == "Popup page"
        assert home.json("page", "info")["title"] == "Home Page"         # focus did not move


# ── captures ─────────────────────────────────────────────────────

def png_size(data: bytes):
    assert data[:8] == PNG_MAGIC, "not a PNG"
    return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")


class TestCapture:
    def test_screenshot_viewport(self, home, tmp_path):
        out = tmp_path / "shots" / "view.png"
        result = home.json("capture", "screenshot", out)
        data = out.read_bytes()
        assert result["bytes"] == len(data) > 1000 and result["output"] == str(out)
        assert png_size(data) == (1024, 768)
        print(f"\n  PNG: {out} ({len(data):,} bytes, {png_size(data)})")

    def test_screenshot_full_page_is_taller(self, home, tmp_path):
        out = tmp_path / "full.png"
        home.run("capture", "screenshot", out, "--full-page")
        width, height = png_size(out.read_bytes())
        assert 1000 <= width <= 1024 and height > 3000      # content width (minus scrollbar)
        # the viewport must be back to normal afterwards
        assert home.json("js", "eval", "window.innerHeight")["value"] == 768

    def test_screenshot_element_and_jpeg(self, home, tmp_path):
        out = tmp_path / "h1.png"
        home.run("capture", "screenshot", out, "--selector", "h1")
        width, height = png_size(out.read_bytes())
        assert height < 100 and width <= 1024
        jpeg = tmp_path / "view.jpg"
        result = home.json("capture", "screenshot", jpeg, "--format", "jpeg", "--quality", "50")
        assert jpeg.read_bytes()[:3] == b"\xff\xd8\xff" and result["mime_type"] == "image/jpeg"

    def test_screenshot_base64_when_no_output(self, home):
        result = home.json("capture", "screenshot")
        assert base64.b64decode(result["data_base64"])[:8] == PNG_MAGIC

    def test_screenshot_content_is_real(self, home, tmp_path):
        """A red page must produce red pixels, not a blank frame."""
        import struct
        import zlib
        home.run("js", "eval", "document.body.innerHTML = ''; document.documentElement.style.background = 'rgb(255,0,0)'")
        out = tmp_path / "red.png"
        home.run("capture", "screenshot", out)
        data = out.read_bytes()
        position, chunks, color_type = 8, b"", None
        while position < len(data):
            length, kind = struct.unpack(">I4s", data[position:position + 8])
            body = data[position + 8:position + 8 + length]
            if kind == b"IHDR":
                color_type = body[9]
            elif kind == b"IDAT":
                chunks += body
            position += 12 + length
        raw = zlib.decompress(chunks)
        channels = {2: 3, 6: 4}[color_type]
        # On the first scanline every PNG filter leaves the first pixel literal.
        assert raw[0] in (0, 1, 2, 3, 4) and channels in (3, 4)
        assert tuple(raw[1:4]) == (255, 0, 0)

    def test_pdf(self, home, tmp_path):
        out = tmp_path / "page.pdf"
        result = home.json("capture", "pdf", out, "--paper", "a4", "--landscape")
        data = out.read_bytes()
        assert data[:5] == b"%PDF-" and b"%%EOF" in data[-1024:]
        assert result["bytes"] == len(data) > 1000
        print(f"\n  PDF: {out} ({len(data):,} bytes)")
        assert home.run("capture", "pdf", out, "--paper", "napkin", check=False).returncode == 2


# ── cookies ──────────────────────────────────────────────────────

class TestCookies:
    def test_set_is_sent_to_the_server(self, home, site):
        home.run("cookie", "clear")
        home.run("cookie", "set", "session_id", "abc123")
        home.run("cookie", "set", "flag", "on", "--http-only")
        names = {c["name"]: c for c in home.json("cookie", "list")["cookies"]}
        assert names["session_id"]["value"] == "abc123" and names["flag"]["httpOnly"] is True
        seen = home.json("js", "eval", "fetch('/whoami').then(r => r.json())")["value"]["cookie"]
        assert "session_id=abc123" in seen and "flag=on" in seen
        # httpOnly cookies are invisible to page JavaScript but not to the API
        assert home.json("js", "eval", "document.cookie")["value"] == "session_id=abc123"
        assert home.json("cookie", "list", "--name", "flag")["count"] == 1

    def test_delete_export_clear_import(self, home, tmp_path):
        home.run("cookie", "clear")
        home.run("cookie", "set", "a", "1")
        home.run("cookie", "set", "b", "2")
        home.run("cookie", "delete", "a")
        assert [c["name"] for c in home.json("cookie", "list")["cookies"]] == ["b"]

        jar = tmp_path / "cookies.json"
        assert home.json("cookie", "export", jar)["count"] == 1
        if os.name != "nt":
            assert oct(jar.stat().st_mode & 0o777) == "0o600"
        assert home.json("cookie", "clear")["cleared"] is True
        assert home.json("cookie", "list")["count"] == 0
        assert home.json("cookie", "import", jar)["imported"] == 1
        assert home.json("js", "eval", "document.cookie")["value"] == "b=2"

    def test_cookies_persist_across_restart(self, chrome, site):
        chrome.run("page", "open", site + "/")
        expires = int(time.time()) + 3600
        chrome.run("cookie", "set", "keep", "me", "--expires", expires)
        chrome.run("browser", "stop")
        assert chrome.json("browser", "status")["running"] is False
        chrome.run("browser", "start", "--window-size", "1024x768")
        chrome.run("page", "open", site + "/")
        assert chrome.json("js", "eval", "document.cookie")["value"].count("keep=me") == 1


# ── auto-run user scripts ────────────────────────────────────────

BANNER_JS = """
const banner = document.createElement('div');
banner.id = 'autorun-banner';
banner.textContent = 'injected on ' + location.pathname;
document.body.appendChild(banner);
window.__autorunCount = (window.__autorunCount || 0) + 1;
"""


class TestAutorun:
    def banner(self, cli, tab=None):
        args = ["js", "eval", "(document.getElementById('autorun-banner') || {}).textContent || null"]
        if tab:
            args += ["--tab", tab]
        return cli.json(*args)["value"]

    def add_banner(self, cli, tmp_path, *extra):
        script = tmp_path / "banner.js"
        script.write_text(BANNER_JS)
        return cli.json("autorun", "add", script, *extra)

    def test_runs_on_every_matching_navigation(self, home, site, tmp_path):
        added = self.add_banner(home, tmp_path, "--match", site + "/*")
        assert added["enabled"] is True and added["syntax_checked"] is True and added["name"] == "banner"
        assert self.banner(home) is None                    # not applied to the already loaded page
        home.run("page", "open", site + "/form")
        assert self.banner(home) == "injected on /form"
        home.run("page", "reload")
        assert self.banner(home) == "injected on /form"
        assert home.json("js", "eval", "window.__autorunCount")["value"] == 1     # once per document

    def test_runs_without_any_cli_involvement(self, home, site, tmp_path):
        """Navigation started by the page itself is covered by the background injector."""
        added = self.add_banner(home, tmp_path)
        assert added["injector_running"] is True
        home.run("page", "open", site + "/")
        home.run("dom", "click", "#next")                    # plain click, no waiting
        assert wait_until(lambda: self.banner(home) == "injected on /form")
        home.run("js", "eval", "history.back()")
        assert wait_until(lambda: self.banner(home) == "injected on /")

    def test_runs_in_tabs_the_page_opens(self, home, site, tmp_path):
        self.add_banner(home, tmp_path)
        home.run("page", "open", site + "/")
        home.run("dom", "click", "#popup")
        popup = wait_until(lambda: [t for t in home.json("tab", "list")["tabs"]
                                    if t["url"].endswith("/popup-target")])
        assert popup, "popup tab did not appear"
        assert wait_until(lambda: self.banner(home, popup[0]["id"]) == "injected on /popup-target")
        assert home.json("js", "eval", "window.__autorunCount", "--tab", popup[0]["id"])["value"] == 1

    def test_runs_in_tabs_created_by_the_cli(self, home, site, tmp_path):
        self.add_banner(home, tmp_path)
        created = home.json("tab", "new", site + "/form")
        assert self.banner(home, created["id"]) == "injected on /form"

    def test_match_and_exclude(self, home, site, tmp_path):
        self.add_banner(home, tmp_path, "--match", site + "/*", "--exclude", "*/admin/*")
        home.run("page", "open", site + "/admin/panel")
        assert self.banner(home) is None
        home.run("page", "open", site + "/form")
        assert self.banner(home) == "injected on /form"

        home.run("autorun", "clear")
        self.add_banner(home, tmp_path, "--match", "https://elsewhere.example/*")
        home.run("page", "open", site + "/")
        assert self.banner(home) is None

    def test_run_at_start_precedes_page_scripts(self, home, site):
        home.run("autorun", "add", "--name", "early", "--run-at", "start", "--code",
                 "window.__seenBody = !!document.body; "
                 "const log = console.log; window.__logs = []; "
                 "console.log = (...a) => { window.__logs.push(a.join(' ')); log(...a); };")
        home.run("page", "open", site + "/")
        assert home.json("js", "eval", "window.__seenBody")["value"] is False
        # the page's own inline script ran after ours, through our patched console.log
        assert home.json("js", "eval", "window.__logs")["value"] == ["home loaded"]

    def test_run_at_idle_and_several_scripts_in_order(self, home, site):
        home.run("autorun", "add", "--name", "one", "--code", "window.__order = ['one:' + document.readyState]")
        home.run("autorun", "add", "--name", "two", "--run-at", "idle",
                 "--code", "(window.__order = window.__order || []).push('two:' + document.readyState)")
        home.run("page", "open", site + "/")
        order = wait_until(lambda: (lambda v: v if v and len(v) == 2 else None)(
            home.json("js", "eval", "window.__order")["value"]))
        assert order[0].startswith("one:") and order[1] == "two:complete"

    def test_frames(self, home, site):
        home.run("autorun", "add", "--name", "top-only", "--code", "window.__top = 1")
        home.run("autorun", "add", "--name", "everywhere", "--all-frames", "--code", "window.__all = 1")
        home.run("page", "open", site + "/frames")
        inner = "document.getElementById('inner').contentWindow"
        assert home.json("js", "eval", "[window.__top, window.__all]")["value"] == [1, 1]
        assert home.json("js", "eval", f"[{inner}.__top || null, {inner}.__all]")["value"] == [None, 1]

    def test_works_on_strict_csp_pages(self, home, site):
        home.run("autorun", "add", "--name", "csp", "--code", "document.title = 'modified despite CSP'")
        home.run("page", "open", site + "/csp")
        assert home.json("page", "info")["title"] == "modified despite CSP"

    def test_a_throwing_script_does_not_break_the_page_or_other_scripts(self, home, site):
        home.run("autorun", "add", "--name", "bad", "--code", "throw new Error('userscript exploded')")
        home.run("autorun", "add", "--name", "good", "--code", "window.__good = true")
        result = home.json("page", "open", site + "/")
        assert result["title"] == "Home Page"
        assert home.json("js", "eval", "window.__good")["value"] is True
        assert home.json("dom", "text", "h1")["text"] == "Hello Chrome"

    def test_syntax_errors_are_rejected_on_add(self, home, tmp_path):
        broken = tmp_path / "broken.js"
        broken.write_text("let x = ;\n")
        error = home.fail("autorun", "add", broken)
        assert "syntax error" in error["error"] and "SyntaxError" in error["error"]
        assert home.json("autorun", "list")["count"] == 0

    def test_disable_enable_remove_take_effect(self, home, site, tmp_path):
        self.add_banner(home, tmp_path)
        home.run("page", "open", site + "/")
        assert self.banner(home) == "injected on /"

        assert home.json("autorun", "disable", "banner")["enabled"] is False
        home.run("page", "reload")
        assert self.banner(home) is None

        home.run("autorun", "enable", "banner")
        home.run("page", "reload")
        assert self.banner(home) == "injected on /"

        home.run("autorun", "remove", "banner")
        home.run("page", "reload")
        assert self.banner(home) is None
        home.run("dom", "click", "#next")                    # and the injector forgot it too
        wait_until(lambda: home.json("page", "info")["title"] == "Form Page")
        time.sleep(0.4)
        assert self.banner(home) is None

    def test_replace_updates_the_running_injector(self, home, site):
        home.run("autorun", "add", "--name", "v", "--code", "window.__v = 1")
        home.run("page", "open", site + "/")
        assert home.json("js", "eval", "window.__v")["value"] == 1
        home.run("autorun", "add", "--name", "v", "--code", "window.__v = 2", "--replace")
        home.run("dom", "click", "#next")
        assert wait_until(lambda: home.json("js", "eval", "window.__v")["value"] == 2)

    def test_injector_lifecycle(self, home, site, tmp_path, env):
        assert wait_until(lambda: home.json("autorun", "list")["injector_running"] is False)
        self.add_banner(home, tmp_path)
        assert home.json("autorun", "list")["injector_running"] is True
        assert home.json("browser", "status")["autorun"] == {"scripts": 1, "enabled": 1, "injector_running": True}
        home.run("autorun", "clear")
        assert wait_until(lambda: home.json("autorun", "list")["injector_running"] is False)
        log = os.path.join(env["CLI_ANYTHING_CHROME_HOME"], "logs", "default.autorun.log")
        assert "attached to browser" in open(log).read()

    def test_scripts_survive_a_browser_restart(self, chrome, site, tmp_path):
        chrome.run("autorun", "clear")
        self.add_banner(chrome, tmp_path)
        chrome.run("browser", "stop")
        started = chrome.json("browser", "start", "--window-size", "1024x768")
        try:
            assert started["autorun"]["injector_running"] is True
            chrome.run("page", "open", site + "/")
            chrome.run("dom", "click", "#next")
            assert wait_until(lambda: self.banner(chrome) == "injected on /form")
        finally:
            chrome.run("autorun", "clear")


# ── script runner ────────────────────────────────────────────────

class TestScripts:
    def flow(self, site, tmp_path):
        return {
            "name": "search-flow",
            "vars": {"base": site, "word": "default", "out": str(tmp_path)},
            "defaults": {"timeout": 10},
            "steps": [
                {"action": "page.open", "url": "${base}/", "save_as": "home"},
                {"action": "assert", "value": "${home.title}", "equals": "Home Page"},
                {"action": "dom.click", "selector": "#next", "wait_nav": True},
                {"action": "dom.type", "selector": "#q", "text": "${word}"},
                {"action": "dom.select", "selector": "#color", "label": "Green"},
                {"action": "dom.click", "selector": "text=Submit"},
                {"action": "dom.text", "selector": "#result", "save_as": "result"},
                {"action": "assert", "value": "${result}", "equals": "${word}|g"},
                {"action": "js.eval", "expression": "({len: document.getElementById('q').value.length})",
                 "save_as": "stats"},
                {"action": "capture.screenshot", "output": "${out}/${word}-${stats.len}.png", "id": "shot"},
                {"action": "dom.click", "selector": "#does-not-exist", "timeout": 0.3, "on_error": "ignore"},
                {"action": "log", "message": "finished with ${result}", "if": "${result}"},
            ],
        }

    def test_full_flow_json(self, home, site, tmp_path):
        path = tmp_path / "flow.json"
        path.write_text(json.dumps(self.flow(site, tmp_path)))
        report = home.json("script", "run", path, "-v", "word=hello")
        assert report["ok"] is True
        assert (report["steps_ok"], report["steps_ignored"], report["steps_failed"]) == (11, 1, 0)
        assert report["vars"]["result"] == "hello|g" and report["vars"]["stats"] == {"len": 5}
        shot = tmp_path / "hello-5.png"
        assert shot.read_bytes()[:8] == PNG_MAGIC
        assert report["steps"][9]["id"] == "shot" and report["steps"][9]["result"]["output"] == str(shot)
        assert report["steps"][10]["ignored"] is True and report["steps"][10]["error_type"] == "timeout"
        assert report["steps"][11]["result"]["message"] == "finished with hello|g"
        print(f"\n  Script report: {report['steps_ok']}/{report['steps_total']} ok in {report['duration_ms']} ms")

    def test_yaml_flow(self, home, site, tmp_path):
        path = tmp_path / "flow.yaml"
        path.write_text(f"""
name: yaml-flow
vars:
  base: {site}
steps:
  - action: page.open
    url: ${{base}}/form
  - action: dom.type
    selector: "#q"
    text: from yaml
    enter: true
  - action: dom.text
    selector: "#result"
    save_as: result
  - action: assert
    value: ${{result}}
    contains: from yaml
""")
        report = home.json("script", "run", path)
        assert report["ok"] is True and report["vars"]["result"] == "from yaml|r"

    def test_failure_stops_the_run_with_exit_code_1(self, home, site, tmp_path):
        path = tmp_path / "failing.json"
        path.write_text(json.dumps({"steps": [
            {"action": "page.open", "url": site + "/"},
            {"action": "assert", "expression": "document.title", "equals": "Wrong Title", "id": "check"},
            {"action": "dom.click", "selector": "#btn"},
        ]}))
        result = home.run("--json", "script", "run", path, check=False)
        report = json.loads(result.stdout)
        assert result.returncode == 1 and report["ok"] is False
        assert [s["status"] for s in report["steps"]] == ["ok", "failed", "skipped"]
        assert "Wrong Title" in report["error"] and report["steps"][1]["id"] == "check"
        assert home.json("dom", "text", "#out")["text"] == ""           # step 3 really did not run

        result = home.run("--json", "script", "run", path, "--continue-on-error", check=False)
        assert result.returncode == 1
        assert home.json("dom", "text", "#out")["text"] == "clicked 1"

    def test_retry_waits_for_slow_content(self, home, site, tmp_path):
        path = tmp_path / "retry.json"
        path.write_text(json.dumps({"steps": [
            {"action": "page.open", "url": site + "/", "wait_until": "domcontentloaded"},
            {"action": "js.eval", "expression": "window.tries = (window.tries || 0) + 1; "
                                                "if (window.tries < 3) throw new Error('not yet'); window.tries",
             "retry": 5, "retry_delay": 0.05, "save_as": "tries"},
        ]}))
        report = home.json("script", "run", path)
        assert report["vars"]["tries"] == 3 and report["steps"][1]["attempts"] == 3

    def test_console_and_dialogs_are_captured(self, home, site, tmp_path):
        path = tmp_path / "console.json"
        path.write_text(json.dumps({"steps": [
            {"action": "page.open", "url": site + "/"},
            {"action": "js.eval", "expression": "console.warn('careful', 42); alert('from script'); 1"},
        ]}))
        report = home.json("script", "run", path)
        texts = [(entry["level"], entry["text"]) for entry in report["console"]]
        assert ("log", "home loaded") in texts and ("warning", "careful 42") in texts
        assert report["dialogs"][0]["message"] == "from script"

    def test_js_file_relative_to_script_dir_and_tab_steps(self, home, site, tmp_path):
        (tmp_path / "count.js").write_text("return document.querySelectorAll(args.sel).length;")
        path = tmp_path / "tabs.json"
        path.write_text(json.dumps({"steps": [
            {"action": "page.open", "url": site + "/"},
            {"action": "js.run", "file": "${script_dir}/count.js", "args": {"sel": ".item"}, "save_as": "items"},
            {"action": "tab.new", "url": site + "/form", "save_as": "second"},
            {"action": "page.info", "save_as": "active"},
            {"action": "dom.text", "selector": "h1", "tab": "0", "save_as": "other_h1", "on_error": "ignore"},
            {"action": "tab.close", "target": "${second.id}"},
            {"action": "page.info", "save_as": "after"},
        ]}))
        report = home.json("script", "run", path)
        assert report["ok"] is True
        assert report["vars"]["items"] == 3
        assert report["vars"]["active"]["title"] == "Form Page"
        assert report["vars"]["after"]["title"] == "Home Page"

    def test_autorun_registered_from_a_script(self, home, site, tmp_path):
        path = tmp_path / "with-autorun.json"
        path.write_text(json.dumps({"steps": [
            {"action": "autorun.add", "name": "tagger", "code": "document.documentElement.dataset.tagged = 'yes'",
             "replace": True},
            {"action": "page.open", "url": site + "/form"},
            {"action": "dom.attr", "selector": "html", "name": "data-tagged", "save_as": "tag"},
            {"action": "assert", "value": "${tag}", "equals": "yes"},
            {"action": "autorun.remove", "script": "tagger"},
        ]}))
        assert home.json("script", "run", path)["ok"] is True
        assert home.json("autorun", "list")["count"] == 0

    def test_unattended_run_starts_and_stops_its_own_browser(self, chrome, site, tmp_path):
        path = tmp_path / "job.json"
        report_path = tmp_path / "job-report.json"
        path.write_text(json.dumps({"steps": [
            {"action": "page.open", "url": site + "/"},
            {"action": "dom.text", "selector": "h1", "save_as": "h1"},
        ]}))
        assert chrome.json("--session", "job", "browser", "status")["running"] is False
        result = chrome.run("--session", "job", "script", "run", path,
                            "--auto-start", "--stop-after", "--report", report_path)
        assert "OK: 2/2 steps ok" in result.stdout
        assert json.loads(report_path.read_text())["vars"]["h1"] == "Hello Chrome"
        assert chrome.json("--session", "job", "browser", "status")["running"] is False
        # without --auto-start the same command explains what is missing
        report = chrome.fail("--session", "job", "script", "run", path)
        assert report["ok"] is False and report["steps"][0]["error_type"] == "browser_not_running"
        assert "browser start" in report["error"]

    def test_repeat_runs_on_a_schedule(self, home, site, tmp_path):
        path = tmp_path / "tick.json"
        path.write_text(json.dumps({"steps": [
            {"action": "page.open", "url": site + "/"},
            {"action": "js.eval", "expression": "Date.now()", "save_as": "now"},
        ]}))
        started = time.monotonic()
        result = home.run("--json", "script", "run", path, "--repeat", "3", "--every", "0.5")
        elapsed = time.monotonic() - started
        runs = [json.loads(line) for line in result.stdout.strip().splitlines()]
        assert [r["run"] for r in runs] == [1, 2, 3] and all(r["ok"] for r in runs)
        stamps = [r["vars"]["now"] for r in runs]
        assert stamps == sorted(stamps) and stamps[2] - stamps[0] >= 900
        assert elapsed >= 1.0


# ── HTTP API ─────────────────────────────────────────────────────

class ApiClient:
    def __init__(self, base, token):
        self.base, self.token = base, token
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(self, method, path, body=None, headers=None, token="default", raw=False):
        all_headers = dict(headers or {})
        token = self.token if token == "default" else token
        if token:
            all_headers["Authorization"] = f"Bearer {token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            all_headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.base + path, data=data, method=method, headers=all_headers)
        try:
            with self.opener.open(request, timeout=60) as response:
                payload = response.read()
                return response.status, (payload if raw else json.loads(payload)), dict(response.headers)
        except urllib.error.HTTPError as exc:
            payload = exc.read()
            return exc.code, (payload if raw else json.loads(payload)), dict(exc.headers)

    def get(self, path, **kwargs):
        return self.request("GET", path, **kwargs)

    def post(self, path, body=None, **kwargs):
        return self.request("POST", path, body if body is not None else {}, **kwargs)


@pytest.fixture(scope="module")
def api(chrome, site, env, tmp_path_factory):
    """`cli-anything-chrome serve` as a real subprocess on a free port."""
    scripts = tmp_path_factory.mktemp("stored-scripts")
    (scripts / "greet.json").write_text(json.dumps({
        "description": "Type a word and capture the result",
        "vars": {"base": site, "word": "stored", "out": str(scripts)},
        "steps": [
            {"action": "page.open", "url": "${base}/form"},
            {"action": "dom.type", "selector": "#q", "text": "${word}", "enter": True},
            {"action": "dom.text", "selector": "#result", "save_as": "result"},
            {"action": "capture.screenshot", "output": "${out}/${word}.png"},
        ]}))
    port = _free_port()
    token = "e2e-token-0123456789abcdef"
    process = subprocess.Popen(
        CLI_BASE + ["serve", "--port", str(port), "--scripts-dir", str(scripts)],
        env=dict(env, CLI_ANYTHING_CHROME_TOKEN=token),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    client = ApiClient(f"http://127.0.0.1:{port}", token)
    client.scripts_dir = scripts
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                if client.get("/health", token=None)[0] == 200:
                    break
            except (urllib.error.URLError, ConnectionError):
                pass
            if process.poll() is not None or time.monotonic() > deadline:
                raise AssertionError(f"API server did not start: {process.stdout.read()}")
            time.sleep(0.1)
        yield client
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()


class TestHttpApi:
    def test_auth(self, api):
        assert api.get("/health", token=None)[1]["ok"] is True
        status, payload, _ = api.get("/v1/page/info", token=None)
        assert status == 401 and payload["error"]["type"] == "unauthorized"
        assert api.get("/v1/page/info", token="wrong-token-wrong-token")[0] == 401
        assert api.get("/v1/page/info", token=None, headers={"X-API-Key": api.token})[0] == 200

    def test_browse_and_read(self, api, site):
        status, payload, _ = api.post("/v1/page/open", {"url": site + "/"})
        assert status == 200 and payload["ok"] is True
        assert payload["result"]["title"] == "Home Page" and payload["result"]["status"] == 200
        status, payload, _ = api.get("/v1/dom/text?selector=h1")
        assert payload["result"]["text"] == "Hello Chrome"
        status, payload, _ = api.get("/v1/dom/query?selector=.item&limit=2")
        assert payload["result"]["count"] == 3 and len(payload["result"]["elements"]) == 2
        status, payload, _ = api.post("/v1/js/eval", {"expression": "document.querySelectorAll('.item').length"})
        assert payload["result"]["value"] == 3

    def test_interact(self, api, site):
        api.post("/v1/page/open", {"url": site + "/form"})
        api.post("/v1/dom/type", {"selector": "#q", "text": "via api"})
        api.post("/v1/dom/select", {"selector": "#color", "value": "b"})
        api.post("/v1/dom/click", {"selector": "text=Submit"})
        assert api.get("/v1/dom/text?selector=%23result")[1]["result"]["text"] == "via api|b"
        status, payload, _ = api.post("/v1/js/run", {"code": "return args.x + location.pathname", "args": {"x": "at "}})
        assert payload["result"]["value"] == "at /form"

    def test_errors_have_types_and_statuses(self, api, site):
        api.post("/v1/page/open", {"url": site + "/"})
        status, payload, _ = api.post("/v1/dom/click", {"selector": "#nope", "timeout": 0.3})
        assert (status, payload["error"]["type"]) == (504, "timeout")
        status, payload, _ = api.post("/v1/js/eval", {"expression": "nope.nope"})
        assert (status, payload["error"]["type"]) == (422, "javascript_error")
        assert "ReferenceError" in payload["error"]["message"]
        status, payload, _ = api.get("/v1/dom/text?selector=%23nope")
        assert (status, payload["error"]["type"]) == (404, "element_not_found")
        status, payload, _ = api.post("/v1/page/open", {"url": "file:///etc/passwd"})
        assert (status, payload["error"]["type"]) == (400, "invalid_request")
        assert api.get("/v1/page/open?url=" + site)[0] == 405
        assert api.post("/v1/page/teleport")[0] == 404
        status, payload, _ = api.post("/v1/page/info", {"tab": "ZZZZ"})
        assert status == 400 and "No tab matches" in payload["error"]["message"]

    def test_host_access_is_denied(self, api, tmp_path):
        target = tmp_path / "should-not-exist.png"
        status, payload, _ = api.post("/v1/capture/screenshot", {"output": str(target)})
        assert (status, payload["error"]["type"]) == (403, "forbidden")
        assert not target.exists()
        assert api.post("/v1/js/run", {"file": "/etc/hostname"})[0] == 403
        assert api.post("/v1/dom/upload", {"selector": "#file", "file": "/etc/hostname"})[0] == 403
        assert api.post("/v1/cookie/export", {"output": str(tmp_path / "jar.json")})[0] == 403

    def test_screenshot_base64_and_raw(self, api, site):
        api.post("/v1/page/open", {"url": site + "/"})
        status, payload, _ = api.post("/v1/capture/screenshot", {"selector": "h1"})
        assert base64.b64decode(payload["result"]["data_base64"])[:8] == PNG_MAGIC
        status, data, headers = api.post("/v1/capture/screenshot", {}, headers={"Accept": "image/png"}, raw=True)
        assert status == 200 and headers["Content-Type"] == "image/png" and data[:8] == PNG_MAGIC
        assert png_size(data) == (1024, 768)
        status, data, headers = api.post("/v1/capture/pdf", {}, headers={"Accept": "application/pdf"}, raw=True)
        assert headers["Content-Type"] == "application/pdf" and data[:5] == b"%PDF-"

    def test_tabs_through_the_api(self, api, site):
        api.post("/v1/page/open", {"url": site + "/"})
        created = api.post("/v1/tab/new", {"url": site + "/form"})[1]["result"]
        try:
            tabs = api.get("/v1/tab/list")[1]["result"]["tabs"]
            assert len(tabs) >= 2
            other = next(t for t in tabs if t["id"] != created["id"] and t["url"] == site + "/")
            assert api.get(f"/v1/page/info?tab={other['id']}")[1]["result"]["title"] == "Home Page"
            assert api.get("/v1/page/info")[1]["result"]["title"] == "Form Page"
        finally:
            api.post("/v1/tab/close", {"target": created["id"]})

    def test_inline_script(self, api, site):
        status, payload, _ = api.post("/v1/script/run", {
            "name": "inline",
            "vars": {"word": "inline"},
            "steps": [
                {"action": "page.open", "url": site + "/form"},
                {"action": "dom.type", "selector": "#q", "text": "${word}", "enter": True},
                {"action": "dom.text", "selector": "#result", "save_as": "result"},
                {"action": "assert", "value": "${result}", "equals": "inline|r"},
            ]})
        assert status == 200 and payload["ok"] is True
        assert payload["result"]["vars"]["result"] == "inline|r" and payload["result"]["steps_ok"] == 4

        status, payload, _ = api.post("/v1/script/run", {"steps": [
            {"action": "page.open", "url": site + "/"},
            {"action": "assert", "expression": "document.title", "equals": "nope"}]})
        assert status == 200 and payload["ok"] is False and payload["result"]["steps_failed"] == 1

        status, payload, _ = api.post("/v1/script/run", {"steps": [
            {"action": "capture.pdf", "output": "/tmp/from-api.pdf"}]})
        assert status == 400 and payload["error"]["type"] == "invalid_script"

    def test_stored_script(self, api):
        listing = api.get("/v1/scripts")[1]["result"]["scripts"]
        assert [(s["name"], s["steps"]) for s in listing] == [("greet", 4)]
        status, payload, _ = api.post("/v1/scripts/greet/run", {"vars": {"word": "operator"}})
        assert status == 200 and payload["ok"] is True
        assert payload["result"]["vars"]["result"] == "operator|r"
        # stored scripts are trusted by the operator, so they may write files
        assert (api.scripts_dir / "operator.png").read_bytes()[:8] == PNG_MAGIC
        assert api.post("/v1/scripts/missing/run")[0] == 404

    def test_autorun_through_the_api(self, api, site):
        added = api.post("/v1/autorun/add", {
            "name": "api-script", "code": "document.documentElement.dataset.api = 'on'", "replace": True})
        assert added[0] == 200 and added[1]["result"]["syntax_checked"] is True
        try:
            api.post("/v1/page/open", {"url": site + "/"})
            value = api.post("/v1/js/eval", {"expression": "document.documentElement.dataset.api"})[1]
            assert value["result"]["value"] == "on"
            assert api.get("/v1/autorun/list")[1]["result"]["count"] == 1
            assert api.post("/v1/autorun/add", {"file": "/etc/hostname"})[0] == 403
        finally:
            api.post("/v1/autorun/clear")

    def test_concurrent_requests_are_serialized_safely(self, api, site):
        api.post("/v1/page/open", {"url": site + "/"})
        results, errors = [], []

        def worker(n):
            try:
                results.append((n, api.post("/v1/js/eval", {"expression": f"{n} * 2"})[1]["result"]["value"]))
            except Exception as exc:              # pragma: no cover - reported below
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        assert not errors and sorted(results) == [(n, n * 2) for n in range(12)]

    def test_browser_lifecycle_through_the_api(self, api, site):
        status, payload, _ = api.get("/v1/browser/status")
        assert payload["result"]["running"] is True
        assert api.post("/v1/browser/start", {"chrome_path": "/bin/sh"})[0] == 403
        assert api.post("/v1/browser/start", {"arg": ["--disable-web-security"]})[0] == 403
        assert api.post("/v1/browser/start")[1]["result"]["already_running"] is True


class TestApiWithoutBrowser:
    def test_reports_browser_not_running_then_auto_starts(self, chrome, site, env):
        port = _free_port()
        token = "e2e-token-fedcba9876543210"
        environ = dict(env, CLI_ANYTHING_CHROME_TOKEN=token)

        def serve(*extra):
            process = subprocess.Popen(
                CLI_BASE + ["--session", "apionly", "serve", "--port", str(port), "--quiet", *extra],
                env=environ, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            client = ApiClient(f"http://127.0.0.1:{port}", token)
            assert wait_until(lambda: _health(client), timeout=20), "API server did not start"
            return process, client

        def _health(client):
            try:
                return client.get("/health", token=None)[0] == 200
            except (urllib.error.URLError, ConnectionError):
                return False

        process, client = serve()
        try:
            status, payload, _ = client.get("/v1/page/info")
            assert (status, payload["error"]["type"]) == (409, "browser_not_running")
        finally:
            process.terminate()
            process.wait(timeout=10)

        process, client = serve("--auto-start")
        try:
            status, payload, _ = client.post("/v1/page/open", {"url": site + "/"})
            assert status == 200 and payload["result"]["title"] == "Home Page"
        finally:
            process.terminate()
            process.wait(timeout=10)
            chrome.run("--session", "apionly", "browser", "stop", check=False)
        assert chrome.json("--session", "apionly", "browser", "status")["running"] is False
