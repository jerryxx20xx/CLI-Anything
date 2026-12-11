# cli-anything-chrome

**English** | [简体中文](README_CN.md)

Turn a real Chrome (or Chromium / Edge) into an API:

- a **CLI** with `--json` output and an interactive REPL,
- an **HTTP API** exposing the same commands (`cli-anything-chrome serve`),
- a **script runner** for unattended, repeatable automation (JSON/YAML step lists),
- **auto-run user scripts** — JavaScript injected automatically into every
  matching page load, Tampermonkey-style.

It talks to the browser directly over the Chrome DevTools Protocol. No browser
extension, no WebDriver, no Node.js, no MCP server: the only requirements are
Python 3.10+ and a Chrome-family browser.

```
cli-anything-chrome ─┬─ CLI commands ──┐
                     ├─ HTTP API ──────┼─► one action registry ─► CDP (WebSocket) ─► Chrome
                     └─ script runner ─┘
```

Every capability is defined once and is reachable three ways with the same
name and parameters:

| CLI | Script step | HTTP |
|-----|-------------|------|
| `page open URL --wait-until load` | `{"action": "page.open", "url": "...", "wait_until": "load"}` | `POST /v1/page/open` `{"url": "...", "wait_until": "load"}` |

## Installation

### Prerequisites

1. **Chrome, Chromium or Edge** (any recent version).
   - Debian/Ubuntu: `sudo apt install chromium` (or `google-chrome-stable`)
   - macOS: `brew install --cask google-chrome`
   - Windows: `winget install Google.Chrome`
2. **Python 3.10+**

### Install

```bash
cd chrome/agent-harness
pip install -e .            # add ".[yaml]" to write scripts in YAML
cli-anything-chrome --version
```

The browser is found automatically (`google-chrome`, `chromium`, `msedge`, the
usual install locations). To pick one explicitly:

```bash
export CLI_ANYTHING_CHROME_PATH=/usr/bin/chromium
```

## Quick start

```bash
cli-anything-chrome browser start                 # headless by default; --headed shows a window
cli-anything-chrome page open https://example.com
cli-anything-chrome dom text h1                   # -> Example Domain
cli-anything-chrome js eval "document.links.length"
cli-anything-chrome capture screenshot page.png --full-page
cli-anything-chrome browser stop
```

The browser keeps running between commands, so each command is a fast,
independent process. Add `--json` (before the subcommand) for machine-readable
output:

```bash
$ cli-anything-chrome --json page open https://example.com
{
  "tab": "5E60A57FB7FCFC303B442B1EA4951269",
  "url": "https://example.com/",
  "title": "Example Domain",
  "ready_state": "complete",
  "status": 200,
  "duration_ms": 412
}
```

