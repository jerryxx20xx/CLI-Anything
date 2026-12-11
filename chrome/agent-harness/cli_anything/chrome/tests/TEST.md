# TEST.md — Test Plan & Results

Two parts, as required by
[`cli-anything-plugin/HARNESS.md`](../../../../../cli-anything-plugin/HARNESS.md):
**Part 1** is the plan (what is tested and why), **Part 2** is the pasted
pytest output of the last full run.

---

## Part 1 — Test Plan

### Test inventory

| File | Tests | Needs Chrome | What it covers |
|------|-------|--------------|----------------|
| `test_core.py` | 319 | no | Validation, registry, script engine, HTTP routing/security, CDP client against a fake WebSocket, session and auto-run stores, CLI surface |
| `test_full_e2e.py` | 89 | **yes** | The installed `cli-anything-chrome` command driving a real Chrome against a website served by the test process: CLI, script runner, auto-run injector, HTTP API |

Chrome is a hard dependency for the E2E file. When no browser can be found
the `chrome` fixture **fails** with install instructions — tests are not
skipped. Set `CLI_ANYTHING_CHROME_PATH` to choose the binary.

The E2E tests never touch the user's own sessions or profiles: every run uses
a private `CLI_ANYTHING_CHROME_HOME` under pytest's temp directory, and the
only pages loaded are served from `127.0.0.1` by the test process itself (no
internet access needed).

### Unit test plan (`test_core.py`)

| Area | Class | Focus |
|------|-------|-------|
| URL policy | `TestUrlValidation` | allowed/blocked schemes, `javascript:` can never be enabled, opt-in `file:`, private-network blocking, session-name validation (path traversal) |
| Launch arguments | `TestBackendArgs`, `TestFindChrome` | headless/headed, window size, proxy, sandbox rules (root, env), refusal of `--remote-debugging-*` / `--user-data-dir` overrides, executable discovery order and error messages |
| Processes | `TestProcessHelpers` | liveness incl. zombies, terminate, detached spawn + log, unreachable endpoint errors |
| Profile in use | `TestProfileInUse` | finding the processes that hold a profile (exact directory, never a sibling), the Windows process query, re-attaching through `DevToolsActivePort`, exit code 0 → `ProfileInUse` without waiting for the full timeout, following a hand-over, crash exit codes with the log tail, leftovers are only killed for the session's own profile |
| CDP client | `TestCDPConnection` | request/response matching, event buffering, `send_nowait`, protocol errors, timeouts, lost connection, no `Origin` header is sent |
| Input | `TestKeysAndJs` | key names, shortcuts (`Control+A` → key `a`, no text), `+` key, JSON-safe embedding of selector arguments |
| Sessions | `TestSession` | round-trip, isolation, merge on concurrent update, `0600` files, corrupt-file tolerance |
| Auto-run | `TestAutorunPatterns`, `TestAutorunStore`, `TestBuildInjection`, `TestInjectorHandOver` | glob matching and anchoring, `about:blank` never matches, add/replace/enable/remove, fingerprint, wrapper has no `eval` (CSP-safe), cross-process store lock, single-instance lock, exit hand-over protocol |
| Actions | `TestActionRegistry` | every action is well-formed and its declared params equal its function signature, type coercion, unknown/missing params, `local` params can be forbidden, tab matching |
| Scripts | `TestScriptValidation`, `TestSubstitution`, `TestScriptRunner`, `TestLoadScript` | every validation message, `${var.path}` / `${env:X}` substitution with type preservation, stop/continue/ignore, retry, `if`, default timeout injection, `assert` operators, report shape, untrusted scripts cannot use `local` params, JSON/YAML loading |
| HTTP API | `TestApiRouting`, `TestApiServer` | token on every route but `/health`, 400/401/403/404/405/409/413/415 paths, GET only for read-only actions, JSON-only bodies, stored-script lookup confined to its directory, raw image via `Accept`, no CORS headers, Host check with `--no-auth`, refusal of `--no-auth` on a public bind |
| CLI | `TestCli` | help/version, one command per action, flag shapes, JSON errors with exit code 1, session from env/flag, auto-run lifecycle, `script run/validate/example/actions`, `--repeat` output |
| Output encoding | `TestOutputEncoding` | output captured under legacy Windows code pages (`cp874`, `cp936`, `cp1252`, `ascii`): `--json` falls back to `\uXXXX` escapes and stays loss-free, human output switches to ASCII marks, UTF-8 output is unchanged |

### E2E test plan (`test_full_e2e.py`)

Every test goes through a subprocess of the installed command
(`_resolve_cli("cli-anything-chrome")`; `CLI_ANYTHING_FORCE_INSTALLED=1`
forbids the `python -m` fallback).

| Class | Verifies |
|-------|----------|
| `TestCLISubprocess` | `--help`, clean errors without a browser, REPL driven through stdin |
| `TestBrowserLifecycle` | status/version, idempotent `start`, window size is applied, a second session is isolated, `connect` attaches to a foreign browser and `stop` then only detaches, temp profile is deleted, `start` re-attaches to a browser the session lost track of (same port, same page, no second browser) and replaces a leftover whose port is unknown, `stop` leaves no process on the profile |
| `TestNavigation` | HTTP status reporting (200/404), redirects, back/forward/reload, `--wait-until` modes and timeout, connection-refused error, blocked schemes leave the page untouched, page text/HTML/`--output`, `page wait` on expression and URL glob |
| `TestDom` | query, CSS/`xpath=`/`text=` selectors, real-mouse click (counts, navigation, off-screen targets, hidden targets + `--force`), `dom wait` for all four states, hover, type (replace/append, Enter, Unicode), select, key presses and shortcuts, scroll, file upload |
| `TestJavaScript` | value types, promises awaited, JS error messages surface, an endless script times out without wedging the tab, `js run` files with `args`, dialogs auto-accepted/dismissed and reported |
| `TestTabs` | new/select/close, addressing a tab by id, prefix and index without switching, popups opened by the page |
| `TestCapture` | PNG dimensions (viewport, full page, element), JPEG, base64 mode, **pixel check** (a red page yields red pixels), PDF magic/`%%EOF` |
| `TestCookies` | cookie reaches the server, `httpOnly` hidden from page JS, delete/export/clear/import, cookies survive a browser restart (persistent profile) |
| `TestAutorun` | runs on every matching navigation and once per document; runs with **no CLI involved** (link clicks, history); runs in popups and CLI-created tabs; match/exclude; `--run-at start` precedes page scripts; `idle` ordering; frames; strict-CSP pages; a throwing script breaks nothing; syntax errors rejected on add; disable/enable/remove/replace take effect immediately; injector lifecycle and restart |
| `TestScripts` | a 12-step flow with variables, `save_as`, asserts, screenshot and an ignored failure; YAML; failure → exit code 1 and skipped steps; retry; console + dialog capture; `${script_dir}`; auto-run registered from a script; unattended `--auto-start --stop-after --report`; `--repeat/--every` timing |
| `TestHttpApi` | auth, browse/read/interact over HTTP, error types and statuses, host access refused (`output`, `file`, `chrome_path`, extra flags), raw PNG/PDF responses, tabs, inline and stored scripts, auto-run via API, 12 concurrent requests |
| `TestApiWithoutBrowser` | `409 browser_not_running`, then `--auto-start` |

