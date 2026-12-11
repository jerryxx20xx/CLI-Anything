"""URL and name validation for cli-anything-chrome.

Threat model: the CLI is often driven by an agent that is itself reading
untrusted web content. Navigation is therefore restricted to http(s) unless the
operator opts in to more, and code-executing schemes are never allowed.

Environment variables (read on every call, so tests and long-lived servers see
changes):

* ``CLI_ANYTHING_CHROME_ALLOWED_SCHEMES`` — comma-separated schemes that may be
  navigated to. Default ``http,https``. Add ``file`` to open local files.
* ``CLI_ANYTHING_CHROME_BLOCK_PRIVATE`` — set to ``1``/``true`` to refuse
  localhost, loopback, link-local and RFC 1918 addresses (SSRF hardening).
"""

from __future__ import annotations

import ipaddress
import os
import re
from urllib.parse import urlparse

# Schemes that execute code in the page or reach browser internals. These are
# refused even when listed in CLI_ANYTHING_CHROME_ALLOWED_SCHEMES.
NEVER_ALLOWED_SCHEMES = frozenset({
    "javascript", "vbscript", "chrome", "chrome-extension", "devtools",
    "view-source", "chrome-untrusted",
})

DEFAULT_ALLOWED_SCHEMES = ("http", "https")

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def allowed_schemes() -> set[str]:
    raw = os.environ.get("CLI_ANYTHING_CHROME_ALLOWED_SCHEMES")
    if raw is None:
        schemes = set(DEFAULT_ALLOWED_SCHEMES)
    else:
        schemes = {s.strip().lower() for s in raw.split(",") if s.strip()}
    return schemes - NEVER_ALLOWED_SCHEMES


def block_private_networks() -> bool:
    return os.environ.get("CLI_ANYTHING_CHROME_BLOCK_PRIVATE", "").strip().lower() in ("1", "true", "yes")


def is_private_host(hostname: str) -> bool:
    """True for localhost, loopback, link-local, private and unspecified hosts."""
    host = (hostname or "").strip().strip("[]").lower().rstrip(".")
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    if getattr(addr, "ipv4_mapped", None):
        addr = addr.ipv4_mapped
    return (
        addr.is_loopback or addr.is_private or addr.is_link_local
        or addr.is_unspecified or addr.is_reserved
    )


def validate_url(url: str) -> str:
    """Return the normalized URL or raise ValueError explaining the refusal."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("URL must be a non-empty string")
    url = url.strip()
    if any(ch in url for ch in ("\n", "\r", "\t", "\x00")):
        raise ValueError("URL contains control characters")
    if url == "about:blank":
        return url

    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    if not scheme:
        raise ValueError(
            f"URL has no scheme: {url!r}. Use a full URL such as https://example.com"
        )
    if scheme in NEVER_ALLOWED_SCHEMES:
        raise ValueError(f"Blocked URL scheme: {scheme}")
    allowed = allowed_schemes()
    if scheme not in allowed:
        raise ValueError(
            f"URL scheme '{scheme}' is not allowed (allowed: {', '.join(sorted(allowed)) or 'none'}). "
            "Set CLI_ANYTHING_CHROME_ALLOWED_SCHEMES to change this."
        )
    if scheme in ("http", "https"):
        if not parsed.hostname:
            raise ValueError(f"URL has no host: {url!r}")
        if block_private_networks() and is_private_host(parsed.hostname):
            raise ValueError(
                f"Private network host blocked: {parsed.hostname} "
                "(CLI_ANYTHING_CHROME_BLOCK_PRIVATE is set)"
            )
    return url


def validate_name(name: str, what: str = "name") -> str:
    """Validate an identifier that ends up in a file name (session, script)."""
    if not isinstance(name, str) or not _NAME_RE.match(name) or ".." in name:
        raise ValueError(
            f"Invalid {what}: {name!r}. Use 1-64 characters: letters, digits, '_', '-', '.'"
        )
    return name