Errors exit with code 1 and, in `--json` mode, print
`{"error": "...", "type": "..."}` (see [Error types](#error-types)).

Running `cli-anything-chrome` with no subcommand opens the REPL.

## Commands

| Group | Commands |
|-------|----------|
| `browser` | `start` `stop` `status` `version` `connect` |
| `tab` | `list` `new` `select` `close` |
| `page` | `open` `reload` `back` `forward` `info` `text` `html` `wait` |
| `dom` | `query` `text` `html` `attr` `wait` `click` `hover` `type` `press` `select` `scroll` `upload` |
| `js` | `eval` `run` |
| `capture` | `screenshot` `pdf` |
| `cookie` | `list` `set` `delete` `clear` `export` `import` |
| `autorun` | `add` `list` `show` `enable` `disable` `remove` `clear` `watch` |
| `script` | `run` `validate` `actions` `example` |
| `serve` | start the HTTP API |

`cli-anything-chrome <group> <command> --help` documents every option;
`cli-anything-chrome script actions` prints the whole registry.

### Selectors

Anywhere a selector is accepted:

| Form | Meaning |
|------|---------|
| `#id`, `.class`, `form input[name=q]` | CSS |
| `xpath=//button[2]` | XPath |
| `text=Sign in` | innermost element whose text contains this, ignoring case (`text="Sign in"` for an exact match) |

Interaction commands wait (default 30 s, `--timeout`) for the element to be
visible, scroll it into view and then use real mouse/keyboard events.

### Tabs

Commands act on the *active tab* (`tab select` changes it; `tab new` makes the
new tab active). Any page command can address another tab without switching:
`--tab <id | unique id prefix | index>`.

### Sessions

A session is a named browser with its own persistent profile (cookies and
logins survive restarts):

```bash
cli-anything-chrome -s work browser start
cli-anything-chrome -s work page open https://intranet.example.com
cli-anything-chrome -s scratch browser start --temp-profile   # profile deleted on stop
```

To drive a Chrome you started yourself (for example your normal, logged-in
window):

```bash
google-chrome --remote-debugging-port=9222 --user-data-dir=/path/to/a/profile
cli-anything-chrome browser connect --port 9222
```

`browser stop` on an attached session only detaches; it never closes a browser
this tool did not start.

## Running JavaScript

```bash
# an expression (promises are awaited)
cli-anything-chrome js eval "fetch('/api/me').then(r => r.json())"

# a file: the content is the body of an async function receiving `args`
cat > collect.js <<'EOF'
const rows = [...document.querySelectorAll(args.selector)];
return rows.map(r => r.textContent.trim());
EOF
cli-anything-chrome --json js run collect.js --args '{"selector": "table tr"}'
```

## Automation scripts

A script is a JSON (or YAML) list of steps. Each step is one action plus its
parameters.

```json
{
  "name": "search",
  "vars": { "base": "https://example.com", "word": "chrome" },
  "defaults": { "timeout": 20 },
  "steps": [
    { "action": "page.open", "url": "${base}/search" },
    { "action": "dom.type", "selector": "input[name=q]", "text": "${word}", "enter": true },
    { "action": "dom.wait", "selector": ".result" },
    { "action": "dom.text", "selector": ".result", "save_as": "first" },
    { "action": "assert", "value": "${first}", "contains": "${word}" },
    { "action": "capture.screenshot", "output": "${word}.png", "full_page": true }
  ]
}
```

```bash
cli-anything-chrome script example > flow.json      # a starter script
cli-anything-chrome script validate flow.json       # check without running
cli-anything-chrome script run flow.json -v word=firefox
```

```
▶ search
  ✓  1. page.open (318 ms)
  ✓  2. dom.type (41 ms)
  ...
OK: 6/6 steps ok, 0 failed, 0 ignored, 0 skipped in 911 ms
```

The exit code is 0 only when the run succeeded; `--json` prints the full
report (per-step status, timings, saved variables, the page's console output
and any dialogs).

### Step options

| Key | Meaning |
|-----|---------|
| `action` | `<group>.<command>` or a built-in (`sleep`, `set`, `assert`, `log`) |
| `id` | label shown in output and reports |
| `save_as` | store the step's result in a variable |
| `if` | run the step only when this value is truthy (empty, `0`, `false`, `no`, `off`, `null`, `none` are falsy) |
| `on_error` | `stop` (default) · `continue` (keep going, run still fails) · `ignore` (failure does not fail the run) |
| `retry`, `retry_delay` | retry a failing step N more times, waiting between attempts |

`defaults` at the top of the script sets `timeout`, `on_error`, `retry` and
`retry_delay` for every step.

### Variables

- `${name}` — from `vars`, `--var NAME=VALUE`, `--vars-file` or an earlier `save_as`.
- `${name.field.0}` — reach into saved objects and lists.
- `${env:NAME}` — an environment variable (keep secrets out of script files).
- `${script_dir}` — the directory of the script file.

A value that is exactly one reference keeps its type (`"${count}"` stays a
number). `save_as` stores the action's main value where there is an obvious
one (`dom.text` → the text, `js.eval` → the value) and the whole result
otherwise.

### Built-in steps

```json
{ "action": "sleep", "seconds": 1.5 }
{ "action": "set", "name": "page", "value": 2 }
{ "action": "log", "message": "found ${count} rows" }
{ "action": "assert", "expression": "document.querySelectorAll('.row').length > 0" }
{ "action": "assert", "value": "${title}", "matches": "^Order #\\d+$", "message": "wrong page" }
```

`assert` checks either a JavaScript `expression` evaluated in the page or a
`value`, with optional `equals`, `not_equals`, `contains`, `matches`.

### Unattended and scheduled runs

```bash
# start a browser if needed, run, stop it again, keep a report
cli-anything-chrome script run job.json --auto-start --stop-after --report out/report.json

# every 5 minutes until interrupted; one JSON report per line
cli-anything-chrome --json script run monitor.json --auto-start --repeat 0 --every 300
```

For cron or systemd, call the first form; its exit code tells the scheduler
whether the run succeeded.

```cron
*/15 * * * * CLI_ANYTHING_CHROME_PATH=/usr/bin/chromium /usr/local/bin/cli-anything-chrome script run /opt/jobs/check.json --auto-start --stop-after --report /var/log/check.json
```

## Auto-run user scripts

Register JavaScript once; it then runs on every matching page load — whether
the page was opened by a command, by clicking a link, by a redirect or in a
popup.

```bash
cli-anything-chrome autorun add hide-overlays.js --match "https://*.example.com/*"
cli-anything-chrome autorun add --name tag --code "document.documentElement.dataset.bot = '1'"
cli-anything-chrome autorun list
cli-anything-chrome autorun disable tag
cli-anything-chrome autorun remove hide-overlays
```

| Option | Meaning |
|--------|---------|
| `--match GLOB` | URL pattern, `*` matches anything (repeatable; default: every URL) |
| `--exclude GLOB` | URLs to skip (repeatable) |
| `--run-at start\|end\|idle` | `start` = before any page script · `end` = DOM ready (default) · `idle` = after `load` |
| `--all-frames` | also run inside iframes |
| `--name`, `--replace`, `--disabled` | naming, overwriting, adding without enabling |

Details worth knowing:

- Scripts are stored per session and survive browser restarts.
- A script runs **once per document** and is checked for syntax errors when
  it is added.
- Edits (`add`, `disable`, `remove`, …) are live as soon as the command
  returns; they apply to the next page load, not to pages already open.
- Scripts are embedded in the page as code, not `eval`-ed, so they also work
  on sites with a strict Content-Security-Policy. An exception thrown by a
  script is logged to the page console and does not affect the page.
- A small background process (`autorun watch`) keeps scripts registered in
  every tab. It starts on demand and exits with the browser; its log is
  `~/.cli-anything-chrome/logs/<session>.autorun.log`.

## HTTP API

```bash
export CLI_ANYTHING_CHROME_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
cli-anything-chrome serve --auto-start            # http://127.0.0.1:8787
```

```bash
AUTH="Authorization: Bearer $CLI_ANYTHING_CHROME_TOKEN"

curl -s -H "$AUTH" -H 'Content-Type: application/json' \
     -d '{"url": "https://example.com"}' http://127.0.0.1:8787/v1/page/open

curl -s -H "$AUTH" 'http://127.0.0.1:8787/v1/dom/text?selector=h1'

curl -s -H "$AUTH" -H 'Content-Type: application/json' -H 'Accept: image/png' \
     -d '{"full_page": true}' http://127.0.0.1:8787/v1/capture/screenshot -o page.png
```

| Route | Purpose |
|-------|---------|
| `GET /health` | liveness (no token needed) |
| `GET /v1/actions` | every action with its parameters — the API's own documentation |
| `POST /v1/<group>/<command>` | run an action; JSON body = parameters |
| `GET /v1/<group>/<command>?…` | same, for read-only actions (`page/info`, `dom/text`, `tab/list`, …) |
| `POST /v1/script/run` | run a script sent in the body: `{"steps": [...], "vars": {...}}` |
| `GET /v1/scripts` | scripts in `--scripts-dir` |
| `POST /v1/scripts/<name>/run` | run a stored script: `{"vars": {...}}` |

Responses are `{"ok": true, "result": ...}` or
`{"ok": false, "error": {"type": "...", "message": "..."}}`. A script run
answers `200` with `"ok": false` and the report when a step failed.

`examples/api_client.py` is a ready-to-copy client using only the standard
library.

### Error types

| `type` | HTTP | Meaning |
|--------|------|---------|
| `invalid_request` | 400 | bad parameter, blocked URL scheme, unknown tab |
| `invalid_script` | 400 | script failed validation |
| `unauthorized` | 401 | missing or wrong token |
| `forbidden` | 403 | parameter that touches the host machine (see below) |
| `not_found` / `element_not_found` | 404 | unknown route / selector matched nothing |
| `method_not_allowed` | 405 | e.g. `GET` on an action that changes state |
| `browser_not_running` | 409 | start one: `POST /v1/browser/start` or `serve --auto-start` |
| `javascript_error` | 422 | the page's JavaScript threw |
| `navigation_error`, `browser_error` | 502 | the URL could not be loaded / Chrome dropped the connection |
| `dependency_error` | 503 | no Chrome executable found |
| `timeout` | 504 | a wait ran out of time |

The CLI reports the same `type` values in `--json` mode.

### Security model of the API

The API controls a browser, including whatever that browser is logged in to.
Treat the token like a password.

- Listens on `127.0.0.1` unless `--host` says otherwise.
- A bearer token is always required (also accepted as `X-API-Key`). If none is
  configured, a random one is generated and printed at startup. `--no-auth` is
  accepted only for loopback binds, and requests must then carry a loopback
  `Host` header.
- Request bodies must be `Content-Type: application/json`, and no CORS headers
  are ever sent, so a web page open in some browser cannot call the API.
- Parameters that reach the host's filesystem or launch configuration
  (`output`, `file`, `profile`, `chrome_path`, extra Chrome flags) are refused
  with `403` unless the server was started with `--allow-local-params`.
  Without it, captures come back as base64 (or raw bytes via `Accept`).
- Scripts in `--scripts-dir` are placed there by the operator and may use
  those parameters; scripts sent in a request body may not.
- To expose the API beyond the local machine, put it behind a TLS-terminating
  reverse proxy; it speaks plain HTTP.

## Environment variables

| Variable | Purpose | Default |
|----------|---------|---------|
| `CLI_ANYTHING_CHROME_PATH` | browser executable (`CHROME_PATH`, `CHROME_BIN` also honoured) | auto-detect |
| `CLI_ANYTHING_CHROME_SESSION` | default session name | `default` |
| `CLI_ANYTHING_CHROME_HOME` | state directory (sessions, profiles, scripts, logs) | `~/.cli-anything-chrome` |
| `CLI_ANYTHING_CHROME_TOKEN` | token for `serve` | random per start |
| `CLI_ANYTHING_CHROME_NO_SANDBOX` | `1` adds `--no-sandbox` (automatic when running as root) | unset |
| `CLI_ANYTHING_CHROME_ALLOWED_SCHEMES` | URL schemes `page open` accepts | `http,https` |
| `CLI_ANYTHING_CHROME_BLOCK_PRIVATE` | `1` refuses localhost / private-network URLs | unset |
| `CLI_ANYTHING_CHROME_DIALOG` | `accept` or `dismiss` for alert/confirm/prompt | `accept` |
| `CLI_ANYTHING_CHROME_NO_INJECTOR` | `1` never starts the background auto-run process | unset |

## Troubleshooting

**"Chrome/Chromium was not found"** — install a browser or set
`CLI_ANYTHING_CHROME_PATH`.

**"Chrome exited during startup (exit code N)"** — in containers and as root
Chrome needs `--no-sandbox` (added automatically for root; otherwise pass
`browser start --no-sandbox`). The message includes the tail of Chrome's log;
the full log is `~/.cli-anything-chrome/logs/<session>.log`.

**"Chrome exited right after launch (exit code 0) … already using this profile
directory"** — Chrome allows one browser per profile directory. For a
session's own profile this is handled automatically: `browser start`
re-attaches to a browser that is already serving the profile (the result has
`"adopted": true`) and replaces one it can no longer reach. You only see this
message for a directory you chose with `--profile` — close the browser that
uses it (your everyday Chrome, for example) or pick another directory.

**"Browser is not running for session …"** — run `browser start`, or use
`script run --auto-start` / `serve --auto-start`.

**A click or type times out** — the selector did not become visible. Check
with `dom query "<selector>"`; for elements that are present but hidden use
`dom click --force`.

**An auto-run script does not run** — check `autorun list` (enabled? pattern
matches the full URL including `https://`?), remember it applies from the next
page load, and look at `logs/<session>.autorun.log`.

## Limitations

- One command at a time per tab: the HTTP server serialises requests.
- `dom` commands see the top document only; there is no per-frame targeting.
  Reach into a same-origin iframe with `js eval`
  (`document.querySelector('iframe').contentDocument…`), or cover iframes
  with an auto-run script and `--all-frames`.
- File downloads triggered by a page are left to Chrome's defaults.
- Developed and tested on Linux with Chromium; macOS and Windows code paths
  exist but have not been run on those systems yet (see `tests/TEST.md`).
- On Windows, session files are written without file locking, so avoid
  running two commands against the same session at the same instant. When
  output is captured or redirected under a legacy code page, `--json` output
  escapes characters the code page cannot hold as `\uXXXX` (still valid JSON)
  and progress marks fall back to ASCII.

## Tests

```bash
pip install -e ".[dev]"
python -m pytest cli_anything/chrome/tests/test_core.py -v        # no browser needed
CLI_ANYTHING_FORCE_INSTALLED=1 python -m pytest cli_anything/chrome/tests/ -v -s
```

See [`tests/TEST.md`](tests/TEST.md) for the plan and the latest results.
