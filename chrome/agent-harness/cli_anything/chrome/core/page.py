"""Page-level operations over the Chrome DevTools Protocol.

:class:`PageSession` is one WebSocket attached to one tab. Everything here
drives the real browser: navigation, JavaScript evaluation, trusted input
events, screenshots, PDF printing and cookies.
"""

from __future__ import annotations

import base64
import json
import time
from typing import Any, Optional, Sequence

from cli_anything.chrome.utils.cdp import CDPClosed, CDPConnection, CDPError, CDPTimeout
from cli_anything.chrome.utils.errors import (
    ElementNotFound, JSError, NavigationError, PageTimeout,
)

WAIT_UNTIL = ("load", "domcontentloaded", "networkidle", "none")
SELECTOR_STATES = ("visible", "attached", "hidden", "detached")

_LIFECYCLE_NAMES = {
    "load": "load",
    "domcontentloaded": "DOMContentLoaded",
    "networkidle": "networkIdle",
}

PAPER_SIZES = {  # inches (width, height)
    "a3": (11.69, 16.54), "a4": (8.27, 11.69), "a5": (5.83, 8.27),
    "letter": (8.5, 11.0), "legal": (8.5, 14.0), "tabloid": (11.0, 17.0),
}

IMAGE_FORMATS = ("png", "jpeg", "webp")

# name -> (windowsVirtualKeyCode, code, key, text)
_NAMED_KEYS = {
    "enter": (13, "Enter", "Enter", "\r"),
    "tab": (9, "Tab", "Tab", ""),
    "escape": (27, "Escape", "Escape", ""),
    "esc": (27, "Escape", "Escape", ""),
    "backspace": (8, "Backspace", "Backspace", ""),
    "delete": (46, "Delete", "Delete", ""),
    "space": (32, "Space", " ", " "),
    "arrowleft": (37, "ArrowLeft", "ArrowLeft", ""),
    "arrowup": (38, "ArrowUp", "ArrowUp", ""),
    "arrowright": (39, "ArrowRight", "ArrowRight", ""),
    "arrowdown": (40, "ArrowDown", "ArrowDown", ""),
    "home": (36, "Home", "Home", ""),
    "end": (35, "End", "End", ""),
    "pageup": (33, "PageUp", "PageUp", ""),
    "pagedown": (34, "PageDown", "PageDown", ""),
    "insert": (45, "Insert", "Insert", ""),
}
_NAMED_KEYS.update({f"f{n}": (111 + n, f"F{n}", f"F{n}", "") for n in range(1, 13)})

_MODIFIERS = {
    "alt": 1, "option": 1,
    "control": 2, "ctrl": 2,
    "meta": 4, "cmd": 4, "command": 4,
    "shift": 8,
}

# Errors that mean "the document changed under us" — safe to retry while polling.
_TRANSIENT_MARKERS = (
    "Execution context was destroyed",
    "Cannot find context with specified id",
    "Inspected target navigated or closed",
    "Cannot find default execution context",
)

