#!/usr/bin/env python3
"""cli-anything-chrome — Chrome as an API.

Drives a real Chrome/Chromium over the DevTools Protocol. The same actions are
available three ways:

    # CLI (one-shot, state lives in the running browser)
    cli-anything-chrome browser start
    cli-anything-chrome page open https://example.com
    cli-anything-chrome --json dom text h1
    cli-anything-chrome capture screenshot shot.png --full-page

    # unattended scripts
    cli-anything-chrome script run flow.json --auto-start --var query=hello

    # HTTP API
    cli-anything-chrome serve --port 8787
    curl -H "Authorization: Bearer $TOKEN" -d '{"url":"https://example.com"}' \\
         -H 'Content-Type: application/json' http://127.0.0.1:8787/v1/page/open

Run without a subcommand for the interactive REPL.
"""

from __future__ import annotations

import json
import os
import shlex
import sys
import time
from typing import Any, Optional

import click

from cli_anything.chrome import __version__
from cli_anything.chrome.core import actions as actions_mod
from cli_anything.chrome.core import autorun as autorun_mod
from cli_anything.chrome.core import script as script_mod
from cli_anything.chrome.core.actions import ACTIONS, Action, ActionContext, GROUP_HELP
from cli_anything.chrome.core.session import DEFAULT_SESSION, Session
from cli_anything.chrome.utils.errors import classify


# Global state
_json_output = False
_repl_mode = False
_session_name = DEFAULT_SESSION
# What the REPL was started with; each REPL line falls back to these.
_base_json = False
_base_session = DEFAULT_SESSION


def get_session() -> Session:
    return Session(_session_name)


# ── output ───────────────────────────────────────────────────────

def _print_dict(d: dict, indent: int = 0):
    prefix = "  " * indent
    for k, v in d.items():
        if isinstance(v, dict):
            click.echo(f"{prefix}{k}:")
            _print_dict(v, indent + 1)
        elif isinstance(v, list):
            click.echo(f"{prefix}{k}:")
            _print_list(v, indent + 1)
        else:
            click.echo(f"{prefix}{k}: {v}")


def _print_list(items: list, indent: int = 0):
    prefix = "  " * indent
    for i, item in enumerate(items):
        if isinstance(item, dict):
            click.echo(f"{prefix}[{i}]")
            _print_dict(item, indent + 1)
        else:
            click.echo(f"{prefix}- {item}")


def _json_text(data: Any, indent: Optional[int] = 2) -> str:
    """JSON for stdout: readable non-ASCII when the stream can carry it.

    Captured or redirected output on Windows uses the legacy code page
    (cp936, cp874, ...), which cannot encode most page text. Falling back to
    ``\\uXXXX`` escapes keeps the output valid JSON under any encoding.
    """
    text = json.dumps(data, indent=indent, default=str, ensure_ascii=False)
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        text.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        text = json.dumps(data, indent=indent, default=str, ensure_ascii=True)
    return text


def _glyph(symbol: str, ascii_fallback: str) -> str:
    """``symbol`` when stdout can show it, else a plain-ASCII stand-in."""
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        symbol.encode(encoding)
        return symbol
    except (UnicodeEncodeError, LookupError):
        return ascii_fallback


