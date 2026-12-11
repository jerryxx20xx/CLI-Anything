---
name: >-
  cli-anything-chrome
description: >-
  Drive a real Chrome/Chromium/Edge from the command line, over HTTP, or with
  unattended scripts. Navigate, click, type, run JavaScript, take screenshots
  and PDFs, manage cookies and tabs, run JSON/YAML automation scripts on a
  schedule, and register user scripts that are injected automatically into
  every matching page. Talks to the browser directly over the Chrome DevTools
  Protocol — no extension, WebDriver or Node.js needed.
---

# cli-anything-chrome

Chrome as an API. One action registry, three ways in:

| Interface | Example |
|-----------|---------|
| CLI | `cli-anything-chrome --json page open https://example.com` |
| Script step | `{"action": "page.open", "url": "https://example.com"}` |
| HTTP | `POST /v1/page/open` with body `{"url": "https://example.com"}` |

Names and parameters are identical everywhere: CLI option `--wait-until` is
`wait_until` in scripts and HTTP bodies.

## Installation

Requires Python 3.10+ and Chrome, Chromium or Edge.

```bash
cd chrome/agent-harness
pip install -e .            # ".[yaml]" adds YAML script support
cli-anything-chrome --version
```

If the browser is not found automatically:
`export CLI_ANYTHING_CHROME_PATH=/path/to/chrome`.

## Core workflow

```bash
cli-anything-chrome browser start                      # headless; stays running between commands
cli-anything-chrome --json page open https://example.com
cli-anything-chrome --json dom query "a"               # what is on the page?
cli-anything-chrome dom click "text=More information" --wait-nav
cli-anything-chrome --json page info
cli-anything-chrome browser stop
```

Rules for agents:

- Put `--json` **before** the subcommand. Success prints a JSON object and
  exits 0; failure prints `{"error": "...", "type": "..."}` and exits 1.
- Start the browser once (`browser start` is idempotent), then issue as many
  commands as needed. State (tabs, cookies, logins) persists between commands
  and, with the default profile, between restarts.
- Running as root or in a container: `--no-sandbox` is added automatically for
  root; otherwise pass `browser start --no-sandbox`.
- Inspect before acting: `dom query SELECTOR` lists matches with tag, text and
  visibility; `page text` gives the visible text; `page html` the DOM.

## Command reference

`cli-anything-chrome script actions` prints every action with its parameters
(`--json` for a machine-readable schema). `<group> <command> --help` shows CLI
options.

### browser

| Command | Purpose |
|---------|---------|
| `browser start [--headed] [--window-size 1280x800] [--url URL] [--temp-profile] [--proxy URL] [--user-agent UA] [--no-sandbox] [--arg --flag]` | launch (idempotent) |
| `browser stop` | stop it (or detach from an attached browser) |
| `browser status` / `browser version` | state, port, tab count / versions |
| `browser connect --port 9222` | attach to a Chrome started with `--remote-debugging-port` |

`-s NAME` (before the subcommand) selects a named session with its own
browser and profile.

### tab

`tab list`, `tab new [URL]`, `tab select TARGET`, `tab close [TARGET]`.
`TARGET` is a tab id, a unique id prefix or an index from `tab list`. Page
commands accept `--tab TARGET` to act on a tab without making it active.

### page

| Command | Purpose |
|---------|---------|
| `page open URL [--wait-until load\|domcontentloaded\|networkidle\|none] [--timeout S]` | navigate; reports `status`, `title`, `url` |
| `page reload` / `page back` / `page forward` | history |
| `page info` | url, title, ready state |
| `page text [--max-chars N] [--output FILE]` | visible text |
| `page html [--max-chars N] [--output FILE]` | live DOM as HTML |
| `page wait [--expression JS] [--url GLOB] [--load-state load]` | wait for a condition |

Long text is cut at 20 000 characters (`"truncated": true`); raise
`--max-chars` or write to `--output`.

### dom

Selectors: CSS (`#id`, `.cls`), `xpath=//…`, or `text=Visible text`
(`text="Exact"` for an exact match).