### Output verification

Outputs are checked for content, not just existence: PNG magic bytes and IHDR
dimensions, a decoded pixel value, JPEG and PDF magic bytes plus the PDF
trailer, exported cookie file contents and permissions, and script reports
round-tripped through JSON.

### Realistic workflow scenarios

- **Form automation** — open, navigate by click, type, pick an option, submit,
  read the result, assert, screenshot (`TestScripts.test_full_flow_json`).
- **Unattended job** — a script that starts its own browser, writes a report
  and stops the browser again (`test_unattended_run_starts_and_stops_its_own_browser`).
- **Monitoring** — the same script repeated on an interval
  (`test_repeat_runs_on_a_schedule`).
- **Userscript deployment** — register a script, restart the browser, browse
  by clicking: the script is still applied (`test_scripts_survive_a_browser_restart`).
- **Remote control** — another process drives the browser purely over HTTP
  (`TestHttpApi`).

### How to run

```bash
cd chrome/agent-harness
pip install -e ".[dev]"

# fast, no browser
python -m pytest cli_anything/chrome/tests/test_core.py -v

# everything, against the installed command and a real Chrome
CLI_ANYTHING_FORCE_INSTALLED=1 python -m pytest cli_anything/chrome/tests/ -v -s
```

---

## Part 2 — Test Results

Last full run: 2026-12-11, Linux x86_64, Python 3.11.2, pytest 9.2.0,
**Chromium 158.0.8127.0** (headless), with `CLI_ANYTHING_FORCE_INSTALLED=1`
(the installed `cli-anything-chrome` entry point, no module fallback).

**408 passed, 0 failed, 0 skipped in 87 s** — 319 unit tests (about 8 s) and
89 E2E tests against the real browser. The E2E file was also run three times
in a row (87 passed each time, before the two profile tests were added) to check for timing flakiness.

