# CHROME.md — Software-Specific Analysis

Harness for **Google Chrome / Chromium / Microsoft Edge**, built to the
[`HARNESS.md`](../../cli-anything-plugin/HARNESS.md) methodology. This file
records how the browser is driven, what the command surface maps to, and the
design decisions that are specific to this harness.

## 1. Backend analysis

### Engine and control surface

Chrome ships its own automation interface: the **Chrome DevTools Protocol
(CDP)**. Started with `--remote-debugging-port`, the browser exposes

- HTTP endpoints (`/json/version`, `/json/list`, `/json/new`, `/json/activate`,
  `/json/close`)
  for discovery and tab management, and
- one WebSocket per tab (plus a browser-level one) speaking JSON-RPC:
  `Page.navigate`, `Runtime.evaluate`, `Input.dispatchMouseEvent`,
  `Page.captureScreenshot`, `Page.printToPDF`, `Network.getCookies`, …

This is the same interface DevTools, Puppeteer and Playwright use. The harness
speaks it directly through a small synchronous client
(`utils/cdp.py`, built on `websocket-client`), so the real browser does all
the work: rendering, JavaScript, networking, PDF generation, image encoding.
Nothing is reimplemented.

### Why not an extension, WebDriver or an MCP server

| Option | Why it was not used |
|--------|---------------------|
| Browser extension (as in the sibling `browser/` harness via DOMShell) | needs a manual install step in the user's profile; cannot run before page scripts on every tab without extra permissions; no headless servers |
| WebDriver / chromedriver | a second binary whose version must match Chrome's |
| Puppeteer / Playwright | pulls in Node.js or a large Python package plus its own browser download; hides CDP details the auto-run feature needs (`Target.setAutoAttach`, `waitForDebuggerOnStart`) |
| CDP directly | one pure-Python dependency, works with any Chrome-family build, headless or headed |

### Data model

| Concept | Where it lives |
|---------|----------------|
| Session | `~/.cli-anything-chrome/sessions/<name>.json` — host, port, pid, active tab, whether this tool owns the process |
| Profile | `profiles/<name>/` — Chrome's own user-data dir (cookies, storage, logins) |
| Auto-run scripts | `autorun/<name>.json` (+ `.state.json` written by the injector) |
| Logs | `logs/<name>.log` (Chrome), `logs/<name>.autorun.log` (injector) |

Chrome itself holds all page state. The CLI is stateless between invocations
apart from the session file, which is why every command is a short process
and the browser is a long-lived, detached one.

## 2. Command map

| User intent | Command | CDP |
|-------------|---------|-----|
| Start / stop | `browser start|stop|status|version|connect` | process launch, `/json/version`, `Browser.close` |
| Tabs | `tab list|new|select|close` | HTTP endpoints `/json/list`, `/json/new`, `/json/activate`, `/json/close` |
| Navigate | `page open|reload|back|forward|wait` | `Page.navigate`, `Page.reload`, `Page.navigateToHistoryEntry`, lifecycle events |
| Read | `page info|text|html`, `dom query|text|html|attr` | `Runtime.evaluate` |
| Act | `dom click|hover|type|press|select|scroll|upload|wait` | `Input.dispatchMouseEvent`, `Input.insertText`, `Input.dispatchKeyEvent`, `DOM.setFileInputFiles` |
| Script the page | `js eval|run` | `Runtime.evaluate` (`awaitPromise`) |
| Capture | `capture screenshot|pdf` | `Page.captureScreenshot`, `Page.printToPDF` |
| Cookies | `cookie list|set|delete|clear|export|import` | `Network.getCookies`, `Storage.getCookies`, `Network.setCookie(s)`, `Network.clearBrowserCookies` |
| Auto-run | `autorun add|list|show|enable|disable|remove|clear|watch` | `Page.addScriptToEvaluateOnNewDocument`, `Target.setAutoAttach` |
| Automate | `script run|validate|actions|example` | (runs the actions above) |
| Remote control | `serve` | (HTTP front end to the actions above) |

## 3. Architecture

```
chrome_cli.py        Click CLI + REPL; commands are generated from the registry
core/actions.py      THE registry: every capability as <group>.<command> with typed params
core/script.py       step-list runner (variables, retry, assert, reports)
core/server.py       HTTP API (stdlib http.server), auth and host-access policy
core/autorun.py      user-script store, injection wrapper, background injector
core/page.py         one tab: navigation, DOM, input, capture, cookies
core/session.py      named sessions on disk (locked JSON writes)
utils/cdp.py         synchronous CDP client
utils/chrome_backend.py  find/launch/stop Chrome, HTTP endpoints
utils/security.py    URL and name validation
utils/errors.py      exception types and their public classification
```

### One registry, three front ends

`core/actions.py` declares each action once (name, help, typed parameters,
which parameters touch the local machine, whether it is read-only). From that
single declaration:

- `chrome_cli.py` generates the Click commands and options,
- `core/script.py` validates and executes script steps,
- `core/server.py` routes `POST /v1/<group>/<command>` and decides which
  actions may be called with `GET`,
- `script actions` / `GET /v1/actions` document everything.

A unit test asserts that every action's declared parameters equal its Python
signature, so the three surfaces cannot drift apart.

### Interaction fidelity

Clicks, hovers and key presses are dispatched as real input events at the
element's on-screen coordinates (after waiting for visibility and scrolling
into view), not as synthetic `element.click()` calls — pages observe trusted
events, focus changes and default actions exactly as with a human user.
`--force` is the explicit escape hatch to `element.click()`.

### Auto-run user scripts

Requirement: a script registered once must run on *every* matching page load,
including loads no command is waiting for.

`Page.addScriptToEvaluateOnNewDocument` only lasts as long as the CDP
connection that registered it, and applies only to that tab. So:

1. Every command registers the enabled scripts on its own connection before
   doing anything (covers navigations made by that command), and
2. a detached **injector** process (`autorun watch`) stays connected at
   browser level with `Target.setAutoAttach` (`waitForDebuggerOnStart`), so
   each new tab is paused, gets the scripts registered and is then resumed.

Details that needed care:

- **Popups.** The first navigation of a `window.open` tab reuses the popup's
  initial `about:blank` window, and Chrome does not run new-document scripts
  for it. The injector therefore also evaluates the wrapped script on
  main-frame `Page.frameNavigated`; the wrapper refuses to run on
  `about:blank` and keeps a per-document guard, so a script runs exactly once
  per document however many registrations exist.
- **CSP.** User code is embedded in the wrapper as source, not passed to
  `eval`/`new Function`, so it runs on pages with a strict
  Content-Security-Policy.
- **No races with edits.** The injector reports the store fingerprint it has
  applied in a state file; commands that edit the store wait for it. The
  injector decides to exit (nothing enabled) while holding the store lock, so
  "clear, then add" either keeps the old injector or cleanly starts a new one.
- **Single instance** per session via an exclusive file lock.

### HTTP API policy

The API hands out control of a browser that may be logged in to things, so
the defaults are conservative: loopback bind, mandatory bearer token
(generated if not supplied), JSON-only request bodies and no CORS headers
(which together keep arbitrary web pages from calling it), a `Host` check
when auth is disabled, a 10 MiB body limit, and a hard separation between
*browser* parameters and *host* parameters — file paths, the Chrome
executable and extra launch flags are refused unless the operator opts in with
`--allow-local-params`. Scripts sent over HTTP are validated under the same
rule; scripts the operator placed in `--scripts-dir` are trusted.

### Navigation policy

`page open` accepts `http`/`https` (and `about:blank`) by default. `file:`
and others can be enabled with `CLI_ANYTHING_CHROME_ALLOWED_SCHEMES`;
`javascript:`, `chrome:`, `devtools:` and similar are always refused.
`CLI_ANYTHING_CHROME_BLOCK_PRIVATE=1` additionally refuses loopback and
private-network hosts, for deployments where the caller must not reach
internal services through the browser.

## 4. HARNESS.md checklist notes

| Requirement | Status |
|-------------|--------|
| Real software as backend | Chrome does all rendering/JS/capture; found via `find_chrome()` with install instructions when missing |
| Click CLI, `--json`, REPL by default | yes (`ReplSkin`, unmodified copy) |
| Namespace package `cli_anything.chrome` | yes (no `cli_anything/__init__.py`) |
| Session files written with locking | `_locked_save_json` for sessions, auto-run store and injector state |
| `tests/TEST.md` plan + results; `test_core.py`, `test_full_e2e.py` | yes; E2E uses `_resolve_cli` and a real browser, never skipped |
| Output verification | PNG/JPEG/PDF magic bytes, PNG dimensions, a decoded pixel, cookie file contents |
| SKILL.md packaged + root mirror | `cli_anything/chrome/skills/SKILL.md`, `skills/cli-anything-chrome/SKILL.md` |

Not applicable to a browser: project files with undo/redo, timecode
precision, filter translation and render pipelines. The closest equivalents —
persistent state and "export" — are the Chrome profile and
`capture screenshot|pdf`.

## 5. Relationship to the other browser harnesses

| Harness | Backend | Best for |
|---------|---------|----------|
| `browser/` | DOMShell MCP server + Chrome extension | exploring pages as an accessibility-tree "filesystem" |
| `safari/` | `safari-mcp` (macOS) | driving the user's real Safari |
| `chrome/` (this one) | CDP directly | headless servers, unattended scripts, an HTTP API, auto-run user scripts |

## 6. References

- Chrome DevTools Protocol: https://chromedevtools.github.io/devtools-protocol/
- Headless Chrome: https://developer.chrome.com/docs/chromium/headless
