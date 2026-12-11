"""Minimal synchronous Chrome DevTools Protocol (CDP) client.

One :class:`CDPConnection` wraps one WebSocket to Chrome. It is deliberately
small: send a command and wait for its reply, buffer the events that arrive in
between, and let callers wait for a specific event.

A connection is owned by a single thread. It is not safe to share one between
threads; open one connection per thread instead (Chrome allows many clients on
the same target).
"""

from __future__ import annotations

import json
import time
from collections import deque
from typing import Any, Callable, Optional


class CDPError(RuntimeError):
    """Chrome answered a command with a protocol error."""

    def __init__(self, method: str, error: dict):
        self.method = method
        self.code = error.get("code")
        self.cdp_message = error.get("message", "")
        self.data = error.get("data")
        detail = self.cdp_message + (f" ({self.data})" if self.data else "")
        super().__init__(f"{method} failed: {detail}")


class CDPTimeout(RuntimeError):
    """No reply (or no matching event) arrived in time."""


class CDPClosed(RuntimeError):
    """The WebSocket to Chrome was closed."""


EventHandler = Callable[[dict], None]


class CDPConnection:
    """A single WebSocket connection to a Chrome target."""

    MAX_BUFFERED_EVENTS = 5000

    def __init__(self, ws_url: str, timeout: float = 30.0):
        try:
            import websocket  # websocket-client
        except ImportError as exc:  # pragma: no cover - dependency is declared in setup.py
            raise RuntimeError(
                "The 'websocket-client' package is required. Install it with: "
                "pip install websocket-client"
            ) from exc

        self._websocket = websocket
        self.ws_url = ws_url
        self.default_timeout = timeout
        self._next_id = 0
        self._events: deque[dict] = deque(maxlen=self.MAX_BUFFERED_EVENTS)
        self._handlers: list[EventHandler] = []
        self._closed = False
        try:
            # Chrome >= 111 rejects WebSocket handshakes that carry an Origin
            # header unless --remote-allow-origins is set, so never send one.
            self._ws = websocket.create_connection(
                ws_url, timeout=timeout, suppress_origin=True
            )
        except Exception as exc:
            raise CDPClosed(f"Cannot connect to Chrome at {ws_url}: {exc}") from exc

    # ── lifecycle ────────────────────────────────────────────────

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._ws.close()
        except Exception:
            pass

    def __enter__(self) -> "CDPConnection":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    @property
    def closed(self) -> bool:
        return self._closed

    # ── events ───────────────────────────────────────────────────

    def add_handler(self, handler: EventHandler) -> None:
        """Call ``handler(event)`` for every event as soon as it is received."""
        self._handlers.append(handler)

    def clear_events(self) -> None:
        self._events.clear()

    def take_events(self, method: Optional[str] = None) -> list[dict]:
        """Remove and return buffered events (optionally only ``method``)."""
        if method is None:
            taken = list(self._events)
            self._events.clear()
            return taken
        taken = [e for e in self._events if e.get("method") == method]
        if taken:
            remaining = [e for e in self._events if e.get("method") != method]
            self._events.clear()
            self._events.extend(remaining)
        return taken

    # ── wire ─────────────────────────────────────────────────────

    def _recv(self, deadline: float) -> Optional[dict]:
        """Read one message. Returns None when the deadline passes first."""
        if self._closed:
            raise CDPClosed("Connection to Chrome is closed")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        self._ws.settimeout(max(remaining, 0.01))
        try:
            raw = self._ws.recv()
        except self._websocket.WebSocketTimeoutException:
            return None
        except (self._websocket.WebSocketConnectionClosedException, OSError) as exc:
            self._closed = True
            raise CDPClosed(f"Connection to Chrome was lost: {exc}") from exc
        if not raw:
            # An empty frame is what websocket-client returns on a close frame.
            if not self._ws.connected:
                self._closed = True
                raise CDPClosed("Connection to Chrome was closed by the browser")
            return {}
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return {}

    def _dispatch_event(self, message: dict) -> None:
        self._events.append(message)
        for handler in self._handlers:
            try:
                handler(message)
            except Exception:
                # A broken handler must never take the connection down.
                pass

    def _write(self, method: str, params: Optional[dict], session_id: Optional[str]) -> int:
        if self._closed:
            raise CDPClosed("Connection to Chrome is closed")
        self._next_id += 1
        payload: dict[str, Any] = {"id": self._next_id, "method": method}
        if params:
            payload["params"] = params
        if session_id:
            payload["sessionId"] = session_id
        try:
            self._ws.send(json.dumps(payload))
        except Exception as exc:
            self._closed = True
            raise CDPClosed(f"Connection to Chrome was lost: {exc}") from exc
        return self._next_id

    def send_nowait(self, method: str, params: Optional[dict] = None,
                    session_id: Optional[str] = None) -> int:
        """Send a command without waiting for (or caring about) its reply."""
        return self._write(method, params, session_id)

    def send(self, method: str, params: Optional[dict] = None,
             session_id: Optional[str] = None, timeout: Optional[float] = None) -> dict:
        """Send a command and return its ``result`` object."""
        msg_id = self._write(method, params, session_id)
        limit = self.default_timeout if timeout is None else timeout
        deadline = time.monotonic() + limit
        while True:
            message = self._recv(deadline)
            if message is None:
                raise CDPTimeout(f"{method} timed out after {limit:g}s")
            if "id" in message:
                if message["id"] != msg_id:
                    continue  # reply to a send_nowait() command
                if "error" in message:
                    raise CDPError(method, message["error"])
                return message.get("result", {})
            if "method" in message:
                self._dispatch_event(message)

    def wait_for_event(self, method: str,
                       predicate: Optional[Callable[[dict], bool]] = None,
                       timeout: Optional[float] = None,
                       session_id: Optional[str] = None) -> dict:
        """Return the first event named ``method`` (buffered or upcoming).

        The matched event is removed from the buffer. Raises CDPTimeout.
        """
        limit = self.default_timeout if timeout is None else timeout
        deadline = time.monotonic() + limit

        def matches(event: dict) -> bool:
            if event.get("method") != method:
                return False
            if session_id is not None and event.get("sessionId") != session_id:
                return False
            return predicate is None or bool(predicate(event.get("params", {})))

        for event in list(self._events):
            if matches(event):
                self._events.remove(event)
                return event
        while True:
            message = self._recv(deadline)
            if message is None:
                raise CDPTimeout(f"Timed out after {limit:g}s waiting for {method}")
            if "method" in message and "id" not in message:
                if matches(message):
                    # Still let handlers see it, but do not buffer it.
                    for handler in self._handlers:
                        try:
                            handler(message)
                        except Exception:
                            pass
                    return message
                self._dispatch_event(message)

    def next_event(self, timeout: float) -> Optional[dict]:
        """Return the next event (buffered first), or None on timeout."""
        if self._events:
            return self._events.popleft()
        deadline = time.monotonic() + timeout
        while True:
            message = self._recv(deadline)
            if message is None:
                return None
            if "method" in message and "id" not in message:
                for handler in self._handlers:
                    try:
                        handler(message)
                    except Exception:
                        pass
                return message

    def pump(self, duration: float) -> None:
        """Read and buffer events for ``duration`` seconds."""
        deadline = time.monotonic() + duration
        while True:
            message = self._recv(deadline)
            if message is None:
                return
            if "method" in message and "id" not in message:
                self._dispatch_event(message)