def _tolerant_streams() -> None:
    """Never let an unencodable character (``✓``, page text) abort a command."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError, OSError):
            pass   # replaced or already-closed stream: leave it alone


def output(data: Any, primary: Optional[str] = None):
    if _json_output:
        click.echo(_json_text(data))
        return
    if primary and isinstance(data, dict) and primary in data:
        value = data[primary]
        click.echo(value if isinstance(value, str) else _json_text(value))
        if data.get("truncated"):
            click.echo(f"… truncated ({data.get('length')} characters in total; "
                       "raise --max-chars or use --output)", err=True)
        return
    if isinstance(data, dict):
        shown = dict(data)
        if "data_base64" in shown:
            shown["data_base64"] = f"<{len(shown['data_base64'])} base64 chars; pass an output file or use --json>"
        _print_dict(shown)
    elif isinstance(data, list):
        _print_list(data)
    else:
        click.echo(str(data))


def _error_type(exc: Exception) -> str:
    return classify(exc)[1]


def fail(exc: Exception):
    """Report an error and exit non-zero (stay alive inside the REPL)."""
    if _json_output:
        click.echo(_json_text({"error": str(exc), "type": _error_type(exc)}, indent=None))
    else:
        click.echo(f"Error: {exc}", err=True)
    if not _repl_mode:
        sys.exit(1)


def handle_error(func):
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except (click.exceptions.Exit, click.exceptions.Abort, click.ClickException, SystemExit):
            raise
        except (KeyboardInterrupt, BrokenPipeError):
            raise
        except Exception as exc:
            fail(exc)
    wrapper.__name__ = func.__name__
    wrapper.__doc__ = func.__doc__
    return wrapper


# ── Main CLI group ───────────────────────────────────────────────

@click.group(invoke_without_command=True, context_settings={"help_option_names": ["-h", "--help"]})
@click.option("--json", "use_json", is_flag=True, help="Output as JSON")
@click.option("--session", "-s", "session_name", default=None, metavar="NAME",
              help="Browser session name (default: $CLI_ANYTHING_CHROME_SESSION or 'default')")
@click.version_option(__version__, "--version", prog_name="cli-anything-chrome")
@click.pass_context
def cli(ctx, use_json, session_name):
    """Chrome as an API — CLI, HTTP API and script runner over the DevTools Protocol.

    Run without a subcommand to enter interactive REPL mode.
    """
    global _json_output, _session_name, _base_json, _base_session
    if _repl_mode:
        _json_output = use_json or _base_json
        _session_name = session_name or _base_session
    else:
        _json_output = _base_json = use_json
        _session_name = _base_session = (
            session_name or os.environ.get("CLI_ANYTHING_CHROME_SESSION") or DEFAULT_SESSION)
    try:
        Session(_session_name)
    except ValueError as exc:
        raise click.UsageError(str(exc))
    if ctx.invoked_subcommand is None:
        ctx.invoke(repl)


# ── commands generated from the action registry ──────────────────

def _click_type(param: actions_mod.Param):
    if param.choices:
        return click.Choice([str(c) for c in param.choices])
    if param.type is int:
        return click.INT
    if param.type is float:
        return click.FLOAT
    return click.STRING


def _build_params(spec: Action) -> list[click.Parameter]:
    built: list[click.Parameter] = []
    for param in spec.all_params():
        flag = "--" + param.name.replace("_", "-")
        if param.positional:
            built.append(click.Argument([param.name], required=param.required,
                                        type=_click_type(param),
                                        nargs=-1 if param.multiple else 1))
        elif param.type is bool:
            if param.default is True:
                negative = "--" + (param.off or "no-" + param.name.replace("_", "-"))
                built.append(click.Option([f"{flag}/{negative}"], default=True, help=param.help))
            else:
                built.append(click.Option([flag], is_flag=True, default=False, help=param.help))
        else:
            shown_default = param.default not in (None, 0, 0.0, "") and not param.multiple
            built.append(click.Option(
                [flag], type=_click_type(param), multiple=param.multiple, required=param.required,
                help=param.help + (f"  [default: {param.default}]" if shown_default else ""),
            ))
    return built


def _collect(spec: Action, kwargs: dict) -> dict:
    """Turn Click's kwargs into action params (drop unset, parse JSON options)."""
    params: dict[str, Any] = {}
    for param in spec.all_params():
        value = kwargs.get(param.name)
        if value is None or value == ():
            continue
        if param.type is bool and param.default is not True and value is False:
            continue
        if param.type == "json" and isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError as exc:
                raise ValueError(f"--{param.name.replace('_', '-')} is not valid JSON: {exc}") from None
        params[param.name] = list(value) if param.multiple else value
    return params


def _make_command(spec: Action) -> click.Command:
    @handle_error
    def callback(**kwargs):
        params = _collect(spec, kwargs)
        with ActionContext(get_session()) as ctx:
            result = actions_mod.run_action(ctx, spec.name, params)
        output(result, primary=spec.primary)

    return click.Command(name=spec.command.replace("_", "-"), callback=callback,
                         params=_build_params(spec), help=spec.help,
                         short_help=spec.help.split(". ")[0].rstrip("."))


def _register_generated_groups() -> dict[str, click.Group]:
    groups: dict[str, click.Group] = {}
    for name in ACTIONS:
        spec = ACTIONS[name]
        if spec.group not in groups:
            groups[spec.group] = click.Group(name=spec.group, help=GROUP_HELP.get(spec.group, ""))
            cli.add_command(groups[spec.group])
        groups[spec.group].add_command(_make_command(spec))
    return groups


_groups = _register_generated_groups()


# ── autorun watch (foreground injector) ──────────────────────────