# Selector engine shared by every DOM helper. Supported forms:
#   css (default) | css=...   → querySelectorAll
#   xpath=...  or  //...      → XPath
#   text=Sign in              → deepest elements whose text contains the words
#   text="Sign in"            → deepest elements whose text equals the words
JS_HELPERS = r"""
const __all = (sel) => {
  if (typeof sel !== 'string' || !sel.trim()) throw new Error('Selector must be a non-empty string');
  sel = sel.trim();
  if (sel.startsWith('xpath=') || sel.startsWith('//') || sel.startsWith('(//')) {
    const xp = sel.startsWith('xpath=') ? sel.slice(6) : sel;
    const snap = document.evaluate(xp, document, null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE, null);
    const out = [];
    for (let i = 0; i < snap.snapshotLength; i++) {
      const node = snap.snapshotItem(i);
      if (node.nodeType === 1) out.push(node);
    }
    return out;
  }
  if (sel.startsWith('text=')) {
    let needle = sel.slice(5).trim();
    let exact = false;
    if (needle.length >= 2 && ((needle[0] === '"' && needle.endsWith('"')) || (needle[0] === "'" && needle.endsWith("'")))) {
      exact = true;
      needle = needle.slice(1, -1);
    }
    const norm = (s) => (s || '').replace(/\s+/g, ' ').trim().toLowerCase();
    needle = norm(needle);
    if (!needle) throw new Error('text= selector needs some text');
    const skip = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'HEAD', 'HTML', 'BODY']);
    const label = (el) => norm(el.tagName === 'INPUT' ? (el.value || el.placeholder) : el.textContent);
    const hits = new Set();
    for (const el of document.querySelectorAll('body *')) {
      if (skip.has(el.tagName)) continue;
      const text = label(el);
      if (exact ? text === needle : text.includes(needle)) hits.add(el);
    }
    return Array.from(hits).filter((el) => !Array.from(el.children).some((c) => hits.has(c)));
  }
  if (sel.startsWith('css=')) sel = sel.slice(4);
  return Array.from(document.querySelectorAll(sel));
};
const __visible = (el) => {
  if (!el || !el.isConnected) return false;
  const rect = el.getBoundingClientRect();
  if (rect.width <= 0 || rect.height <= 0) return false;
  const style = getComputedStyle(el);
  return style.visibility !== 'hidden' && style.display !== 'none';
};
const __pick = (sel) => {
  const els = __all(sel);
  if (!els.length) throw new Error('No element matches selector: ' + sel);
  return els.find(__visible) || els[0];
};
const __clip = (s, n) => {
  s = (s == null ? '' : String(s)).replace(/\s+/g, ' ').trim();
  return s.length > n ? s.slice(0, n) + '…' : s;
};
const __setValue = (el, value) => {
  const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype
    : el instanceof HTMLSelectElement ? HTMLSelectElement.prototype
    : HTMLInputElement.prototype;
  const desc = Object.getOwnPropertyDescriptor(proto, 'value');
  if (desc && desc.set && el instanceof proto.constructor) desc.set.call(el, value); else el.value = value;
};
"""



_NOT_FOUND_MARKER = "No element matches selector"


def _is_transient(exc: Exception) -> bool:
    text = str(exc)
    return any(marker in text for marker in _TRANSIENT_MARKERS)


def js_call(body: str, **args: Any) -> str:
    """Wrap ``body`` (a function body using ``args``) with the selector helpers."""
    return (
        "(async () => {" + JS_HELPERS
        + "const args = " + json.dumps(args, ensure_ascii=False) + ";\n"
        + body + "\n})()"
    )


def parse_key(spec: str) -> dict:
    """Parse ``"Enter"``, ``"a"``, ``"Control+A"``, ``"Shift+Tab"`` into CDP fields."""
    if not isinstance(spec, str) or not spec:
        raise ValueError("Key must be a non-empty string")
    parts = [spec] if spec == "+" else [p for p in spec.split("+")]
    if spec != "+" and spec.endswith("++"):
        parts = [p for p in spec[:-2].split("+")] + ["+"]
    if any(p == "" for p in parts):
        raise ValueError(f"Invalid key: {spec!r}")
    *mods, key = parts
    modifiers = 0
    for mod in mods:
        bit = _MODIFIERS.get(mod.lower())
        if bit is None:
            raise ValueError(f"Unknown modifier {mod!r} in key {spec!r}")
        modifiers |= bit

    named = _NAMED_KEYS.get(key.lower())
    if named:
        vk, code, key_value, text = named
    elif len(key) == 1:
        key_value = key
        upper = key.upper()
        if upper.isalpha() and upper.isascii():
            vk, code = ord(upper), f"Key{upper}"
        elif key.isdigit():
            vk, code = ord(key), f"Digit{key}"
        else:
            vk, code = 0, ""
        text = key
    else:
        raise ValueError(
            f"Unknown key {key!r}. Use a single character or one of: "
            + ", ".join(sorted({v[1] for v in _NAMED_KEYS.values()}))
        )
    # With Ctrl/Alt/Meta held the key is a shortcut, not text input; "Control+A"
    # means the A key, which reports key "a" unless Shift is held too.
    if modifiers & (1 | 2 | 4):
        text = ""
        if len(key_value) == 1 and key_value.isalpha():
            key_value = key_value.upper() if modifiers & 8 else key_value.lower()
    return {"key": key_value, "code": code, "windowsVirtualKeyCode": vk,
            "text": text, "modifiers": modifiers}


