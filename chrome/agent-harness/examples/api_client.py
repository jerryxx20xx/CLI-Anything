#!/usr/bin/env python3
"""Minimal client for the cli-anything-chrome HTTP API (standard library only).

Start the server first:

    export CLI_ANYTHING_CHROME_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
    cli-anything-chrome serve --auto-start

Then:

    python3 api_client.py https://example.com/
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request


class ChromeApiError(RuntimeError):
    def __init__(self, status: int, kind: str, message: str):
        super().__init__(f"{kind} ({status}): {message}")
        self.status, self.kind = status, kind


class ChromeApi:
    """`api.call("page.open", url=...)` maps to `POST /v1/page/open`."""

    def __init__(self, base: str = "http://127.0.0.1:8787", token: str | None = None):
        self.base = base.rstrip("/")
        self.token = token or os.environ.get("CLI_ANYTHING_CHROME_TOKEN", "")

    def _request(self, method: str, path: str, body: dict | None = None, accept: str | None = None):
        headers = {"Authorization": f"Bearer {self.token}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if accept:
            headers["Accept"] = accept
        request = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            error = json.loads(exc.read()).get("error", {})
            raise ChromeApiError(exc.code, error.get("type", "error"), error.get("message", "")) from None
        return raw if accept else json.loads(raw)

    def call(self, action: str, **params):
        """Run one action, e.g. call("dom.click", selector="#buy")."""
        group, command = action.split(".", 1)
        return self._request("POST", f"/v1/{group}/{command}", params)["result"]

    def image(self, **params) -> bytes:
        """Screenshot as raw PNG bytes."""
        return self._request("POST", "/v1/capture/screenshot", params, accept="image/png")

    def run_script(self, steps: list[dict], **variables) -> dict:
        """Run a whole step list in one request; returns the run report."""
        return self._request("POST", "/v1/script/run", {"steps": steps, "vars": variables})["result"]


def main() -> int:
    url = sys.argv[1] if len(sys.argv) > 1 else "https://example.com/"
    api = ChromeApi()

    page = api.call("page.open", url=url)
    print(f"opened {page['url']} -> {page['title']!r} (HTTP {page.get('status')})")

    links = api.call("js.eval", expression="[...document.links].map(a => a.href).slice(0, 5)")["value"]
    print("first links:", links)

    with open("page.png", "wb") as handle:
        handle.write(api.image(full_page=True))
    print("wrote page.png")

    report = api.run_script(
        [
            {"action": "page.open", "url": "${url}"},
            {"action": "dom.text", "selector": "h1", "save_as": "heading"},
            {"action": "assert", "value": "${heading}", "not_equals": ""},
        ],
        url=url,
    )
    print("script ok:", report["ok"], "| heading:", report["vars"].get("heading"))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