@click.command("watch")
@click.option("--keep-alive", is_flag=True,
              help="Keep running even while no script is enabled")
@handle_error
def autorun_watch(keep_alive):
    """Keep auto-run scripts injected into every tab (runs until the browser exits).

    Normally started for you in the background; run it yourself to see its log.
    """
    session = get_session()
    session.require_running()
    reason = autorun_mod.run_injector(
        session.name, log=lambda message: click.echo(message, err=True),
        exit_when_empty=not keep_alive,
    )
    output({"stopped": reason})


_groups["autorun"].add_command(autorun_watch)


# ── script ───────────────────────────────────────────────────────

@cli.group()
def script():
    """Run automation scripts (JSON/YAML step lists) unattended."""


EXAMPLE_SCRIPT = {
    "name": "example",
    "description": "Open a page, read its heading, assert on it and take a screenshot.",
    "vars": {"url": "https://example.com/", "shot": "example.png"},
    "defaults": {"timeout": 20, "on_error": "stop"},
    "steps": [
        {"action": "page.open", "url": "${url}"},
        {"action": "dom.wait", "selector": "h1"},
        {"action": "dom.text", "selector": "h1", "save_as": "heading"},
        {"action": "assert", "value": "${heading}", "contains": "Example",
         "message": "unexpected heading"},
        {"action": "js.eval", "expression": "document.links.length", "save_as": "link_count"},
        {"action": "log", "message": "heading=${heading} links=${link_count}"},
        {"action": "capture.screenshot", "output": "${shot}", "full_page": True},
    ],
}


def _print_step(record: dict):
    mark = {"ok": _glyph("✓", "ok"), "failed": _glyph("✗", "FAIL"),
            "skipped": "-"}.get(record["status"], "?")
    if record.get("ignored"):
        mark = "!"
    label = f" [{record['id']}]" if record.get("id") else ""
    line = f"  {mark} {record['index']:>2}. {record['action']}{label} ({record.get('duration_ms', 0)} ms)"
    if record["status"] == "failed":
        line += f"\n       {record.get('error')}" + ("  (ignored)" if record.get("ignored") else "")
    elif record["status"] == "skipped":
        line += f"  — {record.get('reason')}"
    elif record["action"] == "log":
        line += f"  {record.get('result', {}).get('message', '')}"
    click.echo(line)


@script.command("run")
@click.argument("file")
@click.option("--var", "-v", "variables", multiple=True, metavar="NAME=VALUE",
              help="Set a script variable (repeatable; JSON values keep their type)")
@click.option("--vars-file", help="JSON file with variables")
@click.option("--tab", help="Run in this tab instead of the active one")
@click.option("--auto-start", is_flag=True, help="Start a headless browser if none is running")
@click.option("--stop-after", is_flag=True, help="Stop the browser when the run finishes")
@click.option("--continue-on-error", is_flag=True, help="Keep going after a failed step")
@click.option("--repeat", type=click.IntRange(min=0), default=1, show_default=True,
              help="Number of runs (0 = until interrupted)")
@click.option("--every", type=click.FloatRange(min=0), default=0.0,
              help="Seconds between the start of consecutive runs (with --repeat)")