| Command | Purpose |
|---------|---------|
| `dom query SEL [--limit N]` | list matching elements |
| `dom text SEL` / `dom html SEL [--inner]` / `dom attr SEL NAME` | read |
| `dom wait SEL [--state visible\|attached\|hidden\|detached]` | wait for an element |
| `dom click SEL [--wait-nav] [--count 2] [--button right] [--force]` | real mouse click |
| `dom type SEL TEXT [--enter] [--no-clear] [--delay S]` | replace the field's content (append with `--no-clear`) |
| `dom press KEY [--selector SEL]` | `Enter`, `Tab`, `Escape`, `ArrowDown`, `Control+A`, … |
| `dom select SEL --label TEXT \| --value V \| --index N` | choose a `<select>` option |
| `dom hover SEL`, `dom scroll [--to top\|bottom] [--selector SEL] [--y PX]` | pointer and scrolling |
| `dom upload SEL FILE...` | attach files to `<input type=file>` |

Interaction commands wait up to `--timeout` (30 s) for the element to be
visible and scroll it into view first.

### js

```bash
cli-anything-chrome --json js eval "document.title"
cli-anything-chrome --json js eval "fetch('/api/items').then(r => r.json())"   # promises are awaited
cli-anything-chrome --json js run extract.js --args '{"selector": ".row"}'
cli-anything-chrome --json js run --code "return args.a + args.b" --args '{"a": 1, "b": 2}'
```

`js run` treats the file as the body of an async function with an `args`
parameter; use `return` to produce the result. Values must be
JSON-serialisable.

### capture

```bash
cli-anything-chrome capture screenshot shot.png [--full-page] [--selector "#chart"] [--format jpeg --quality 80]
cli-anything-chrome capture pdf page.pdf [--paper a4] [--landscape] [--page-ranges 1-3]
```

Without an output path the result contains `data_base64`.

### cookie

`cookie list [--all] [--name N]`, `cookie set NAME VALUE [--url U] [--domain D] [--http-only] [--secure] [--expires EPOCH]`,
`cookie delete NAME`, `cookie clear`, `cookie export FILE`, `cookie import FILE`.

Log in once, `cookie export session.json`, and later runs can
`cookie import session.json` instead of repeating the login.

## Automation scripts (unattended runs)

A script is a JSON or YAML file with a list of steps.

```json
{
  "name": "check-order",
  "vars": { "base": "https://shop.example.com", "order": "1234" },
  "defaults": { "timeout": 20 },
  "steps": [
    { "action": "page.open", "url": "${base}/orders/${order}" },
    { "action": "dom.text", "selector": ".status", "save_as": "status" },
    { "action": "assert", "value": "${status}", "equals": "Shipped", "message": "not shipped yet" },
    { "action": "capture.screenshot", "output": "order-${order}.png" }
  ]
}
```

```bash
cli-anything-chrome script example                      # print a starter script
cli-anything-chrome script validate flow.json           # static check; exit 1 lists every problem
cli-anything-chrome --json script run flow.json -v order=5678 --auto-start
```

- Exit code 0 only if the run succeeded. The `--json` report has `ok`,
  per-step `status` / `error` / `error_type` / `duration_ms`, the final
  `vars`, the page `console` and `dialogs`.
- Step options: `id`, `save_as`, `if`, `on_error` (`stop` | `continue` |
  `ignore`), `retry`, `retry_delay`.
- Variables: `${name}`, `${name.field.0}`, `${env:NAME}`, `${script_dir}`;
  set with `vars`, `-v NAME=VALUE`, `--vars-file FILE`, or `save_as`.
- Built-ins: `sleep` (`seconds`), `set` (`name` + `value`, or `vars`), `log`
  (`message`), `assert` (`expression` evaluated in the page, or `value`, with
  `equals` / `not_equals` / `contains` / `matches` / `message`).
- Run options: `--auto-start` (launch a browser if needed), `--stop-after`,
  `--continue-on-error`, `--tab`, `--report FILE`, `--repeat N` (0 = forever)
  with `--every SECONDS`.

Scheduled job:

```bash
cli-anything-chrome script run job.json --auto-start --stop-after --report report.json
cli-anything-chrome --json script run monitor.json --auto-start --repeat 0 --every 300   # one JSON line per run
```

## Auto-run user scripts

JavaScript that is injected automatically into every matching page load, for
any navigation (commands, link clicks, redirects, popups).

```bash
cli-anything-chrome autorun add tweak.js --match "https://*.example.com/*" --run-at start
cli-anything-chrome autorun add --name mark --code "document.documentElement.dataset.auto = '1'"
cli-anything-chrome --json autorun list
cli-anything-chrome autorun disable mark      # enable | remove | show | clear
```

