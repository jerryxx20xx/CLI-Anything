"""Automation scripts: a list of steps executed unattended against the browser.

A script is a JSON (or YAML) document::

    {
      "name": "search-and-capture",
      "vars": {"query": "chrome devtools protocol"},
      "defaults": {"timeout": 20, "on_error": "stop"},
      "steps": [
        {"action": "page.open", "url": "https://example.com/"},
        {"action": "dom.type", "selector": "input[name=q]", "text": "${query}", "enter": true},
        {"action": "dom.wait", "selector": "#results"},
        {"action": "dom.text", "selector": "#results h3", "save_as": "first_hit"},
        {"action": "assert", "value": "${first_hit}", "contains": "Chrome"},
        {"action": "capture.screenshot", "output": "out/${query}.png", "full_page": true}
      ]
    }

Each step names an action from :mod:`cli_anything.chrome.core.actions` (or one
of the built-ins ``sleep``, ``set``, ``assert``, ``log``) plus its parameters.

Step options (reserved keys, valid on every step):

* ``id`` / ``name``   label shown in the report
* ``save_as``         store the step's value in a variable
* ``if``              skip the step unless this is truthy after substitution
* ``on_error``        ``stop`` (default: abort the run), ``continue`` (keep going,
                      the run still fails) or ``ignore`` (keep going, the
                      failure does not fail the run)
* ``retry``           extra attempts on failure; ``retry_delay`` seconds between
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from cli_anything.chrome.core.actions import (
    ACTIONS, ActionContext, _coerce, get_action, prepare_params,
)
from cli_anything.chrome.utils.errors import classify

# "name" is deliberately not a step option: `set` and `autorun.add` use it as a parameter.
STEP_OPTIONS = ("action", "id", "save_as", "if", "on_error", "retry", "retry_delay")
BUILTINS = {
    "sleep": {"seconds"},
    "set": {"name", "value", "vars"},
    "assert": {"expression", "value", "equals", "not_equals", "contains", "matches", "message", "tab"},
    "log": {"message"},
}
ON_ERROR = ("stop", "continue", "ignore")
MAX_STEPS = 1000
MAX_REPORT_CHARS = 2000

_VAR_RE = re.compile(r"\$\{([^{}]+)\}")
_SAVE_AS_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_FALSY_STRINGS = ("", "0", "false", "no", "off", "null", "none")


class ScriptError(ValueError):
    """The script document itself is invalid."""


class StepFailed(RuntimeError):
    """A step failed (assertion, action error ...)."""


# ── loading ──────────────────────────────────────────────────────

def parse_script(text: str, fmt: str = "json") -> dict:
    if fmt == "yaml":
        try:
            import yaml
        except ImportError:
            raise ScriptError("YAML scripts need PyYAML: pip install pyyaml (or use JSON)") from None
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ScriptError(f"Invalid YAML: {exc}") from None
    else:
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise ScriptError(f"Invalid JSON: {exc}") from None
    return normalize_script(data)


def normalize_script(data: Any) -> dict:
    if isinstance(data, list):
        data = {"steps": data}
    if not isinstance(data, dict):
        raise ScriptError("A script must be an object with a 'steps' list (or a bare list of steps)")
    return data


def load_script(path: str) -> dict:
    source = Path(path).expanduser()
    if not source.is_file():
        raise ScriptError(f"Script not found: {path}")
    fmt = "yaml" if source.suffix.lower() in (".yaml", ".yml") else "json"
    script = parse_script(source.read_text(encoding="utf-8"), fmt)
    script.setdefault("name", source.stem)
    return script


# ── validation ───────────────────────────────────────────────────

def _has_template(value: Any) -> bool:
    if isinstance(value, str):
        return bool(_VAR_RE.search(value))
    if isinstance(value, dict):
        return any(_has_template(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_template(v) for v in value)
    return False


def validate_script(script: Any, allow_local: bool = True) -> list[str]:
    """Return a list of problems (empty when the script is valid)."""
    try:
        script = normalize_script(script)
    except ScriptError as exc:
        return [str(exc)]
    problems: list[str] = []
    unknown_top = sorted(set(script) - {"name", "description", "vars", "defaults", "steps"})
    if unknown_top:
        problems.append(f"Unknown top-level key(s): {', '.join(unknown_top)}")
    if not isinstance(script.get("vars", {}), dict):
        problems.append("'vars' must be an object")
    defaults = script.get("defaults", {})
    if not isinstance(defaults, dict):
        problems.append("'defaults' must be an object")
        defaults = {}
    unknown_defaults = sorted(set(defaults) - {"timeout", "on_error", "retry", "retry_delay"})
    if unknown_defaults:
        problems.append(f"Unknown key(s) in 'defaults': {', '.join(unknown_defaults)}")
    if defaults.get("on_error", "stop") not in ON_ERROR:
        problems.append("defaults.on_error must be one of: " + ", ".join(ON_ERROR))

    steps = script.get("steps")
    if not isinstance(steps, list) or not steps:
        problems.append("'steps' must be a non-empty list")
        return problems
    if len(steps) > MAX_STEPS:
        problems.append(f"Too many steps ({len(steps)} > {MAX_STEPS})")

    for index, step in enumerate(steps):
        where = f"step {index + 1}"
        if not isinstance(step, dict):
            problems.append(f"{where}: must be an object")
            continue
        name = step.get("action")
        if not isinstance(name, str) or not name:
            problems.append(f"{where}: missing 'action'")
            continue
        where = f"step {index + 1} ({name})"
        if step.get("on_error", "stop") not in ON_ERROR:
            problems.append(f"{where}: on_error must be one of: {', '.join(ON_ERROR)}")
        save_as = step.get("save_as")
        if save_as is not None and not (isinstance(save_as, str) and _SAVE_AS_RE.match(save_as)):
            problems.append(f"{where}: save_as must be a variable name (letters, digits, '_')")
        retry = step.get("retry", 0)
        if not isinstance(retry, int) or isinstance(retry, bool) or not 0 <= retry <= 20:
            problems.append(f"{where}: retry must be an integer between 0 and 20")
        params = {k: v for k, v in step.items() if k not in STEP_OPTIONS}
        if name in BUILTINS:
            unknown = sorted(set(params) - BUILTINS[name])
            if unknown:
                problems.append(f"{where}: unknown parameter(s) {', '.join(unknown)}")
            if name == "assert" and "expression" not in params and "value" not in params:
                problems.append(f"{where}: needs 'expression' (JavaScript) or 'value'")
            if name == "sleep" and "seconds" not in params:
                problems.append(f"{where}: needs 'seconds'")
            continue
        if name not in ACTIONS:
            try:
                get_action(name)
            except ValueError as exc:
                problems.append(f"{where}: {exc}")
            continue
        spec = ACTIONS[name]
        known = {p.name: p for p in spec.all_params()}
        unknown = sorted(set(params) - set(known))
        if unknown:
            problems.append(f"{where}: unknown parameter(s) {', '.join(unknown)}. "
                            f"Valid: {', '.join(known) or '(none)'}")
            continue
        missing = [p.name for p in spec.all_params() if p.required and params.get(p.name) is None]
        if missing:
            problems.append(f"{where}: missing required parameter(s) {', '.join(missing)}")
        if not allow_local:
            blocked = sorted(n for n, v in params.items() if known[n].local and v is not None)
            if blocked:
                problems.append(
                    f"{where}: parameter(s) {', '.join(blocked)} touch the host machine and are "
                    "disabled for this API (start the server with --allow-local-params)")
        for key, value in params.items():
            # Templated values are only known at run time; check the rest now.
            if value is None or _has_template(value):
                continue
            try:
                _coerce(known[key], value, name)
            except ValueError as exc:
                problems.append(f"{where}: {str(exc).split(': ', 1)[-1]}")
    return problems


# ── variables ────────────────────────────────────────────────────

def lookup(path: str, variables: dict) -> Any:
    """Resolve ``name``, ``name.key.0`` or ``env:NAME`` against ``variables``."""
    path = path.strip()
    if path.startswith("env:"):
        name = path[4:].strip()
        if name not in os.environ:
            raise StepFailed(f"Environment variable {name!r} is not set")
        return os.environ[name]
    parts = path.split(".")
    if parts[0] not in variables:
        raise StepFailed(f"Unknown variable '${{{path}}}' (defined: {', '.join(sorted(variables)) or 'none'})")
    value: Any = variables[parts[0]]
    for part in parts[1:]:
        if isinstance(value, dict) and part in value:
            value = value[part]
        elif isinstance(value, list) and part.lstrip("-").isdigit() and -len(value) <= int(part) < len(value):
            value = value[int(part)]
        else:
            raise StepFailed(f"Variable '${{{path}}}' has no field '{part}'")
    return value


def substitute(value: Any, variables: dict) -> Any:
    """Replace ``${var}`` references recursively.

    A string that is exactly one reference keeps the variable's type; otherwise
    values are interpolated as text (objects as JSON).
    """
    if isinstance(value, str):
        whole = _VAR_RE.fullmatch(value)
        if whole:
            return lookup(whole.group(1), variables)

        def replace(match: "re.Match") -> str:
            found = lookup(match.group(1), variables)
            if isinstance(found, str):
                return found
            if found is None:
                return ""
            return json.dumps(found, ensure_ascii=False) if isinstance(found, (dict, list, bool)) else str(found)

        return _VAR_RE.sub(replace, value)
    if isinstance(value, dict):
        return {k: substitute(v, variables) for k, v in value.items()}
    if isinstance(value, list):
        return [substitute(v, variables) for v in value]
    return value


def truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in _FALSY_STRINGS
    return bool(value)


def _shorten(value: Any, limit: int = MAX_REPORT_CHARS) -> Any:
    """Keep reports readable: long strings (base64 images, HTML) are elided."""
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + f"… [{len(value)} chars]"
    if isinstance(value, dict):
        return {k: _shorten(v, limit) for k, v in value.items()}
    if isinstance(value, list):
        head = [_shorten(v, limit) for v in value[:50]]
        return head + [f"… [{len(value) - 50} more]"] if len(value) > 50 else head
    return value


# ── runner ───────────────────────────────────────────────────────

class ScriptRunner:
    """Executes one script against an :class:`ActionContext`."""

    def __init__(self, ctx: ActionContext, script: dict, variables: Optional[dict] = None,
                 allow_local: bool = True, continue_on_error: bool = False,
                 on_step: Optional[Callable[[dict], None]] = None,
                 script_dir: Optional[str] = None):
        self.ctx = ctx
        self.script = normalize_script(script)
        problems = validate_script(self.script, allow_local=allow_local)
        if problems:
            raise ScriptError("Invalid script:\n  - " + "\n  - ".join(problems))
        self.allow_local = allow_local
        self.continue_on_error = continue_on_error
        self.on_step = on_step
        self.defaults = dict(self.script.get("defaults") or {})
        self.variables: dict[str, Any] = {}
        if script_dir:
            self.variables["script_dir"] = script_dir
        self.variables.update(self.script.get("vars") or {})
        self.variables.update(variables or {})

    # -- built-ins --

    def _builtin(self, name: str, params: dict) -> Any:
        if name == "sleep":
            seconds = float(params["seconds"])
            if not 0 <= seconds <= 3600:
                raise StepFailed("sleep.seconds must be between 0 and 3600")
            time.sleep(seconds)
            return {"slept": seconds}
        if name == "log":
            return {"message": str(params.get("message", ""))}
        if name == "set":
            assigned = dict(params.get("vars") or {})
            if "name" in params:
                assigned[str(params["name"])] = params.get("value")
            if not assigned:
                raise StepFailed("set needs 'name'+'value' or 'vars'")
            for key in assigned:
                if not _SAVE_AS_RE.match(str(key)):
                    raise StepFailed(f"Invalid variable name: {key!r}")
            self.variables.update(assigned)
            return {"set": sorted(assigned)}
        if name == "assert":
            return self._assert(params)
        raise StepFailed(f"Unknown built-in {name!r}")

    def _assert(self, params: dict) -> dict:
        note = params.get("message")
        if "expression" in params:
            value = self.ctx.page(params.get("tab")).evaluate(
                f"(async () => ({params['expression']}))()")
            subject = f"expression {params['expression']!r}"
        else:
            value = params.get("value")
            subject = f"value {value!r}"
        checks = [k for k in ("equals", "not_equals", "contains", "matches") if k in params]
        failure = None
        if not checks:
            if not truthy(value):
                failure = f"{subject} is not truthy (got {value!r})"
        for check in checks:
            expected = params[check]
            if check == "equals" and not (value == expected or str(value) == str(expected)):
                failure = f"expected {expected!r}, got {value!r}"
            elif check == "not_equals" and (value == expected or str(value) == str(expected)):
                failure = f"expected anything but {expected!r}"
            elif check == "contains":
                haystack = value if isinstance(value, (list, dict)) else str(value)
                if expected not in haystack:
                    failure = f"{value!r} does not contain {expected!r}"
            elif check == "matches" and not re.search(str(expected), str(value)):
                failure = f"{value!r} does not match /{expected}/"
            if failure:
                break
        if failure:
            raise StepFailed(f"Assertion failed: {note + ': ' if note else ''}{failure}")
        return {"passed": True, "value": value}

    # -- steps --

    def _execute(self, name: str, raw_params: dict) -> tuple[Any, Any]:
        """Run one attempt. Returns (result, value-for-save_as)."""
        params = substitute(raw_params, self.variables)
        if name in BUILTINS:
            result = self._builtin(name, params)
            return result, result.get("value", result) if name == "assert" else result
        spec = get_action(name)
        if "timeout" in self.defaults and "timeout" not in params and \
                any(p.name == "timeout" for p in spec.all_params()):
            params["timeout"] = self.defaults["timeout"]
        result = spec.func(self.ctx, **prepare_params(spec, params, allow_local=self.allow_local))
        saved = result.get(spec.primary) if spec.primary and isinstance(result, dict) else result
        return result, saved

    def _run_step(self, index: int, step: dict) -> dict:
        name = step["action"]
        record: dict[str, Any] = {"index": index + 1, "action": name}
        label = step.get("id")
        if label:
            record["id"] = str(label)
        started = time.monotonic()

        if "if" in step:
            try:
                condition = substitute(step["if"], self.variables)
            except StepFailed as exc:
                record.update(status="failed", error=str(exc), duration_ms=0, attempts=0)
                return record
            if not truthy(condition):
                record.update(status="skipped", reason="condition is false", duration_ms=0)
                return record

        raw_params = {k: v for k, v in step.items() if k not in STEP_OPTIONS}
        retries = int(step.get("retry", self.defaults.get("retry", 0)) or 0)
        delay = float(step.get("retry_delay", self.defaults.get("retry_delay", 1.0)) or 0)
        attempts = 0
        while True:
            attempts += 1
            try:
                result, saved = self._execute(name, raw_params)
                if step.get("save_as"):
                    self.variables[step["save_as"]] = saved
                    record["saved_as"] = step["save_as"]
                record.update(status="ok", result=_shorten(result))
                break
            except Exception as exc:  # every failure becomes a step result
                if attempts <= retries:
                    time.sleep(delay)
                    continue
                record.update(status="failed", error=str(exc), error_type=classify(exc)[1])
                break
        record["attempts"] = attempts
        record["duration_ms"] = int((time.monotonic() - started) * 1000)
        return record

    def run(self) -> dict:
        steps = self.script["steps"]
        started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        started = time.monotonic()
        records: list[dict] = []
        aborted = False
        for index, step in enumerate(steps):
            if aborted:
                record = {"index": index + 1, "action": step.get("action"), "status": "skipped",
                          "reason": "an earlier step failed", "duration_ms": 0}
            else:
                record = self._run_step(index, step)
                if record["status"] == "failed":
                    policy = step.get("on_error") or self.defaults.get("on_error") or "stop"
                    if policy == "ignore":
                        record["ignored"] = True
                    elif policy == "stop" and not self.continue_on_error:
                        aborted = True
            records.append(record)
            if self.on_step:
                self.on_step(record)

        all_failed = [r for r in records if r["status"] == "failed"]
        failed = [r for r in all_failed if not r.get("ignored")]
        report = {
            "name": self.script.get("name"),
            "ok": not failed,
            "started_at": started_at,
            "duration_ms": int((time.monotonic() - started) * 1000),
            "steps_total": len(records),
            "steps_ok": sum(1 for r in records if r["status"] == "ok"),
            "steps_failed": len(failed),
            "steps_ignored": len(all_failed) - len(failed),
            "steps_skipped": sum(1 for r in records if r["status"] == "skipped"),
            "steps": records,
            "vars": _shorten({k: v for k, v in self.variables.items() if k != "script_dir"}),
        }
        if failed:
            report["error"] = f"step {failed[0]['index']} ({failed[0]['action']}): {failed[0]['error']}"
        console = self.ctx.collected_console()
        if console:
            report["console"] = console[-100:]
        dialogs = self.ctx.collected_dialogs()
        if dialogs:
            report["dialogs"] = dialogs[-50:]
        return report


def run_script(ctx: ActionContext, script: dict, variables: Optional[dict] = None,
               **options) -> dict:
    return ScriptRunner(ctx, script, variables, **options).run()


def parse_var_assignments(pairs) -> dict:
    """Turn ``["k=v", "n=3"]`` into a dict; values that parse as JSON keep their type."""
    variables: dict[str, Any] = {}
    for pair in pairs or ():
        if "=" not in pair:
            raise ScriptError(f"Invalid --var {pair!r}; expected NAME=VALUE")
        key, raw = pair.split("=", 1)
        key = key.strip()
        if not _SAVE_AS_RE.match(key):
            raise ScriptError(f"Invalid variable name in --var: {key!r}")
        try:
            variables[key] = json.loads(raw)
        except ValueError:
            variables[key] = raw
    return variables