```
$ CLI_ANYTHING_FORCE_INSTALLED=1 python -m pytest cli_anything/chrome/tests/ -v --tb=short
============================= test session starts ==============================
platform linux -- Python 3.11.2, pytest-9.2.0, pluggy-1.7.0 -- python
rootdir: <repo>/chrome/agent-harness
collecting ... collected 408 items

cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_allowed[https://example.com] PASSED [  0%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_allowed[http://example.com/a?b=c#d] PASSED [  0%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_allowed[about:blank] PASSED [  0%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_allowed[http://127.0.0.1:8080/] PASSED [  0%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_allowed[  https://example.com  ] PASSED [  1%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_rejected[javascript:alert(1)-Blocked URL scheme: javascript] PASSED [  1%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_rejected[JavaScript:alert(1)-Blocked URL scheme: javascript] PASSED [  1%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_rejected[chrome://settings-Blocked URL scheme: chrome] PASSED [  1%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_rejected[devtools://devtools/bundled/inspector.html-Blocked URL scheme] PASSED [  2%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_rejected[file:///etc/passwd-not allowed] PASSED [  2%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_rejected[data:text/html,<h1>x</h1>-not allowed] PASSED [  2%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_rejected[ftp://example.com-not allowed] PASSED [  2%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_rejected[example.com-no scheme] PASSED [  3%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_rejected[-non-empty] PASSED [  3%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_rejected[http://-no host] PASSED [  3%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_rejected[https://exa\nmple.com-control characters] PASSED [  3%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_non_string_rejected PASSED [  4%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_file_scheme_opt_in PASSED [  4%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_javascript_never_allowed_even_when_listed PASSED [  4%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_private_networks_blocked_on_request[http://localhost/] PASSED [  4%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_private_networks_blocked_on_request[http://127.0.0.1/] PASSED [  5%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_private_networks_blocked_on_request[http://10.1.2.3/] PASSED [  5%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_private_networks_blocked_on_request[http://192.168.1.1/] PASSED [  5%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_private_networks_blocked_on_request[http://172.16.0.9/] PASSED [  5%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_private_networks_blocked_on_request[http://169.254.169.254/latest/meta-data] PASSED [  6%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_private_networks_blocked_on_request[http://[::1]/] PASSED [  6%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_private_networks_blocked_on_request[http://0.0.0.0/] PASSED [  6%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_private_networks_blocked_on_request[http://app.localhost/] PASSED [  6%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_public_host_allowed_with_private_blocking PASSED [  7%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_valid_names[default] PASSED [  7%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_valid_names[work-1] PASSED [  7%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_valid_names[a.b_c] PASSED [  7%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_valid_names[XXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX] PASSED [  8%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_invalid_names[] PASSED [  8%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_invalid_names[../x] PASSED [  8%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_invalid_names[a/b] PASSED [  8%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_invalid_names[a b] PASSED [  9%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_invalid_names[.hidden] PASSED [  9%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_invalid_names[XXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX] PASSED [  9%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_invalid_names[a..b] PASSED [  9%]
cli_anything/chrome/tests/test_core.py::TestUrlValidation::test_invalid_names[None] PASSED [ 10%]
cli_anything/chrome/tests/test_core.py::TestBackendArgs::test_defaults_are_headless_with_managed_flags PASSED [ 10%]
cli_anything/chrome/tests/test_core.py::TestBackendArgs::test_headed_window_size_user_agent_proxy_url PASSED [ 10%]
cli_anything/chrome/tests/test_core.py::TestBackendArgs::test_no_sandbox_explicit_and_env PASSED [ 10%]
cli_anything/chrome/tests/test_core.py::TestBackendArgs::test_root_implies_no_sandbox PASSED [ 11%]
cli_anything/chrome/tests/test_core.py::TestBackendArgs::test_extra_args_validated PASSED [ 11%]
cli_anything/chrome/tests/test_core.py::TestBackendArgs::test_parse_window_size[1280x800-expected0] PASSED [ 11%]
cli_anything/chrome/tests/test_core.py::TestBackendArgs::test_parse_window_size[1920,1080-expected1] PASSED [ 11%]
cli_anything/chrome/tests/test_core.py::TestBackendArgs::test_parse_window_size[800X600-expected2] PASSED [ 12%]
cli_anything/chrome/tests/test_core.py::TestBackendArgs::test_parse_window_size[None-None] PASSED [ 12%]
cli_anything/chrome/tests/test_core.py::TestBackendArgs::test_parse_window_size_invalid[big] PASSED [ 12%]
cli_anything/chrome/tests/test_core.py::TestBackendArgs::test_parse_window_size_invalid[100] PASSED [ 12%]
cli_anything/chrome/tests/test_core.py::TestBackendArgs::test_parse_window_size_invalid[10x10] PASSED [ 12%]
cli_anything/chrome/tests/test_core.py::TestBackendArgs::test_parse_window_size_invalid[1280x800x2] PASSED [ 13%]
cli_anything/chrome/tests/test_core.py::TestBackendArgs::test_parse_window_size_invalid[99999x100] PASSED [ 13%]
cli_anything/chrome/tests/test_core.py::TestBackendArgs::test_ws_urls PASSED [ 13%]
cli_anything/chrome/tests/test_core.py::TestFindChrome::test_explicit_path PASSED [ 13%]
cli_anything/chrome/tests/test_core.py::TestFindChrome::test_explicit_missing PASSED [ 14%]
cli_anything/chrome/tests/test_core.py::TestFindChrome::test_env_var_wins PASSED [ 14%]
cli_anything/chrome/tests/test_core.py::TestFindChrome::test_env_var_pointing_nowhere_is_an_error PASSED [ 14%]
cli_anything/chrome/tests/test_core.py::TestFindChrome::test_install_hint_when_nothing_found PASSED [ 14%]
cli_anything/chrome/tests/test_core.py::TestFindChrome::test_path_lookup PASSED [ 15%]
cli_anything/chrome/tests/test_core.py::TestProcessHelpers::test_pid_alive_for_self_and_garbage PASSED [ 15%]
cli_anything/chrome/tests/test_core.py::TestProcessHelpers::test_exited_child_is_not_alive PASSED [ 15%]
cli_anything/chrome/tests/test_core.py::TestProcessHelpers::test_zombie_child_is_reaped PASSED [ 15%]
cli_anything/chrome/tests/test_core.py::TestProcessHelpers::test_terminate_pid PASSED [ 16%]
cli_anything/chrome/tests/test_core.py::TestProcessHelpers::test_spawn_detached_writes_log PASSED [ 16%]
cli_anything/chrome/tests/test_core.py::TestProcessHelpers::test_unreachable_endpoint PASSED [ 16%]
cli_anything/chrome/tests/test_core.py::TestProfileInUse::test_profile_processes_matches_the_exact_directory PASSED [ 16%]
cli_anything/chrome/tests/test_core.py::TestProfileInUse::test_profile_processes_survives_an_unreadable_process_table PASSED [ 17%]
cli_anything/chrome/tests/test_core.py::TestProfileInUse::test_windows_process_query PASSED [ 17%]
cli_anything/chrome/tests/test_core.py::TestProfileInUse::test_adopt_running_needs_a_live_endpoint PASSED [ 17%]
cli_anything/chrome/tests/test_core.py::TestProfileInUse::test_launch_reports_profile_in_use_when_chrome_exits_zero PASSED [ 17%]
cli_anything/chrome/tests/test_core.py::TestProfileInUse::test_launch_follows_a_hand_over PASSED [ 18%]
cli_anything/chrome/tests/test_core.py::TestProfileInUse::test_launch_reports_a_crash_with_its_exit_code_and_log PASSED [ 18%]
cli_anything/chrome/tests/test_core.py::TestProfileInUse::test_start_adopts_a_browser_already_serving_the_profile PASSED [ 18%]
cli_anything/chrome/tests/test_core.py::TestProfileInUse::test_start_clears_leftovers_only_for_the_sessions_own_profile PASSED [ 18%]
cli_anything/chrome/tests/test_core.py::TestCDPConnection::test_send_returns_result_and_never_sends_origin PASSED [ 19%]
cli_anything/chrome/tests/test_core.py::TestCDPConnection::test_params_and_session_id_are_forwarded PASSED [ 19%]
cli_anything/chrome/tests/test_core.py::TestCDPConnection::test_events_before_the_reply_are_buffered PASSED [ 19%]
cli_anything/chrome/tests/test_core.py::TestCDPConnection::test_protocol_error PASSED [ 19%]
cli_anything/chrome/tests/test_core.py::TestCDPConnection::test_timeout PASSED [ 20%]
cli_anything/chrome/tests/test_core.py::TestCDPConnection::test_replies_to_send_nowait_are_ignored PASSED [ 20%]
cli_anything/chrome/tests/test_core.py::TestCDPConnection::test_wait_for_event_predicate PASSED [ 20%]
cli_anything/chrome/tests/test_core.py::TestCDPConnection::test_handlers_see_every_event_and_cannot_break_the_connection PASSED [ 20%]
cli_anything/chrome/tests/test_core.py::TestCDPConnection::test_take_events_by_method_and_clear PASSED [ 21%]
cli_anything/chrome/tests/test_core.py::TestCDPConnection::test_lost_connection PASSED [ 21%]
cli_anything/chrome/tests/test_core.py::TestCDPConnection::test_connect_failure_is_a_clean_error PASSED [ 21%]
cli_anything/chrome/tests/test_core.py::TestKeysAndJs::test_named_key PASSED [ 21%]
cli_anything/chrome/tests/test_core.py::TestKeysAndJs::test_named_keys_are_case_insensitive PASSED [ 22%]
cli_anything/chrome/tests/test_core.py::TestKeysAndJs::test_character PASSED [ 22%]
cli_anything/chrome/tests/test_core.py::TestKeysAndJs::test_shortcut_has_no_text PASSED [ 22%]
cli_anything/chrome/tests/test_core.py::TestKeysAndJs::test_shift_keeps_text PASSED [ 22%]
cli_anything/chrome/tests/test_core.py::TestKeysAndJs::test_plus_key PASSED [ 23%]
cli_anything/chrome/tests/test_core.py::TestKeysAndJs::test_invalid[] PASSED [ 23%]
cli_anything/chrome/tests/test_core.py::TestKeysAndJs::test_invalid[Hyper+A] PASSED [ 23%]
cli_anything/chrome/tests/test_core.py::TestKeysAndJs::test_invalid[NotAKey] PASSED [ 23%]
cli_anything/chrome/tests/test_core.py::TestKeysAndJs::test_invalid[Control+] PASSED [ 24%]
cli_anything/chrome/tests/test_core.py::TestKeysAndJs::test_invalid[None] PASSED [ 24%]
cli_anything/chrome/tests/test_core.py::TestKeysAndJs::test_js_call_embeds_args_as_json PASSED [ 24%]
cli_anything/chrome/tests/test_core.py::TestKeysAndJs::test_js_call_keeps_unicode PASSED [ 24%]
cli_anything/chrome/tests/test_core.py::TestSession::test_home_dir_follows_env PASSED [ 25%]
cli_anything/chrome/tests/test_core.py::TestSession::test_roundtrip_and_paths PASSED [ 25%]
cli_anything/chrome/tests/test_core.py::TestSession::test_sessions_are_independent PASSED [ 25%]
cli_anything/chrome/tests/test_core.py::TestSession::test_update_merges_with_concurrent_writes PASSED [ 25%]
cli_anything/chrome/tests/test_core.py::TestSession::test_clear_runtime_keeps_other_fields PASSED [ 25%]
cli_anything/chrome/tests/test_core.py::TestSession::test_state_is_private PASSED [ 26%]
cli_anything/chrome/tests/test_core.py::TestSession::test_corrupt_file_is_tolerated PASSED [ 26%]
cli_anything/chrome/tests/test_core.py::TestSession::test_invalid_name PASSED [ 26%]
cli_anything/chrome/tests/test_core.py::TestSession::test_require_running_explains_how_to_start PASSED [ 26%]
cli_anything/chrome/tests/test_core.py::TestSession::test_stale_port_is_not_running PASSED [ 27%]
cli_anything/chrome/tests/test_core.py::TestAutorunPatterns::test_globs[*-https://a.test/x-True] PASSED [ 27%]
cli_anything/chrome/tests/test_core.py::TestAutorunPatterns::test_globs[<all_urls>-http://b.test/-True] PASSED [ 27%]
cli_anything/chrome/tests/test_core.py::TestAutorunPatterns::test_globs[https://*.example.com/*-https://www.example.com/a/b-True] PASSED [ 27%]
cli_anything/chrome/tests/test_core.py::TestAutorunPatterns::test_globs[https://*.example.com/*-https://example.com/a-False] PASSED [ 28%]
cli_anything/chrome/tests/test_core.py::TestAutorunPatterns::test_globs[https://example.com/*-https://example.com/-True] PASSED [ 28%]
cli_anything/chrome/tests/test_core.py::TestAutorunPatterns::test_globs[https://example.com/*-http://example.com/-False] PASSED [ 28%]
cli_anything/chrome/tests/test_core.py::TestAutorunPatterns::test_globs[https://example.com/a.b-https://example.com/aXb-False] PASSED [ 28%]
cli_anything/chrome/tests/test_core.py::TestAutorunPatterns::test_globs[https://example.com/?q=*-https://example.com/?q=1-True] PASSED [ 29%]
cli_anything/chrome/tests/test_core.py::TestAutorunPatterns::test_globs[*://*/login*-https://x.test/login?next=/-True] PASSED [ 29%]
cli_anything/chrome/tests/test_core.py::TestAutorunPatterns::test_globs[https://example.com/-https://example.com/more-False] PASSED [ 29%]
cli_anything/chrome/tests/test_core.py::TestAutorunPatterns::test_exclude_wins PASSED [ 29%]
cli_anything/chrome/tests/test_core.py::TestAutorunPatterns::test_about_blank_never_matches PASSED [ 30%]
cli_anything/chrome/tests/test_core.py::TestAutorunPatterns::test_empty_pattern_rejected PASSED [ 30%]
cli_anything/chrome/tests/test_core.py::TestAutorunStore::test_add_and_list PASSED [ 30%]
cli_anything/chrome/tests/test_core.py::TestAutorunStore::test_defaults_match_everything PASSED [ 30%]
cli_anything/chrome/tests/test_core.py::TestAutorunStore::test_find_by_id_and_name PASSED [ 31%]
cli_anything/chrome/tests/test_core.py::TestAutorunStore::test_duplicate_name_needs_replace PASSED [ 31%]
cli_anything/chrome/tests/test_core.py::TestAutorunStore::test_enable_disable_remove_clear PASSED [ 31%]
cli_anything/chrome/tests/test_core.py::TestAutorunStore::test_fingerprint_tracks_enabled_content PASSED [ 31%]
cli_anything/chrome/tests/test_core.py::TestAutorunStore::test_invalid_scripts[kwargs0-empty] PASSED [ 32%]
cli_anything/chrome/tests/test_core.py::TestAutorunStore::test_invalid_scripts[kwargs1-run_at] PASSED [ 32%]
cli_anything/chrome/tests/test_core.py::TestAutorunStore::test_invalid_scripts[kwargs2-name] PASSED [ 32%]
cli_anything/chrome/tests/test_core.py::TestAutorunStore::test_invalid_scripts[kwargs3-larger] PASSED [ 32%]
cli_anything/chrome/tests/test_core.py::TestAutorunStore::test_summary_hides_source_by_default PASSED [ 33%]
cli_anything/chrome/tests/test_core.py::TestAutorunStore::test_store_file_is_private PASSED [ 33%]
cli_anything/chrome/tests/test_core.py::TestBuildInjection::test_embeds_source_verbatim_and_patterns PASSED [ 33%]
cli_anything/chrome/tests/test_core.py::TestBuildInjection::test_no_eval_so_strict_csp_pages_work PASSED [ 33%]
cli_anything/chrome/tests/test_core.py::TestBuildInjection::test_run_at_and_frames PASSED [ 34%]
cli_anything/chrome/tests/test_core.py::TestBuildInjection::test_skips_about_blank PASSED [ 34%]
cli_anything/chrome/tests/test_core.py::TestBuildInjection::test_injector_opt_out PASSED [ 34%]
cli_anything/chrome/tests/test_core.py::TestBuildInjection::test_injector_not_started_without_browser PASSED [ 34%]
cli_anything/chrome/tests/test_core.py::TestInjectorHandOver::test_state_roundtrip_and_paths PASSED [ 35%]
cli_anything/chrome/tests/test_core.py::TestInjectorHandOver::test_running_means_alive_and_not_exiting PASSED [ 35%]
cli_anything/chrome/tests/test_core.py::TestInjectorHandOver::test_injector_exits_only_when_nothing_is_enabled PASSED [ 35%]
cli_anything/chrome/tests/test_core.py::TestInjectorHandOver::test_lock_is_reentrant_within_one_store PASSED [ 35%]
cli_anything/chrome/tests/test_core.py::TestInjectorHandOver::test_lock_excludes_other_processes PASSED [ 36%]
cli_anything/chrome/tests/test_core.py::TestInjectorHandOver::test_single_instance_lock PASSED [ 36%]
cli_anything/chrome/tests/test_core.py::TestInjectorHandOver::test_stop_injector_marks_state PASSED [ 36%]
cli_anything/chrome/tests/test_core.py::TestActionRegistry::test_every_action_is_well_formed PASSED [ 36%]
cli_anything/chrome/tests/test_core.py::TestActionRegistry::test_function_signatures_accept_declared_params PASSED [ 37%]
cli_anything/chrome/tests/test_core.py::TestActionRegistry::test_readonly_actions_need_no_local_params PASSED [ 37%]
cli_anything/chrome/tests/test_core.py::TestActionRegistry::test_page_actions_accept_tab PASSED [ 37%]
cli_anything/chrome/tests/test_core.py::TestActionRegistry::test_describe_actions PASSED [ 37%]
cli_anything/chrome/tests/test_core.py::TestActionRegistry::test_unknown_action_suggests_alternatives PASSED [ 37%]
cli_anything/chrome/tests/test_core.py::TestActionRegistry::test_prepare_params_coerces_types PASSED [ 38%]
cli_anything/chrome/tests/test_core.py::TestActionRegistry::test_prepare_params_drops_none PASSED [ 38%]
cli_anything/chrome/tests/test_core.py::TestActionRegistry::test_prepare_params_rejects[params0-missing required parameter 'selector'] PASSED [ 38%]
cli_anything/chrome/tests/test_core.py::TestActionRegistry::test_prepare_params_rejects[params1-unknown parameter] PASSED [ 38%]
cli_anything/chrome/tests/test_core.py::TestActionRegistry::test_prepare_params_rejects[params2-must be a integer] PASSED [ 39%]
cli_anything/chrome/tests/test_core.py::TestActionRegistry::test_prepare_params_rejects[params3-must be a integer] PASSED [ 39%]
cli_anything/chrome/tests/test_core.py::TestActionRegistry::test_prepare_params_rejects[params4-must be one of] PASSED [ 39%]
cli_anything/chrome/tests/test_core.py::TestActionRegistry::test_prepare_params_rejects[params5-must be a boolean] PASSED [ 39%]
cli_anything/chrome/tests/test_core.py::TestActionRegistry::test_prepare_params_rejects[params6-must be a string] PASSED [ 40%]
cli_anything/chrome/tests/test_core.py::TestActionRegistry::test_multiple_params_accept_scalar_or_list PASSED [ 40%]
cli_anything/chrome/tests/test_core.py::TestActionRegistry::test_json_params_pass_through PASSED [ 40%]
cli_anything/chrome/tests/test_core.py::TestActionRegistry::test_local_params_can_be_forbidden PASSED [ 40%]
cli_anything/chrome/tests/test_core.py::TestActionRegistry::test_dangerous_browser_start_params_are_local PASSED [ 41%]
cli_anything/chrome/tests/test_core.py::TestActionRegistry::test_match_target PASSED [ 41%]
cli_anything/chrome/tests/test_core.py::TestActionRegistry::test_actions_fail_cleanly_without_browser PASSED [ 41%]
cli_anything/chrome/tests/test_core.py::TestActionRegistry::test_bad_url_is_rejected_before_touching_the_browser PASSED [ 41%]
cli_anything/chrome/tests/test_core.py::TestActionRegistry::test_autorun_actions_work_without_browser PASSED [ 42%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_example_script_is_valid PASSED [ 42%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_bare_list_is_accepted PASSED [ 42%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_problems[nope-must be an object] PASSED [ 42%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_problems[script1-non-empty list] PASSED [ 43%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_problems[script2-non-empty list] PASSED [ 43%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_problems[script3-Unknown top-level] PASSED [ 43%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_problems[script4-'vars' must be an object] PASSED [ 43%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_problems[script5-defaults.on_error] PASSED [ 44%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_problems[script6-Unknown key] PASSED [ 44%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_problems[script7-step 1: must be an object] PASSED [ 44%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_problems[script8-step 1: missing 'action'] PASSED [ 44%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_problems[script9-Did you mean: page.open] PASSED [ 45%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_problems[script10-missing required parameter\\(s\\) selector] PASSED [ 45%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_problems[script11-unknown parameter] PASSED [ 45%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_problems[script12-must be a integer] PASSED [ 45%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_problems[script13-must be one of] PASSED [ 46%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_problems[script14-on_error] PASSED [ 46%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_problems[script15-save_as] PASSED [ 46%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_problems[script16-retry] PASSED [ 46%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_problems[script17-retry] PASSED [ 47%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_problems[script18-needs 'seconds'] PASSED [ 47%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_problems[script19-needs 'expression'] PASSED [ 47%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_problems[script20-unknown parameter] PASSED [ 47%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_templated_values_are_checked_at_run_time_only PASSED [ 48%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_every_problem_is_reported PASSED [ 48%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_local_params_blocked_for_untrusted_scripts PASSED [ 48%]
cli_anything/chrome/tests/test_core.py::TestScriptValidation::test_too_many_steps PASSED [ 48%]
cli_anything/chrome/tests/test_core.py::TestSubstitution::test_whole_reference_keeps_type PASSED [ 49%]
cli_anything/chrome/tests/test_core.py::TestSubstitution::test_interpolation PASSED [ 49%]
cli_anything/chrome/tests/test_core.py::TestSubstitution::test_paths PASSED [ 49%]
cli_anything/chrome/tests/test_core.py::TestSubstitution::test_nested_structures PASSED [ 49%]
cli_anything/chrome/tests/test_core.py::TestSubstitution::test_env PASSED [ 50%]
cli_anything/chrome/tests/test_core.py::TestSubstitution::test_unknown_variable_and_field PASSED [ 50%]
cli_anything/chrome/tests/test_core.py::TestSubstitution::test_plain_text_untouched PASSED [ 50%]
cli_anything/chrome/tests/test_core.py::TestSubstitution::test_truthy[True-True] PASSED [ 50%]
cli_anything/chrome/tests/test_core.py::TestSubstitution::test_truthy[1-True] PASSED [ 50%]
cli_anything/chrome/tests/test_core.py::TestSubstitution::test_truthy[yes-True] PASSED [ 51%]
cli_anything/chrome/tests/test_core.py::TestSubstitution::test_truthy[0.0-True] PASSED [ 51%]
cli_anything/chrome/tests/test_core.py::TestSubstitution::test_truthy[value4-True] PASSED [ 51%]
cli_anything/chrome/tests/test_core.py::TestSubstitution::test_truthy[False-False] PASSED [ 51%]
cli_anything/chrome/tests/test_core.py::TestSubstitution::test_truthy[0-False0] PASSED [ 52%]
cli_anything/chrome/tests/test_core.py::TestSubstitution::test_truthy[-False] PASSED [ 52%]
cli_anything/chrome/tests/test_core.py::TestSubstitution::test_truthy[false-False] PASSED [ 52%]
cli_anything/chrome/tests/test_core.py::TestSubstitution::test_truthy[0-False1] PASSED [ 52%]
cli_anything/chrome/tests/test_core.py::TestSubstitution::test_truthy[No-False] PASSED [ 53%]
cli_anything/chrome/tests/test_core.py::TestSubstitution::test_truthy[None-False] PASSED [ 53%]
cli_anything/chrome/tests/test_core.py::TestSubstitution::test_truthy[value12-False] PASSED [ 53%]
cli_anything/chrome/tests/test_core.py::TestSubstitution::test_truthy[null-False] PASSED [ 53%]
cli_anything/chrome/tests/test_core.py::TestSubstitution::test_parse_var_assignments PASSED [ 54%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_values_flow_between_steps PASSED [ 54%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_variable_precedence PASSED [ 54%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_failure_stops_and_skips_the_rest PASSED [ 54%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_on_error_continue_keeps_going_but_fails_the_run PASSED [ 55%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_on_error_ignore_does_not_fail_the_run PASSED [ 55%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_default_on_error_applies_to_every_step PASSED [ 55%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_continue_on_error_option PASSED [ 55%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_retry_until_success PASSED [ 56%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_retry_exhausted PASSED [ 56%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_conditional_steps PASSED [ 56%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_default_timeout_is_injected_unless_set PASSED [ 56%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_unknown_variable_fails_the_step PASSED [ 57%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_runtime_type_errors_are_step_failures PASSED [ 57%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_builtin_set_log_sleep PASSED [ 57%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_assert_on_values[step0-True] PASSED [ 57%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_assert_on_values[step1-False] PASSED [ 58%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_assert_on_values[step2-True] PASSED [ 58%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_assert_on_values[step3-True] PASSED [ 58%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_assert_on_values[step4-False] PASSED [ 58%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_assert_on_values[step5-True] PASSED [ 59%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_assert_on_values[step6-False] PASSED [ 59%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_assert_on_values[step7-True] PASSED [ 59%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_assert_on_values[step8-False] PASSED [ 59%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_assert_on_values[step9-True] PASSED [ 60%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_assert_on_values[step10-True] PASSED [ 60%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_assert_on_values[step11-False] PASSED [ 60%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_assert_on_values[step12-False] PASSED [ 60%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_assert_message_and_expression PASSED [ 61%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_report_shape_and_console PASSED [ 61%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_long_values_are_shortened_in_the_report_only PASSED [ 61%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_step_callback PASSED [ 61%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_invalid_script_is_rejected_before_running PASSED [ 62%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_untrusted_scripts_cannot_use_local_params PASSED [ 62%]
cli_anything/chrome/tests/test_core.py::TestScriptRunner::test_script_dir_variable PASSED [ 62%]
cli_anything/chrome/tests/test_core.py::TestLoadScript::test_json_file_gets_a_default_name PASSED [ 62%]
cli_anything/chrome/tests/test_core.py::TestLoadScript::test_list_file PASSED [ 62%]
cli_anything/chrome/tests/test_core.py::TestLoadScript::test_yaml_file PASSED [ 63%]
cli_anything/chrome/tests/test_core.py::TestLoadScript::test_errors PASSED [ 63%]
cli_anything/chrome/tests/test_core.py::TestApiRouting::test_health_needs_no_token PASSED [ 63%]
cli_anything/chrome/tests/test_core.py::TestApiRouting::test_token_required_everywhere_else PASSED [ 63%]
cli_anything/chrome/tests/test_core.py::TestApiRouting::test_token_via_x_api_key PASSED [ 64%]
cli_anything/chrome/tests/test_core.py::TestApiRouting::test_actions_listing PASSED [ 64%]
cli_anything/chrome/tests/test_core.py::TestApiRouting::test_unknown_paths PASSED [ 64%]
cli_anything/chrome/tests/test_core.py::TestApiRouting::test_state_changing_actions_reject_get PASSED [ 64%]
cli_anything/chrome/tests/test_core.py::TestApiRouting::test_body_must_be_json PASSED [ 65%]
cli_anything/chrome/tests/test_core.py::TestApiRouting::test_validation_errors_are_400 PASSED [ 65%]
cli_anything/chrome/tests/test_core.py::TestApiRouting::test_local_params_are_forbidden_by_default PASSED [ 65%]
cli_anything/chrome/tests/test_core.py::TestApiRouting::test_browser_not_running_is_409 PASSED [ 65%]
cli_anything/chrome/tests/test_core.py::TestApiRouting::test_browser_status_works_without_browser PASSED [ 66%]
cli_anything/chrome/tests/test_core.py::TestApiRouting::test_dashes_in_paths_map_to_underscores PASSED [ 66%]
cli_anything/chrome/tests/test_core.py::TestApiRouting::test_get_query_params_are_coerced PASSED [ 66%]
cli_anything/chrome/tests/test_core.py::TestApiRouting::test_binary_results_honour_accept_header PASSED [ 66%]
cli_anything/chrome/tests/test_core.py::TestApiRouting::test_inline_script_runs_builtins PASSED [ 67%]
cli_anything/chrome/tests/test_core.py::TestApiRouting::test_failed_script_reports_ok_false PASSED [ 67%]
cli_anything/chrome/tests/test_core.py::TestApiRouting::test_inline_script_validation PASSED [ 67%]
cli_anything/chrome/tests/test_core.py::TestApiRouting::test_stored_scripts PASSED [ 67%]
cli_anything/chrome/tests/test_core.py::TestApiRouting::test_stored_script_lookup_is_confined[missing] PASSED [ 68%]
cli_anything/chrome/tests/test_core.py::TestApiRouting::test_stored_script_lookup_is_confined[..%2Fhello] PASSED [ 68%]
cli_anything/chrome/tests/test_core.py::TestApiRouting::test_stored_script_lookup_is_confined[hello.json%00] PASSED [ 68%]
cli_anything/chrome/tests/test_core.py::TestApiRouting::test_stored_script_lookup_is_confined[..] PASSED [ 68%]
cli_anything/chrome/tests/test_core.py::TestApiRouting::test_no_scripts_dir PASSED [ 69%]
cli_anything/chrome/tests/test_core.py::TestApiRouting::test_error_status_mapping PASSED [ 69%]
cli_anything/chrome/tests/test_core.py::TestApiRouting::test_host_helpers PASSED [ 69%]
cli_anything/chrome/tests/test_core.py::TestApiServer::test_token_is_generated_and_enforced PASSED [ 69%]
cli_anything/chrome/tests/test_core.py::TestApiServer::test_no_auth_checks_host_header PASSED [ 70%]
cli_anything/chrome/tests/test_core.py::TestApiServer::test_preflight_other_methods_and_big_bodies PASSED [ 70%]
cli_anything/chrome/tests/test_core.py::TestApiServer::test_create_server_refuses_unsafe_configs PASSED [ 70%]
cli_anything/chrome/tests/test_core.py::TestApiServer::test_port_in_use PASSED [ 70%]
cli_anything/chrome/tests/test_core.py::TestCli::test_help_lists_every_group PASSED [ 71%]
cli_anything/chrome/tests/test_core.py::TestCli::test_version PASSED     [ 71%]
cli_anything/chrome/tests/test_core.py::TestCli::test_every_action_has_a_command PASSED [ 71%]
cli_anything/chrome/tests/test_core.py::TestCli::test_boolean_flag_shapes PASSED [ 71%]
cli_anything/chrome/tests/test_core.py::TestCli::test_status_json_when_stopped PASSED [ 72%]
cli_anything/chrome/tests/test_core.py::TestCli::test_errors_are_json_with_exit_code_1 PASSED [ 72%]
cli_anything/chrome/tests/test_core.py::TestCli::test_errors_in_human_mode_go_to_stderr PASSED [ 72%]
cli_anything/chrome/tests/test_core.py::TestCli::test_missing_argument_is_a_usage_error PASSED [ 72%]
cli_anything/chrome/tests/test_core.py::TestCli::test_invalid_session_name PASSED [ 73%]
cli_anything/chrome/tests/test_core.py::TestCli::test_session_from_environment PASSED [ 73%]
cli_anything/chrome/tests/test_core.py::TestCli::test_autorun_lifecycle_without_browser PASSED [ 73%]
cli_anything/chrome/tests/test_core.py::TestCli::test_json_option_is_parsed PASSED [ 73%]
cli_anything/chrome/tests/test_core.py::TestCli::test_script_example_is_runnable_input PASSED [ 74%]
cli_anything/chrome/tests/test_core.py::TestCli::test_script_validate_reports_problems PASSED [ 74%]
cli_anything/chrome/tests/test_core.py::TestCli::test_script_run_rejects_invalid_scripts PASSED [ 74%]
cli_anything/chrome/tests/test_core.py::TestCli::test_script_run_builtins_only PASSED [ 74%]
cli_anything/chrome/tests/test_core.py::TestCli::test_script_run_failure_exit_code_and_human_output PASSED [ 75%]
cli_anything/chrome/tests/test_core.py::TestCli::test_script_run_repeat_emits_json_lines PASSED [ 75%]
cli_anything/chrome/tests/test_core.py::TestCli::test_script_run_vars_file PASSED [ 75%]
cli_anything/chrome/tests/test_core.py::TestCli::test_script_actions_listing PASSED [ 75%]
cli_anything/chrome/tests/test_core.py::TestCli::test_serve_refuses_no_auth_on_public_bind PASSED [ 75%]
cli_anything/chrome/tests/test_core.py::TestOutputEncoding::test_json_survives_legacy_code_page[cp874] PASSED [ 76%]
cli_anything/chrome/tests/test_core.py::TestOutputEncoding::test_json_survives_legacy_code_page[cp936] PASSED [ 76%]
cli_anything/chrome/tests/test_core.py::TestOutputEncoding::test_json_survives_legacy_code_page[cp1252] PASSED [ 76%]
cli_anything/chrome/tests/test_core.py::TestOutputEncoding::test_json_survives_legacy_code_page[ascii] PASSED [ 76%]
cli_anything/chrome/tests/test_core.py::TestOutputEncoding::test_json_stays_readable_on_utf8 PASSED [ 77%]
cli_anything/chrome/tests/test_core.py::TestOutputEncoding::test_human_output_uses_ascii_marks[cp874] PASSED [ 77%]
cli_anything/chrome/tests/test_core.py::TestOutputEncoding::test_human_output_uses_ascii_marks[cp936] PASSED [ 77%]
cli_anything/chrome/tests/test_core.py::TestOutputEncoding::test_human_output_keeps_symbols_on_utf8 PASSED [ 77%]
cli_anything/chrome/tests/test_core.py::TestOutputEncoding::test_json_text_falls_back_only_when_needed PASSED [ 78%]
cli_anything/chrome/tests/test_full_e2e.py::TestCLISubprocess::test_help PASSED [ 78%]
cli_anything/chrome/tests/test_full_e2e.py::TestCLISubprocess::test_status_before_start_and_errors PASSED [ 78%]
cli_anything/chrome/tests/test_full_e2e.py::TestCLISubprocess::test_repl_runs_piped_commands PASSED [ 78%]
cli_anything/chrome/tests/test_full_e2e.py::TestBrowserLifecycle::test_status_and_version PASSED [ 79%]
cli_anything/chrome/tests/test_full_e2e.py::TestBrowserLifecycle::test_start_is_idempotent PASSED [ 79%]
cli_anything/chrome/tests/test_full_e2e.py::TestBrowserLifecycle::test_window_size_applied PASSED [ 79%]
cli_anything/chrome/tests/test_full_e2e.py::TestBrowserLifecycle::test_second_session_is_isolated_and_connect_attaches PASSED [ 79%]
cli_anything/chrome/tests/test_full_e2e.py::TestBrowserLifecycle::test_start_reattaches_to_a_browser_the_session_lost_track_of PASSED [ 80%]
cli_anything/chrome/tests/test_full_e2e.py::TestBrowserLifecycle::test_start_replaces_a_leftover_browser_it_cannot_reach PASSED [ 80%]
cli_anything/chrome/tests/test_full_e2e.py::TestNavigation::test_open_reports_status_and_title PASSED [ 80%]
cli_anything/chrome/tests/test_full_e2e.py::TestNavigation::test_http_error_status_is_reported PASSED [ 80%]
cli_anything/chrome/tests/test_full_e2e.py::TestNavigation::test_redirect_is_followed PASSED [ 81%]
cli_anything/chrome/tests/test_full_e2e.py::TestNavigation::test_history_and_reload PASSED [ 81%]
cli_anything/chrome/tests/test_full_e2e.py::TestNavigation::test_wait_until_modes_and_timeout PASSED [ 81%]
cli_anything/chrome/tests/test_full_e2e.py::TestNavigation::test_unreachable_host_is_a_clean_error PASSED [ 81%]
cli_anything/chrome/tests/test_full_e2e.py::TestNavigation::test_blocked_schemes PASSED [ 82%]
cli_anything/chrome/tests/test_full_e2e.py::TestNavigation::test_page_text_html_and_output_file PASSED [ 82%]
cli_anything/chrome/tests/test_full_e2e.py::TestNavigation::test_wait_for_expression_and_url PASSED [ 82%]
cli_anything/chrome/tests/test_full_e2e.py::TestDom::test_query PASSED   [ 82%]
cli_anything/chrome/tests/test_full_e2e.py::TestDom::test_selector_dialects PASSED [ 83%]
cli_anything/chrome/tests/test_full_e2e.py::TestDom::test_invalid_selector_is_reported PASSED [ 83%]
cli_anything/chrome/tests/test_full_e2e.py::TestDom::test_click_updates_page PASSED [ 83%]
cli_anything/chrome/tests/test_full_e2e.py::TestDom::test_click_navigates PASSED [ 83%]
cli_anything/chrome/tests/test_full_e2e.py::TestDom::test_click_scrolls_offscreen_elements_into_view PASSED [ 84%]
cli_anything/chrome/tests/test_full_e2e.py::TestDom::test_missing_and_hidden_elements_time_out PASSED [ 84%]
cli_anything/chrome/tests/test_full_e2e.py::TestDom::test_wait_for_late_element PASSED [ 84%]
cli_anything/chrome/tests/test_full_e2e.py::TestDom::test_hover PASSED   [ 84%]
cli_anything/chrome/tests/test_full_e2e.py::TestDom::test_type_select_submit PASSED [ 85%]
cli_anything/chrome/tests/test_full_e2e.py::TestDom::test_type_enter_submits_and_unicode_survives PASSED [ 85%]
cli_anything/chrome/tests/test_full_e2e.py::TestDom::test_press_keys_and_shortcuts PASSED [ 85%]
cli_anything/chrome/tests/test_full_e2e.py::TestDom::test_scroll PASSED  [ 85%]
cli_anything/chrome/tests/test_full_e2e.py::TestDom::test_upload PASSED  [ 86%]
cli_anything/chrome/tests/test_full_e2e.py::TestJavaScript::test_eval_value_types PASSED [ 86%]
cli_anything/chrome/tests/test_full_e2e.py::TestJavaScript::test_eval_awaits_promises PASSED [ 86%]
cli_anything/chrome/tests/test_full_e2e.py::TestJavaScript::test_errors_carry_the_js_message PASSED [ 86%]
cli_anything/chrome/tests/test_full_e2e.py::TestJavaScript::test_eval_timeout_does_not_wedge_the_tab PASSED [ 87%]
cli_anything/chrome/tests/test_full_e2e.py::TestJavaScript::test_run_file_with_args PASSED [ 87%]
cli_anything/chrome/tests/test_full_e2e.py::TestJavaScript::test_run_inline_code_and_validation PASSED [ 87%]
cli_anything/chrome/tests/test_full_e2e.py::TestJavaScript::test_dialogs_are_handled_automatically PASSED [ 87%]
cli_anything/chrome/tests/test_full_e2e.py::TestJavaScript::test_dialog_policy_dismiss PASSED [ 87%]
cli_anything/chrome/tests/test_full_e2e.py::TestTabs::test_new_select_close PASSED [ 88%]
cli_anything/chrome/tests/test_full_e2e.py::TestTabs::test_closing_the_active_tab_falls_back PASSED [ 88%]
cli_anything/chrome/tests/test_full_e2e.py::TestTabs::test_popup_opened_by_the_page_is_reachable PASSED [ 88%]
cli_anything/chrome/tests/test_full_e2e.py::TestCapture::test_screenshot_viewport PASSED [ 88%]
cli_anything/chrome/tests/test_full_e2e.py::TestCapture::test_screenshot_full_page_is_taller PASSED [ 89%]
cli_anything/chrome/tests/test_full_e2e.py::TestCapture::test_screenshot_element_and_jpeg PASSED [ 89%]
cli_anything/chrome/tests/test_full_e2e.py::TestCapture::test_screenshot_base64_when_no_output PASSED [ 89%]
cli_anything/chrome/tests/test_full_e2e.py::TestCapture::test_screenshot_content_is_real PASSED [ 89%]
cli_anything/chrome/tests/test_full_e2e.py::TestCapture::test_pdf PASSED [ 90%]
cli_anything/chrome/tests/test_full_e2e.py::TestCookies::test_set_is_sent_to_the_server PASSED [ 90%]
cli_anything/chrome/tests/test_full_e2e.py::TestCookies::test_delete_export_clear_import PASSED [ 90%]
cli_anything/chrome/tests/test_full_e2e.py::TestCookies::test_cookies_persist_across_restart PASSED [ 90%]
cli_anything/chrome/tests/test_full_e2e.py::TestAutorun::test_runs_on_every_matching_navigation PASSED [ 91%]
cli_anything/chrome/tests/test_full_e2e.py::TestAutorun::test_runs_without_any_cli_involvement PASSED [ 91%]
cli_anything/chrome/tests/test_full_e2e.py::TestAutorun::test_runs_in_tabs_the_page_opens PASSED [ 91%]
cli_anything/chrome/tests/test_full_e2e.py::TestAutorun::test_runs_in_tabs_created_by_the_cli PASSED [ 91%]
cli_anything/chrome/tests/test_full_e2e.py::TestAutorun::test_match_and_exclude PASSED [ 92%]
cli_anything/chrome/tests/test_full_e2e.py::TestAutorun::test_run_at_start_precedes_page_scripts PASSED [ 92%]
cli_anything/chrome/tests/test_full_e2e.py::TestAutorun::test_run_at_idle_and_several_scripts_in_order PASSED [ 92%]
cli_anything/chrome/tests/test_full_e2e.py::TestAutorun::test_frames PASSED [ 92%]
cli_anything/chrome/tests/test_full_e2e.py::TestAutorun::test_works_on_strict_csp_pages PASSED [ 93%]
cli_anything/chrome/tests/test_full_e2e.py::TestAutorun::test_a_throwing_script_does_not_break_the_page_or_other_scripts PASSED [ 93%]
cli_anything/chrome/tests/test_full_e2e.py::TestAutorun::test_syntax_errors_are_rejected_on_add PASSED [ 93%]
cli_anything/chrome/tests/test_full_e2e.py::TestAutorun::test_disable_enable_remove_take_effect PASSED [ 93%]
cli_anything/chrome/tests/test_full_e2e.py::TestAutorun::test_replace_updates_the_running_injector PASSED [ 94%]
cli_anything/chrome/tests/test_full_e2e.py::TestAutorun::test_injector_lifecycle PASSED [ 94%]
cli_anything/chrome/tests/test_full_e2e.py::TestAutorun::test_scripts_survive_a_browser_restart PASSED [ 94%]
cli_anything/chrome/tests/test_full_e2e.py::TestScripts::test_full_flow_json PASSED [ 94%]
cli_anything/chrome/tests/test_full_e2e.py::TestScripts::test_yaml_flow PASSED [ 95%]
cli_anything/chrome/tests/test_full_e2e.py::TestScripts::test_failure_stops_the_run_with_exit_code_1 PASSED [ 95%]
cli_anything/chrome/tests/test_full_e2e.py::TestScripts::test_retry_waits_for_slow_content PASSED [ 95%]
cli_anything/chrome/tests/test_full_e2e.py::TestScripts::test_console_and_dialogs_are_captured PASSED [ 95%]
cli_anything/chrome/tests/test_full_e2e.py::TestScripts::test_js_file_relative_to_script_dir_and_tab_steps PASSED [ 96%]
cli_anything/chrome/tests/test_full_e2e.py::TestScripts::test_autorun_registered_from_a_script PASSED [ 96%]
cli_anything/chrome/tests/test_full_e2e.py::TestScripts::test_unattended_run_starts_and_stops_its_own_browser PASSED [ 96%]
cli_anything/chrome/tests/test_full_e2e.py::TestScripts::test_repeat_runs_on_a_schedule PASSED [ 96%]
cli_anything/chrome/tests/test_full_e2e.py::TestHttpApi::test_auth PASSED [ 97%]
cli_anything/chrome/tests/test_full_e2e.py::TestHttpApi::test_browse_and_read PASSED [ 97%]
cli_anything/chrome/tests/test_full_e2e.py::TestHttpApi::test_interact PASSED [ 97%]
cli_anything/chrome/tests/test_full_e2e.py::TestHttpApi::test_errors_have_types_and_statuses PASSED [ 97%]
cli_anything/chrome/tests/test_full_e2e.py::TestHttpApi::test_host_access_is_denied PASSED [ 98%]
cli_anything/chrome/tests/test_full_e2e.py::TestHttpApi::test_screenshot_base64_and_raw PASSED [ 98%]
cli_anything/chrome/tests/test_full_e2e.py::TestHttpApi::test_tabs_through_the_api PASSED [ 98%]
cli_anything/chrome/tests/test_full_e2e.py::TestHttpApi::test_inline_script PASSED [ 98%]
cli_anything/chrome/tests/test_full_e2e.py::TestHttpApi::test_stored_script PASSED [ 99%]
cli_anything/chrome/tests/test_full_e2e.py::TestHttpApi::test_autorun_through_the_api PASSED [ 99%]
cli_anything/chrome/tests/test_full_e2e.py::TestHttpApi::test_concurrent_requests_are_serialized_safely PASSED [ 99%]
cli_anything/chrome/tests/test_full_e2e.py::TestHttpApi::test_browser_lifecycle_through_the_api PASSED [ 99%]
cli_anything/chrome/tests/test_full_e2e.py::TestApiWithoutBrowser::test_reports_browser_not_running_then_auto_starts PASSED [100%]

======================== 408 passed in 86.52s (0:01:26) ========================
```