@click.option("--report", help="Write the JSON report of the last run to this file")
@handle_error
def script_run(file, variables, vars_file, tab, auto_start, stop_after, continue_on_error,
               repeat, every, report):
    """Run a script file. Exit code is 0 only when every run succeeded.

    With --repeat/--every the script runs on a schedule; in --json mode each
    run then prints one compact JSON object per line.
    """
    loaded = script_mod.load_script(file)
    merged: dict[str, Any] = {}
    if vars_file:
        try:
            with open(os.path.expanduser(vars_file), "r", encoding="utf-8") as handle:
                from_file = json.load(handle)
        except (OSError, ValueError) as exc:
            raise script_mod.ScriptError(f"Cannot read --vars-file: {exc}") from None
        if not isinstance(from_file, dict):
            raise script_mod.ScriptError("--vars-file must contain a JSON object")
        merged.update(from_file)
    merged.update(script_mod.parse_var_assignments(variables))
    problems = script_mod.validate_script(loaded)
    if problems:
        raise script_mod.ScriptError("Invalid script:\n  - " + "\n  - ".join(problems))

    script_dir = os.path.dirname(os.path.abspath(os.path.expanduser(file)))
    many = repeat != 1
    all_ok = True
    run_number = 0
    last_report: Optional[dict] = None
    try:
        while repeat == 0 or run_number < repeat:
            run_number += 1
            cycle_started = time.monotonic()
            session = get_session()
            with ActionContext(session, tab=tab, capture_console=True) as ctx:
                if auto_start and not session.is_running():
                    actions_mod.run_action(ctx, "browser.start", {})
                if not _json_output:
                    title = loaded.get("name") or file
                    click.echo(f"{_glyph('▶', '>')} {title}" + (f" (run {run_number})" if many else ""))
                runner = script_mod.ScriptRunner(
                    ctx, loaded, merged, continue_on_error=continue_on_error,
                    on_step=None if _json_output else _print_step, script_dir=script_dir)
                last_report = runner.run()
            if many:
                last_report["run"] = run_number
            all_ok = all_ok and last_report["ok"]
            if report:
                path = os.path.expanduser(report)
                os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
                with open(path, "w", encoding="utf-8") as handle:
                    json.dump(last_report, handle, indent=2, default=str, ensure_ascii=False)
            if _json_output:
                click.echo(_json_text(last_report, indent=None if many else 2))
            else:
                verdict = "OK" if last_report["ok"] else "FAILED"
                click.echo(f"{verdict}: {last_report['steps_ok']}/{last_report['steps_total']} steps ok, "
                           f"{last_report['steps_failed']} failed, {last_report['steps_ignored']} ignored, "
                           f"{last_report['steps_skipped']} skipped "
                           f"in {last_report['duration_ms']} ms")
            if repeat == 0 or run_number < repeat:
                time.sleep(max(0.0, every - (time.monotonic() - cycle_started)))
    except KeyboardInterrupt:
        if not _json_output:
            click.echo("Interrupted.", err=True)
    finally:
        if stop_after:
            with ActionContext(get_session()) as ctx:
                actions_mod.run_action(ctx, "browser.stop", {})
    if not all_ok and not _repl_mode:
        sys.exit(1)


@script.command("validate")
@click.argument("file")
@handle_error
def script_validate(file):
    """Check a script file without running it."""
    loaded = script_mod.load_script(file)
    problems = script_mod.validate_script(loaded)
    steps = loaded.get("steps")
    output({"file": file, "valid": not problems,
            "steps": len(steps) if isinstance(steps, list) else 0, "problems": problems})
    if problems and not _repl_mode:
        sys.exit(1)


@script.command("actions")
@click.option("--group", help="Only actions of this group (page, dom, js ...)")
@handle_error
def script_actions(group):
    """List every action usable as a script step (and over the HTTP API)."""
    described = [a for a in actions_mod.describe_actions()
                 if not group or a["action"].startswith(group + ".")]
    if group and not described:
        raise ValueError(f"Unknown group {group!r}. Groups: {', '.join(sorted(GROUP_HELP))}")
    builtins = [
        {"action": "sleep", "help": "Pause.", "params": ["seconds"]},
        {"action": "set", "help": "Set variables.", "params": ["name", "value", "vars"]},
        {"action": "assert", "help": "Fail unless a JavaScript expression or a value passes a check.",
         "params": ["expression", "value", "equals", "not_equals", "contains", "matches", "message"]},
        {"action": "log", "help": "Record a message in the report.", "params": ["message"]},
    ]
    if _json_output:
        output({"actions": described, "builtins": [] if group else builtins,
                "step_options": list(script_mod.STEP_OPTIONS[1:])})
        return
    for item in described:
        names = []
        for param in item["params"]:
            names.append(param["name"] + ("*" if param["required"] else ""))
        click.echo(f"{item['action']:<20} {item['help']}")
        if names:
            click.echo(f"{'':<20}   params: {', '.join(names)}")
    if not group:
        click.echo("\nBuilt-ins (scripts only):")
        for item in builtins:
            click.echo(f"{item['action']:<20} {item['help']}")
            click.echo(f"{'':<20}   params: {', '.join(item['params'])}")
        click.echo("\nStep options: " + ", ".join(script_mod.STEP_OPTIONS[1:]) + "   (* = required)")


@script.command("example")
def script_example():
    """Print a starter script (redirect it to a file and edit)."""
    click.echo(json.dumps(EXAMPLE_SCRIPT, indent=2))


# ── serve ────────────────────────────────────────────────────────

@cli.command()
@click.option("--host", default="127.0.0.1", show_default=True, help="Address to listen on")
@click.option("--port", type=click.IntRange(0, 65535), default=8787, show_default=True,
              help="Port to listen on (0 = pick a free one)")
