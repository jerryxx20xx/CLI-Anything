"""Exception types shared by every layer, and their public classification.

The CLI (``--json`` errors), the script runner and the HTTP API all report
failures with the same machine-readable ``type``; ``classify`` is the single
place that decides it.
"""

from __future__ import annotations


class BrowserNotRunning(RuntimeError):
    """No browser is attached to the session."""


class ChromeNotFound(RuntimeError):
    """No Chrome-family executable could be located."""


class ProfileInUse(RuntimeError):
    """Chrome handed the launch over to another process using the same profile."""

    def __init__(self, message: str, user_data_dir: str = "", pids=()):
        super().__init__(message)
        self.user_data_dir = user_data_dir
        self.pids = list(pids)


class JSError(RuntimeError):
    """JavaScript evaluated in the page threw."""


class ElementNotFound(JSError):
    """A selector matched nothing."""


class PageTimeout(RuntimeError):
    """A wait (selector, navigation, expression, script) ran out of time."""


class NavigationError(RuntimeError):
    """Chrome could not load the requested URL."""


def classify(exc: BaseException) -> tuple[int, str]:
    """Return ``(http_status, error_type)`` for an exception raised by an action."""
    # Imported lazily: cdp/script import nothing from here, but keep this module leaf-level.
    from cli_anything.chrome.utils.cdp import CDPClosed, CDPError, CDPTimeout

    name = type(exc).__name__
    if name == "ScriptError":
        return 400, "invalid_script"
    if name == "StepFailed":            # failed assertion, unknown variable, ...
        return 422, "step_failed"
    if isinstance(exc, PermissionError):
        return 403, "forbidden"
    if isinstance(exc, ValueError):
        return 400, "invalid_request"
    if isinstance(exc, BrowserNotRunning):
        return 409, "browser_not_running"
    if isinstance(exc, ChromeNotFound):
        return 503, "dependency_error"
    if isinstance(exc, (PageTimeout, CDPTimeout)):
        return 504, "timeout"
    if isinstance(exc, ElementNotFound):
        return 404, "element_not_found"
    if isinstance(exc, JSError):
        return 422, "javascript_error"
    if isinstance(exc, NavigationError):
        return 502, "navigation_error"
    if isinstance(exc, (CDPClosed, CDPError)):
        return 502, "browser_error"
    if isinstance(exc, RuntimeError):
        return 500, "runtime_error"
    return 500, "internal_error"