class PageSession:
    """One CDP connection attached to one tab."""

    MAX_CONSOLE = 500

    def __init__(self, ws_url: str, target_id: str, timeout: float = 30.0,
                 init_scripts: Sequence[str] = (), dialog_policy: str = "accept",
                 capture_console: bool = False):
        self.target_id = target_id
        self.timeout = timeout
        self.dialog_policy = dialog_policy if dialog_policy in ("accept", "dismiss") else "accept"
        self.console: list[dict] = []
        self.dialogs: list[dict] = []
        self._capture_console = capture_console
        self._documents: dict[str, dict] = {}
        self.conn = CDPConnection(ws_url, timeout=timeout)
        try:
            self.conn.add_handler(self._on_event)
            self.conn.send("Page.enable")
            # A dialog left open by an earlier (already disconnected) command
            # would block every evaluation; answer it. Errors are ignored.
            self.conn.send_nowait("Page.handleJavaScriptDialog", {"accept": self._accept})
            self.conn.send("Page.setLifecycleEventsEnabled", {"enabled": True})
            tree = self.conn.send("Page.getFrameTree")
            self.main_frame_id = tree["frameTree"]["frame"]["id"]
            for source in init_scripts:
                self.conn.send("Page.addScriptToEvaluateOnNewDocument", {"source": source})
            if capture_console:
                self.conn.send("Runtime.enable")
        except Exception:
            self.conn.close()
            raise

    # ── lifecycle ────────────────────────────────────────────────

    @property
    def closed(self) -> bool:
        return self.conn.closed

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "PageSession":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    @property
    def _accept(self) -> bool:
        return self.dialog_policy != "dismiss"

    def _on_event(self, event: dict) -> None:
        method = event.get("method")
        params = event.get("params", {})
        if method == "Page.javascriptDialogOpening":
            self.dialogs.append({
                "type": params.get("type"), "message": params.get("message"),
                "url": params.get("url"), "handled": "accepted" if self._accept else "dismissed",
            })
            self.conn.send_nowait("Page.handleJavaScriptDialog", {"accept": self._accept})
        elif method == "Network.responseReceived":
            if params.get("type") == "Document" and params.get("loaderId"):
                response = params.get("response", {})
                self._documents[params["loaderId"]] = {
                    "status": response.get("status"),
                    "mime_type": response.get("mimeType"),
                }
        elif method == "Runtime.consoleAPICalled":
            parts = []
            for arg in params.get("args", []):
                if "value" in arg:
                    value = arg["value"]
                    parts.append(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False))
                else:
                    parts.append(str(arg.get("description") or arg.get("unserializableValue") or arg.get("type")))
            self._log(params.get("type", "log"), " ".join(parts))
        elif method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails", {})
            text = (details.get("exception") or {}).get("description") or details.get("text", "")
            self._log("exception", text.splitlines()[0] if text else "")

    def _log(self, level: str, text: str) -> None:
        self.console.append({"level": level, "text": text[:2000]})
        if len(self.console) > self.MAX_CONSOLE:
            del self.console[: len(self.console) - self.MAX_CONSOLE]

    # ── JavaScript ───────────────────────────────────────────────

    def evaluate(self, expression: str, timeout: Optional[float] = None,
                 await_promise: bool = True, user_gesture: bool = True) -> Any:
        """Evaluate ``expression`` in the page and return its JSON value."""
        limit = self.timeout if timeout is None else timeout
        try:
            result = self.conn.send("Runtime.evaluate", {
                "expression": expression,
                "awaitPromise": await_promise,
                "returnByValue": True,
                "userGesture": user_gesture,
            }, timeout=limit)
        except CDPTimeout:
            raise PageTimeout(
                f"Timed out: JavaScript did not finish within {limit:g}s"
                + (" (a dialog was open)" if self.dialogs else "")
            ) from None
        details = result.get("exceptionDetails")
        if details:
            exception = details.get("exception") or {}
            text = exception.get("description") or exception.get("value") or details.get("text") or "error"
            first = str(text).splitlines()[0]
            if _NOT_FOUND_MARKER in first:
                raise ElementNotFound(first.split("Error: ", 1)[-1])
            raise JSError("JavaScript error: " + first)
        value = result.get("result", {})
        if value.get("type") == "undefined":
            return None
        if "value" in value:
            return value["value"]
        if "unserializableValue" in value:
            return value["unserializableValue"]
        return value.get("description")

    def call(self, body: str, timeout: Optional[float] = None, **args: Any) -> Any:
        """Run a helper function body (may use ``args`` and the selector helpers)."""
        return self.evaluate(js_call(body, **args), timeout=timeout)

    def run_function(self, code: str, args: Optional[dict] = None,
                     timeout: Optional[float] = None) -> Any:
        """Run user ``code`` as an async function body; ``args`` is in scope."""
        expression = (
            "(async (args) => {\n" + code + "\n})(" + json.dumps(args or {}, ensure_ascii=False) + ")"
        )
        return self.evaluate(expression, timeout=timeout)

    def check_syntax(self, source: str) -> Optional[str]:
        """Return a syntax error message for ``source`` or None when it compiles."""
        self.conn.send("Runtime.enable")   # compileScript needs the Runtime agent
        try:
            result = self.conn.send("Runtime.compileScript", {
                "expression": source, "sourceURL": "cli-anything-syntax-check.js",
                "persistScript": False,
            })
        finally:
            if not self._capture_console:
                self.conn.send("Runtime.disable")
        details = result.get("exceptionDetails")
        if not details:
            return None
        exception = details.get("exception") or {}
        text = exception.get("description") or details.get("text") or "SyntaxError"
        line = details.get("lineNumber")
        return str(text).splitlines()[0] + (f" (line {line + 1})" if isinstance(line, int) else "")

    # ── waiting ──────────────────────────────────────────────────

    def _poll(self, expression: str, timeout: float, interval: float = 0.1,
              describe: str = "condition") -> Any:
        """Poll ``expression`` until truthy; tolerate navigations in between."""
        deadline = time.monotonic() + timeout
        last_error = ""
        while True:
            try:
                value = self.evaluate(expression, timeout=max(1.0, min(timeout, 10.0)))
                if value:
                    return value
            except CDPClosed:
                raise
            except (JSError, CDPError, RuntimeError) as exc:
                if not _is_transient(exc):
                    raise
                last_error = str(exc)
            if time.monotonic() >= deadline:
                raise PageTimeout(
                    f"Timed out after {timeout:g}s waiting for {describe}"
                    + (f" ({last_error})" if last_error else "")
                )
            time.sleep(interval)

    def wait_ready_state(self, wait_until: str = "load", timeout: float = 30.0) -> None:
        if wait_until == "none":
            return
        states = "['complete']" if wait_until != "domcontentloaded" else "['interactive','complete']"
        self._poll(f"{states}.includes(document.readyState)", timeout, 0.05,
                   f"document to reach '{wait_until}'")

    def wait_for_function(self, expression: str, timeout: float = 30.0,
                          interval: float = 0.1) -> Any:
        return self._poll(f"(async () => ({expression}))()", timeout, interval,
                          f"expression to be truthy: {expression[:120]}")

    def wait_for_selector(self, selector: str, state: str = "visible",
                          timeout: float = 30.0) -> dict:
        if state not in SELECTOR_STATES:
            raise ValueError(f"state must be one of {', '.join(SELECTOR_STATES)}")
        body = """
          const els = __all(args.selector);
          const visible = els.filter(__visible).length;
          const ok = args.state === 'attached' ? els.length > 0
            : args.state === 'visible' ? visible > 0
            : args.state === 'hidden' ? visible === 0
            : els.length === 0;
          return ok ? {count: els.length, visible} : null;
        """
        found = self._poll(js_call(body, selector=selector, state=state), timeout, 0.1,
                           f"selector {selector!r} to be {state}")
        return {"selector": selector, "state": state, **found}

    def _wait_main_frame_navigation(self, timeout: float) -> str:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            event = self.conn.next_event(remaining) if remaining > 0 else None
            if event is None:
                raise PageTimeout(f"Timed out after {timeout:g}s waiting for a navigation")
            method, params = event.get("method"), event.get("params", {})
            if method == "Page.frameNavigated" and not params.get("frame", {}).get("parentId"):
                return "document"
            if method == "Page.navigatedWithinDocument" and params.get("frameId") == self.main_frame_id:
                return "same-document"

    # ── navigation ───────────────────────────────────────────────

    def info(self) -> dict:
        data = self.evaluate(
            "({url: location.href, title: document.title, ready_state: document.readyState})"
        ) or {}
        return {"tab": self.target_id, **data}

    def navigate(self, url: str, wait_until: str = "load", timeout: float = 30.0) -> dict:
        if wait_until not in WAIT_UNTIL:
            raise ValueError(f"wait_until must be one of {', '.join(WAIT_UNTIL)}")
        started = time.monotonic()
        self.conn.clear_events()
        self.conn.send("Network.enable")
        try:
            result = self.conn.send("Page.navigate", {"url": url}, timeout=timeout)
            if result.get("errorText"):
                raise NavigationError(f"Navigation to {url} failed: {result['errorText']}")
            loader_id = result.get("loaderId")
            frame_id = result.get("frameId", self.main_frame_id)
            if loader_id and wait_until != "none":
                wanted = _LIFECYCLE_NAMES[wait_until]
                remaining = max(0.1, timeout - (time.monotonic() - started))
                try:
                    self.conn.wait_for_event(
                        "Page.lifecycleEvent",
                        lambda p: p.get("frameId") == frame_id and p.get("loaderId") == loader_id
                        and p.get("name") == wanted,
                        timeout=remaining,
                    )
                except CDPTimeout:
                    raise PageTimeout(
                        f"Timed out after {timeout:g}s waiting for '{wait_until}' on {url}"
                    ) from None
            document = self._documents.get(loader_id or "", {})
        finally:
            try:
                self.conn.send("Network.disable")
            except RuntimeError:
                pass
        info = self.info()
        info["status"] = document.get("status")
        info["duration_ms"] = int((time.monotonic() - started) * 1000)
        return info

    def reload(self, wait_until: str = "load", timeout: float = 30.0,
               ignore_cache: bool = False) -> dict:
        self.conn.clear_events()
        self.conn.send("Page.reload", {"ignoreCache": bool(ignore_cache)})
        if wait_until != "none":
            started = time.monotonic()
            self._wait_main_frame_navigation(timeout)
            self.wait_ready_state(wait_until, max(0.1, timeout - (time.monotonic() - started)))
        return self.info()

    def history_go(self, delta: int, wait_until: str = "load", timeout: float = 30.0) -> dict:
        history = self.conn.send("Page.getNavigationHistory")
        index = history["currentIndex"] + delta
        entries = history["entries"]
        if index < 0 or index >= len(entries):
            raise RuntimeError("No %s page in this tab's history" % ("previous" if delta < 0 else "next"))
        self.conn.clear_events()
        self.conn.send("Page.navigateToHistoryEntry", {"entryId": entries[index]["id"]})
        if wait_until != "none":
            started = time.monotonic()
            self._wait_main_frame_navigation(timeout)
            self.wait_ready_state(wait_until, max(0.1, timeout - (time.monotonic() - started)))
        return self.info()

    # ── reading the DOM ──────────────────────────────────────────

    def text(self, selector: Optional[str] = None) -> str:
        if selector:
            return self.call("const el = __pick(args.selector); return el.innerText ?? el.textContent ?? '';",
                             selector=selector) or ""
        return self.evaluate("document.body ? document.body.innerText : ''") or ""

    def html(self, selector: Optional[str] = None, inner: bool = False) -> str:
        if selector:
            return self.call(
                "const el = __pick(args.selector); return args.inner ? el.innerHTML : el.outerHTML;",
                selector=selector, inner=inner) or ""
        return self.evaluate(
            "(document.doctype ? new XMLSerializer().serializeToString(document.doctype) + '\\n' : '')"
            " + document.documentElement.outerHTML") or ""

    def attr(self, selector: str, name: str) -> Any:
        body = """
          const el = __pick(args.selector);
          const attr = el.getAttribute(args.name);
          if (attr !== null) return attr;
          const prop = el[args.name];
          return (prop === undefined || typeof prop === 'function' || typeof prop === 'object') ? null : prop;
        """
        return self.call(body, selector=selector, name=name)

    def query(self, selector: str, limit: int = 20) -> dict:
        body = """
          const els = __all(args.selector);
          const keep = ['href', 'src', 'name', 'type', 'value', 'placeholder', 'role', 'aria-label', 'title', 'alt', 'for'];
          const elements = els.slice(0, args.limit).map((el, index) => {
            const rect = el.getBoundingClientRect();
            const attrs = {};
            for (const k of keep) { const v = el.getAttribute(k); if (v !== null && v !== '') attrs[k] = __clip(v, 300); }
            const item = {index, tag: el.tagName.toLowerCase(), visible: __visible(el),
              text: __clip(el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' ? el.value : el.textContent, 200)};
            if (el.id) item.id = el.id;
            if (el.classList.length) item.class = Array.from(el.classList).join(' ');
            if (Object.keys(attrs).length) item.attrs = attrs;
            item.rect = {x: Math.round(rect.x), y: Math.round(rect.y), width: Math.round(rect.width), height: Math.round(rect.height)};
            return item;
          });
          return {selector: args.selector, count: els.length, returned: elements.length, elements};
        """
        return self.call(body, selector=selector, limit=max(0, int(limit)))

    # ── input ────────────────────────────────────────────────────

    def _locate(self, selector: str, timeout: float, require_visible: bool = True) -> dict:
        """Wait for the element, scroll it into view and return its center point."""
        self.wait_for_selector(selector, "visible" if require_visible else "attached", timeout)
        body = """
          const el = __pick(args.selector);
          el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
          const rect = el.getBoundingClientRect();
          const x = rect.x + rect.width / 2, y = rect.y + rect.height / 2;
          const top = document.elementFromPoint(x, y);
          return {x, y, width: rect.width, height: rect.height, tag: el.tagName.toLowerCase(),
            text: __clip(el.tagName === 'INPUT' ? (el.value || el.placeholder) : el.textContent, 80),
            hit: !!top && (top === el || el.contains(top) || top.contains(el))};
        """
        return self.call(body, selector=selector)

    def _mouse(self, kind: str, x: float, y: float, button: str = "none", clicks: int = 0) -> None:
        self.conn.send("Input.dispatchMouseEvent", {
            "type": kind, "x": x, "y": y, "button": button, "clickCount": clicks,
            "buttons": {"left": 1, "right": 2, "middle": 4}.get(button, 0) if kind == "mousePressed" else 0,
        })

    def click(self, selector: str, button: str = "left", count: int = 1,
              timeout: float = 30.0, force: bool = False, wait_nav: bool = False,
              wait_until: str = "load") -> dict:
        if button not in ("left", "right", "middle"):
            raise ValueError("button must be left, right or middle")
        count = max(1, int(count))
        started = time.monotonic()
        spot = self._locate(selector, timeout, require_visible=not force)
        self.conn.clear_events()
        if force:
            self.call("__pick(args.selector).click(); return true;", selector=selector)
        else:
            self._mouse("mouseMoved", spot["x"], spot["y"])
            for n in range(1, count + 1):
                self._mouse("mousePressed", spot["x"], spot["y"], button, n)
                self._mouse("mouseReleased", spot["x"], spot["y"], button, n)
        result = {"selector": selector, "clicked": True, "tag": spot["tag"], "text": spot["text"],
                  "x": round(spot["x"]), "y": round(spot["y"])}
        if not force and not spot["hit"]:
            result["warning"] = ("Another element covers the click point; the click may have "
                                 "landed on it. Use --force to call element.click() instead.")
        if wait_nav:
            remaining = max(0.1, timeout - (time.monotonic() - started))
            result["navigation"] = self._wait_main_frame_navigation(remaining)
            if result["navigation"] == "document":
                self.wait_ready_state(wait_until, max(0.1, timeout - (time.monotonic() - started)))
            result.update({k: v for k, v in self.info().items() if k in ("url", "title")})
        return result

    def hover(self, selector: str, timeout: float = 30.0) -> dict:
        spot = self._locate(selector, timeout)
        self._mouse("mouseMoved", spot["x"], spot["y"])
        return {"selector": selector, "hovered": True, "x": round(spot["x"]), "y": round(spot["y"])}

    def press(self, key: str, selector: Optional[str] = None, timeout: float = 30.0) -> dict:
        fields = parse_key(key)
        if selector:
            self._locate(selector, timeout)
            self.call("__pick(args.selector).focus(); return true;", selector=selector)
        down = {"type": "keyDown" if fields["text"] else "rawKeyDown",
                "key": fields["key"], "code": fields["code"],
                "windowsVirtualKeyCode": fields["windowsVirtualKeyCode"],
                "nativeVirtualKeyCode": fields["windowsVirtualKeyCode"],
                "modifiers": fields["modifiers"]}
        if fields["text"]:
            down["text"] = fields["text"]
            down["unmodifiedText"] = fields["text"]
        self.conn.send("Input.dispatchKeyEvent", down)
        self.conn.send("Input.dispatchKeyEvent", {
            "type": "keyUp", "key": fields["key"], "code": fields["code"],
            "windowsVirtualKeyCode": fields["windowsVirtualKeyCode"],
            "nativeVirtualKeyCode": fields["windowsVirtualKeyCode"],
            "modifiers": fields["modifiers"]})
        return {"pressed": key}

    def type_text(self, selector: str, text: str, clear: bool = True, enter: bool = False,
                  delay: float = 0.0, timeout: float = 30.0) -> dict:
        self._locate(selector, timeout)
        body = """
          const el = __pick(args.selector);
          el.focus();
          if (args.clear) {
            if ('value' in el) { __setValue(el, ''); el.dispatchEvent(new Event('input', {bubbles: true})); }
            else if (el.isContentEditable) { el.textContent = ''; el.dispatchEvent(new Event('input', {bubbles: true})); }
          } else {
            // Append: a freshly focused field has its caret at the start.
            try {
              if (typeof el.value === 'string' && el.setSelectionRange) {
                el.setSelectionRange(el.value.length, el.value.length);
              } else if (el.isContentEditable) {
                const range = document.createRange();
                range.selectNodeContents(el); range.collapse(false);
                const sel = getSelection(); sel.removeAllRanges(); sel.addRange(range);
              }
            } catch (e) { /* e.g. <input type=number> has no selection API */ }
          }
          return document.activeElement === el || el.contains(document.activeElement);
        """
        focused = self.call(body, selector=selector, clear=clear)
        if not focused:
            raise RuntimeError(f"Element {selector!r} cannot take keyboard focus")
        text = "" if text is None else str(text)
        if delay and delay > 0:
            for char in text:
                self.conn.send("Input.insertText", {"text": char})
                time.sleep(delay)
        elif text:
            self.conn.send("Input.insertText", {"text": text})
        if enter:
            self.press("Enter")
        return {"selector": selector, "typed": len(text), "cleared": bool(clear), "enter": bool(enter)}

    def select_option(self, selector: str, value: Optional[str] = None,
                      label: Optional[str] = None, index: Optional[int] = None,
                      timeout: float = 30.0) -> dict:
        if value is None and label is None and index is None:
            raise ValueError("Provide one of: value, label, index")
        self.wait_for_selector(selector, "attached", timeout)
        body = """
          const el = __pick(args.selector);
          if (el.tagName !== 'SELECT') throw new Error('Element is not a <select>: ' + args.selector);
          const options = Array.from(el.options);
          const option = args.index != null ? options[args.index]
            : args.value != null ? options.find((o) => o.value === args.value)
            : options.find((o) => o.label.trim() === args.label || o.textContent.trim() === args.label);
          if (!option) throw new Error('No matching <option>; available values: ' + options.map((o) => o.value).join(', '));
          el.value = option.value;
          option.selected = true;
          el.dispatchEvent(new Event('input', {bubbles: true}));
          el.dispatchEvent(new Event('change', {bubbles: true}));
          return {selector: args.selector, value: el.value, label: option.label};
        """
        return self.call(body, selector=selector, value=value, label=label, index=index)

    def scroll(self, selector: Optional[str] = None, to: Optional[str] = None,
               x: float = 0, y: float = 0) -> dict:
        body = """
          if (args.selector) __pick(args.selector).scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
          else if (args.to === 'top') window.scrollTo({top: 0, left: 0, behavior: 'instant'});
          else if (args.to === 'bottom') window.scrollTo({top: document.documentElement.scrollHeight, left: 0, behavior: 'instant'});
          else window.scrollBy({left: args.x, top: args.y, behavior: 'instant'});
          return {scroll_x: Math.round(window.scrollX), scroll_y: Math.round(window.scrollY),
            page_height: document.documentElement.scrollHeight, viewport_height: window.innerHeight};
        """
        if to not in (None, "top", "bottom"):
            raise ValueError("to must be 'top' or 'bottom'")
        return self.call(body, selector=selector, to=to, x=x or 0, y=y or 0)

    def upload(self, selector: str, files: Sequence[str], timeout: float = 30.0) -> dict:
        self.wait_for_selector(selector, "attached", timeout)
        result = self.conn.send("Runtime.evaluate", {
            "expression": "(() => {" + JS_HELPERS + "return __pick(" + json.dumps(selector) + ");})()",
            "returnByValue": False,
        })
        if result.get("exceptionDetails"):
            raise ElementNotFound(f"No element matches selector: {selector}")
        object_id = result.get("result", {}).get("objectId")
        if not object_id:
            raise RuntimeError(f"Cannot resolve element for selector: {selector}")
        try:
            self.conn.send("DOM.setFileInputFiles", {"files": list(files), "objectId": object_id})
        finally:
            self.conn.send_nowait("Runtime.releaseObject", {"objectId": object_id})
        return {"selector": selector, "files": list(files)}

    # ── capture ──────────────────────────────────────────────────

    def screenshot(self, full_page: bool = False, selector: Optional[str] = None,
                   image_format: str = "png", quality: Optional[int] = None) -> bytes:
        image_format = (image_format or "png").lower()
        if image_format == "jpg":
            image_format = "jpeg"
        if image_format not in IMAGE_FORMATS:
            raise ValueError(f"format must be one of {', '.join(IMAGE_FORMATS)}")
        params: dict[str, Any] = {"format": image_format}
        if quality is not None and image_format != "png":
            params["quality"] = max(0, min(100, int(quality)))
        if selector:
            self.wait_for_selector(selector, "visible", self.timeout)
            rect = self.call("""
              const el = __pick(args.selector);
              el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
              const r = el.getBoundingClientRect();
              return {x: r.x + window.scrollX, y: r.y + window.scrollY, width: r.width, height: r.height};
            """, selector=selector)
            params["clip"] = {**rect, "scale": 1}
            params["captureBeyondViewport"] = True
        elif full_page:
            metrics = self.conn.send("Page.getLayoutMetrics")
            size = metrics.get("cssContentSize") or metrics.get("contentSize") or {}
            width = max(1, int(size.get("width", 0)))
            height = max(1, min(int(size.get("height", 0)), 16384))
            params["clip"] = {"x": 0, "y": 0, "width": width, "height": height, "scale": 1}
            params["captureBeyondViewport"] = True
        result = self.conn.send("Page.captureScreenshot", params, timeout=max(self.timeout, 60.0))
        return base64.b64decode(result["data"])

    def pdf(self, landscape: bool = False, background: bool = True, paper: str = "a4",
            scale: float = 1.0, page_ranges: Optional[str] = None,
            margin: Optional[float] = None) -> bytes:
        size = PAPER_SIZES.get((paper or "a4").lower())
        if not size:
            raise ValueError(f"paper must be one of {', '.join(sorted(PAPER_SIZES))}")
        if not 0.1 <= float(scale) <= 2.0:
            raise ValueError("scale must be between 0.1 and 2.0")
        params: dict[str, Any] = {
            "landscape": bool(landscape), "printBackground": bool(background),
            "paperWidth": size[0], "paperHeight": size[1], "scale": float(scale),
        }
        if page_ranges:
            params["pageRanges"] = page_ranges
        if margin is not None:
            params.update(marginTop=margin, marginBottom=margin, marginLeft=margin, marginRight=margin)
        try:
            result = self.conn.send("Page.printToPDF", params, timeout=max(self.timeout, 120.0))
        except CDPError as exc:
            raise RuntimeError(f"PDF export failed: {exc.cdp_message}") from exc
        return base64.b64decode(result["data"])

    # ── cookies ──────────────────────────────────────────────────

    def cookies(self, all_sites: bool = False) -> list[dict]:
        if all_sites:
            try:
                return self.conn.send("Storage.getCookies").get("cookies", [])
            except CDPError:
                return self.conn.send("Network.getAllCookies").get("cookies", [])
        return self.conn.send("Network.getCookies").get("cookies", [])

    def set_cookie(self, cookie: dict) -> bool:
        params = dict(cookie)
        if not params.get("url") and not params.get("domain"):
            params["url"] = self.info().get("url")
        try:
            result = self.conn.send("Network.setCookie", params)
        except CDPError as exc:
            raise ValueError(f"Invalid cookie: {exc.cdp_message}") from exc
        if not result.get("success", True):
            raise ValueError("Chrome refused the cookie (check url/domain, secure and sameSite)")
        return True

    def set_cookies(self, cookies: Sequence[dict]) -> int:
        allowed = {"name", "value", "url", "domain", "path", "secure", "httpOnly",
                   "sameSite", "expires", "priority"}
        cleaned = []
        for cookie in cookies:
            if not isinstance(cookie, dict) or "name" not in cookie or "value" not in cookie:
                raise ValueError("Each cookie needs at least 'name' and 'value'")
            item = {k: v for k, v in cookie.items() if k in allowed}
            if item.get("expires") in (-1, None):
                item.pop("expires", None)  # session cookie
            cleaned.append(item)
        try:
            self.conn.send("Network.setCookies", {"cookies": cleaned})
        except CDPError as exc:
            raise ValueError(f"Invalid cookies: {exc.cdp_message}") from exc
        return len(cleaned)

    def delete_cookies(self, name: str, url: Optional[str] = None,
                       domain: Optional[str] = None) -> None:
        params = {"name": name}
        if domain:
            params["domain"] = domain
        else:
            params["url"] = url or self.info().get("url")
        self.conn.send("Network.deleteCookies", params)

    def clear_cookies(self) -> None:
        self.conn.send("Network.clearBrowserCookies")