@click.option("--token", envvar="CLI_ANYTHING_CHROME_TOKEN",
              help="API token (default: $CLI_ANYTHING_CHROME_TOKEN, else a random one is generated)")
@click.option("--no-auth", is_flag=True, help="Disable the token (loopback binds only)")
@click.option("--allow-local-params", is_flag=True,
              help="Let API callers pass file paths / Chrome flags (output files, uploads ...)")
@click.option("--scripts-dir", help="Directory of scripts runnable via POST /v1/scripts/<name>/run")
@click.option("--auto-start", is_flag=True, help="Start a headless browser if none is running")
@click.option("--quiet", is_flag=True, help="Do not log requests")
@handle_error
def serve(host, port, token, no_auth, allow_local_params, scripts_dir, auto_start, quiet):
    """Serve the HTTP API (runs in the foreground; Ctrl+C to stop).

    Every action is available as POST /v1/<group>/<command> with a JSON body.
    See GET /v1/actions for the full list.
    """
    from cli_anything.chrome.core import server as server_mod

    session = get_session()
    generated = not token and not no_auth
    httpd, _api, token = server_mod.create_server(
        host=host, port=port, session_name=session.name, token=token, no_auth=no_auth,
        allow_local_params=allow_local_params, scripts_dir=scripts_dir, quiet=quiet)
    if auto_start and not session.is_running():
        with ActionContext(session) as ctx:
            actions_mod.run_action(ctx, "browser.start", {})
    bound_host, bound_port = httpd.server_address[:2]
    shown_host = f"[{bound_host}]" if ":" in str(bound_host) else bound_host
    info = {
        "listening": f"http://{shown_host}:{bound_port}",
        "session": session.name,
        "auth": "none" if no_auth else "bearer",
        "browser_running": session.is_running(),
        "local_params_allowed": allow_local_params,
        "scripts_dir": scripts_dir,
    }
    if generated:
        info["token"] = token   # only shown when we invented it
    if _json_output:
        click.echo(_json_text(info, indent=None))
    else:
        click.echo(f"cli-anything-chrome API listening on {info['listening']} (session '{session.name}')")
        if generated:
            click.echo(f"  API token: {token}")
            click.echo("  (pass --token or set CLI_ANYTHING_CHROME_TOKEN to choose your own)")
        elif no_auth:
            click.echo("  Authentication is DISABLED (--no-auth).")
        if not info["browser_running"]:
            click.echo("  Browser is not running yet: POST /v1/browser/start or use --auto-start")
        click.echo("  Docs: GET /v1/actions")
    sys.stdout.flush()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


# ── REPL ─────────────────────────────────────────────────────────

@cli.command()
def repl():
    """Start the interactive REPL."""
    from cli_anything.chrome.utils.repl_skin import ReplSkin

    global _repl_mode
    _repl_mode = True

    skin = ReplSkin("chrome", version=__version__)
    skin.print_banner()
    pt_session = skin.create_prompt_session()

    commands = {name: "|".join(sorted(group.commands)) for name, group in _groups.items()}
    commands["script"] = "run|validate|actions|example"
    commands["serve"] = "Start the HTTP API"
    commands["help"] = "Show this help"
    commands["quit"] = "Exit REPL"

    while True:
        try:
            session = get_session()
            state = "running" if session.is_running() else "stopped"
            line = skin.get_input(pt_session, context=f"{session.name}:{state}")
            if not line:
                continue
            if line.lower() in ("quit", "exit", "q"):
                skin.print_goodbye()
                break
            if line.lower() == "help":
                skin.help(commands)
                continue
            try:
                args = shlex.split(line)
            except ValueError:
                args = line.split()
            try:
                cli.main(args, standalone_mode=False)
            except SystemExit:
                pass
            except click.exceptions.UsageError as exc:
                skin.warning(f"Usage error: {exc}")
            except click.exceptions.Abort:
                skin.warning("Aborted")
            except Exception as exc:
                skin.error(f"{exc}")
        except (EOFError, KeyboardInterrupt):
            skin.print_goodbye()
            break

    _repl_mode = False


# ── Entry point ──────────────────────────────────────────────────

def main():
    _tolerant_streams()
    try:
        cli()
    except BrokenPipeError:
        # Output was piped into something that stopped reading (e.g. `| head`).
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        except OSError:
            pass
        sys.exit(1)


if __name__ == "__main__":
    main()