- `--match` / `--exclude`: URL globs (`*` = anything), repeatable. Patterns
  match the whole URL, so include the scheme: `https://example.com/*`.
- `--run-at start` (before page scripts), `end` (DOM ready, default), `idle`
  (after load). `--all-frames` includes iframes.
- Scripts persist per session, run once per document, and take effect from
  the next page load after the command returns.
- A script with a syntax error is rejected when added.

## HTTP API

```bash
export CLI_ANYTHING_CHROME_TOKEN=<long random string>
cli-anything-chrome serve --port 8787 --auto-start
```

```bash
curl -s -H "Authorization: Bearer $CLI_ANYTHING_CHROME_TOKEN" -H "Content-Type: application/json" \
     -d '{"url": "https://example.com"}' http://127.0.0.1:8787/v1/page/open
# {"ok": true, "result": {"url": "https://example.com/", "title": "Example Domain", "status": 200, ...}}
```

| Route | Purpose |
|-------|---------|
| `GET /health` | liveness, no token |
| `GET /v1/actions` | all actions and parameters |
| `POST /v1/<group>/<command>` | run an action (JSON body) |
| `GET /v1/<group>/<command>?param=…` | read-only actions only |
| `POST /v1/script/run` | `{"steps": [...], "vars": {...}}` |
| `GET /v1/scripts`, `POST /v1/scripts/<name>/run` | scripts from `--scripts-dir` |

- Errors: `{"ok": false, "error": {"type", "message"}}` with status 400
  (`invalid_request`, `invalid_script`), 401, 403 (`forbidden`), 404
  (`not_found`, `element_not_found`), 405, 409 (`browser_not_running`), 422
  (`javascript_error`), 502, 504 (`timeout`).
- Send `Accept: image/png` (or `application/pdf`) to a capture route to get
  the raw file instead of base64.
- File paths and launch settings (`output`, `file`, `profile`, `chrome_path`,
  `arg`) are refused over HTTP unless the server runs with
  `--allow-local-params`.
- The server binds to `127.0.0.1` and always requires the token unless
  started with `--no-auth` (loopback only).

## Error types

`invalid_request`, `invalid_script`, `forbidden`, `browser_not_running`,
`dependency_error` (no Chrome found), `timeout`, `element_not_found`,
`javascript_error`, `navigation_error`, `browser_error`, `runtime_error`.

Typical recoveries:

| Type | What to do |
|------|------------|
| `browser_not_running` | `browser start` (or `--auto-start`) |
| `timeout` on a selector | `dom query` to see what is there; wait for the right state with `dom wait`; raise `--timeout` |
| `element_not_found` | the selector matches nothing right now — check `page info` / `dom query` |
| `navigation_error` | the URL could not be loaded (DNS, refused, TLS); the message carries Chrome's `net::ERR_…` code |
| `invalid_request` on a URL | only `http`/`https` are allowed by default (`CLI_ANYTHING_CHROME_ALLOWED_SCHEMES`) |

## Environment variables

| Variable | Purpose |
|----------|---------|
| `CLI_ANYTHING_CHROME_PATH` | browser executable |
| `CLI_ANYTHING_CHROME_SESSION` | default session name |
| `CLI_ANYTHING_CHROME_HOME` | state directory (default `~/.cli-anything-chrome`) |
| `CLI_ANYTHING_CHROME_TOKEN` | API token for `serve` |
| `CLI_ANYTHING_CHROME_NO_SANDBOX` | `1` to add `--no-sandbox` |
| `CLI_ANYTHING_CHROME_ALLOWED_SCHEMES` | URL schemes for navigation (default `http,https`) |
| `CLI_ANYTHING_CHROME_BLOCK_PRIVATE` | `1` to refuse localhost / private-network URLs |
| `CLI_ANYTHING_CHROME_DIALOG` | `accept` (default) or `dismiss` JavaScript dialogs |

## Notes and limits

- JavaScript dialogs (`alert`, `confirm`, `prompt`) are answered automatically
  and listed under `dialogs` in the command result.
- `dom` commands target the top document; use `js eval` to reach into
  same-origin iframes.
- The HTTP server handles one request at a time.
- The browser profile holds real cookies and logins: anyone who can run this
  CLI or reach the API with the token can act as the logged-in user.