### Coverage notes

- **Platforms.** The run above is Linux + Chromium. The code has branches for
  macOS and Windows (executable discovery, detached process creation, missing
  `fcntl`) that these tests exercise only through the unit tests' mocks; they
  have not been run on those systems.
  On Windows the session and auto-run stores are written **without file
  locking** (`fcntl` is unavailable), so two commands editing the same session
  at the same instant can lose an update; commands run one after another are
  unaffected. Legacy console code pages are simulated on Linux with
  `PYTHONIOENCODING` (`TestOutputEncoding`).
- **Profile already in use.** On Windows a second Chrome on the same profile
  hands the launch over and exits with code 0; headless Chromium on Linux
  starts a second browser instead. The exit-0 path is therefore tested with a
  stand-in executable, the re-attach / replace / stop paths with real
  Chromium, and the Windows process query (PowerShell) only by checking the
  command that would be sent.
- **Headed mode** (`browser start --headed`) is not exercised: the test machine
  has no display. It only changes one launch flag.
- **Real-world sites.** All pages are local fixtures. Behaviour that depends on
  a particular site (bot detection, heavy SPAs, cross-origin iframes) is out of
  scope; out-of-process iframes are handled in the injector but only
  same-origin frames are tested.
- **Proxy / custom User-Agent** flags are covered at the argument-building
  level only.
