"""The definition of a job defined at runtime (contract section 17): the shape, the canonical form and the validation.  JSON is camelCase; YAML
writes the same keys in snake_case (``job_yaml.py``)."""

from __future__ import annotations

import re
from typing import Any, Callable, Optional

from croniter import croniter

from qodalis_cli_server_abstractions import canonicalize_parameters, validate_parameters, validate_run_kind
from qodalis_cli_server_abstractions.expressions import SECRET_EXPRESSION_MESSAGE, check_template, expression_roots, is_bare_secret_reference, parse_template, reads_secrets
from qodalis_cli_server_abstractions.js_compat import utf16_length

from ..cli_job_scheduler import is_valid_time_zone, normalize_job_tags

JOB_NAME_PATTERN = re.compile(r"[a-z][a-z0-9-]{0,59}\Z")
#: Names the API's routes take.
RESERVED_JOB_NAMES = ("schema", "yaml", "import")
MIN_INTERVAL_MS = 10_000
DEFAULT_TIMEOUT = "5m"
MAX_TIMEOUT_MS = 86_400_000
BUILT_IN_KINDS = ("command", "http", "flow")
JOB_DEFINITION_KEYS = ("name", "title", "description", "enabled", "schedule", "timeZone", "interval", "onEvent", "filter", "permissions", "params", "run", "retry", "timeout",
                       "overlap", "notifyOnFailure", "group", "tags")
RUN_KEYS: dict[str, tuple[str, ...]] = {
    "command": ("type", "commands", "continueOnError"),
    "http": ("type", "method", "url", "headers", "body", "expectStatus"),
    "flow": ("type", "flow", "input", "wait"),
}
_PERMISSION = re.compile(r"[A-Za-z0-9_.:*-]{1,100}\Z")
_EVENT = re.compile(r"[A-Za-z][A-Za-z0-9_.-]*(:([A-Za-z0-9_.-]+|\*))*\Z")
_DURATION_HELP = "a duration such as 30s, 5m, 2h or 1d"
_INTERVAL = re.compile(r"(\d+)(s|m|h|d)\Z")
_UNIT_MS = {"s": 1_000, "m": 60_000, "h": 3_600_000, "d": 86_400_000}

__all__ = [
    "BUILT_IN_KINDS", "DEFAULT_TIMEOUT", "JOB_DEFINITION_KEYS", "JOB_NAME_PATTERN", "MAX_TIMEOUT_MS", "MIN_INTERVAL_MS", "RESERVED_JOB_NAMES", "RUN_KEYS", "canonicalize_job", "cron_problem",
    "has_errors", "is_action_kind", "job_id_of", "kind_of", "name_of_job_id", "parse_interval_ms", "run_keys", "validate_job",
]


def parse_interval_ms(text: Any) -> Optional[int]:
    """``30s``, ``5m``, ``2h``, ``1d`` in milliseconds, or ``None`` when it is not a positive duration."""
    if not isinstance(text, str):
        return None
    m = _INTERVAL.match(text)
    if not m or int(m.group(1)) <= 0:
        return None
    return int(m.group(1)) * _UNIT_MS[m.group(2)]


def _issue(code: str, field: str, message: str) -> dict[str, Any]:
    return {"code": code, "field": field, "message": message, "severity": "error"}


def _is_object(v: Any) -> bool:
    return isinstance(v, dict)


def is_action_kind(step_type: str, ports: list[str]) -> bool:
    """Whether a step type of the flows registry can be a job's kind: an action (not a trigger or a control step), not ``action.command`` or
    ``action.http``, with the port ``out`` and at most ``error`` besides."""
    if re.match(r"(trigger|control)\.", step_type) or step_type in ("action.command", "action.http"):
        return False
    return "out" in ports and all(p in ("out", "error") for p in ports)


def cron_problem(text: str) -> Optional[str]:
    """The problem of a 5-field cron expression (``*``, lists, ranges, steps; digits only), or ``None`` (as the flows plugin checks it)."""
    ranges = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]
    fields = text.strip().split()
    if len(fields) != 5:
        return "a cron expression has 5 fields: minute hour day-of-month month day-of-week"
    for i in range(5):
        lo_max, hi_max = ranges[i]
        if not re.fullmatch(r"[0-9*/,-]+", fields[i]):
            return f"field {i + 1} may only hold digits, *, /, , and -"
        for item in fields[i].split(","):
            m = re.fullmatch(r"(\*|(\d+)(?:-(\d+))?)(?:/(\d+))?", item)
            if not m:
                return f'field {i + 1} has an invalid part "{item}"'
            base, lo, hi, step = m.groups()
            if step is not None and int(step) < 1:
                return f"field {i + 1} has a step of 0"
            if base == "*":
                continue
            a = int(lo)
            b = a if hi is None else int(hi)
            if a < lo_max or a > hi_max or b < lo_max or b > hi_max:
                return f"field {i + 1} must be from {lo_max} to {hi_max}"
            if hi is not None and a > b:
                return f"field {i + 1} has the range {a}-{b} backwards"
    if not croniter.is_valid(text):
        return "not a valid cron expression"
    return None


def run_keys(run_type: str) -> tuple[str, ...]:
    """The keys of ``run`` a kind reads (a plugin's step type has ``with``)."""
    return RUN_KEYS.get(run_type, ("type", "with"))


def canonicalize_job(raw: Any) -> dict[str, Any]:
    """Drops what is empty or ``None``, turns a single ``expectStatus`` into a list and a bare list of tags into a clean one: the stored shape.
    Unknown keys are kept (validation reports them)."""
    source = raw if _is_object(raw) else {}
    out: dict[str, Any] = {}
    for key, value in source.items():
        if value is None or value == "":
            continue
        if isinstance(value, list) and not value and key != "commands":
            continue
        if key == "run" and _is_object(value):
            run: dict[str, Any] = {}
            for k, v in value.items():
                if v is None or v == "":
                    continue
                if k == "expectStatus" and not isinstance(v, list):
                    run[k] = [v]
                elif k in ("with", "headers") and _is_object(v) and not v:
                    continue
                else:
                    run[k] = v
            out["run"] = run
        elif key == "retry" and _is_object(value):
            retry = {k: v for k, v in value.items() if v is not None and v != ""}
            if retry:
                out["retry"] = retry
        elif key == "params" and isinstance(value, list):
            ok = all(_is_object(p) and isinstance(p.get("name"), str) and isinstance(p.get("type"), str) for p in value)
            out["params"] = canonicalize_parameters(value) if ok else value
        else:
            out[key] = value
    return out


def has_errors(issues: list[dict[str, Any]]) -> bool:
    return any(i.get("severity") == "error" for i in issues)


def kind_of(definition: dict[str, Any]) -> str:
    """The kind a definition runs on (``run.type``)."""
    return (definition.get("run") or {}).get("type") or "command"


def job_id_of(name: str) -> str:
    """The scheduler's job id of a runtime job."""
    return f"def:{name}"


def name_of_job_id(job_id: str) -> str:
    return re.sub(r"^def:", "", job_id)


def validate_job(definition: dict[str, Any], flows: Any = None, defer_flows: bool = False) -> list[dict[str, Any]]:
    """Checks a canonical definition.  ``flows`` is what validation asks of the flows plugin (``check_expression(text)`` answering a problem
    or ``None``, ``step_kind(type)``, ``check_step_config(type, config)``), ``None`` without it; ``defer_flows`` does not report what needs it (a
    file read at startup, before the flows plugin has mounted)."""
    issues: list[dict[str, Any]] = []
    d = definition
    for key in d:
        if key not in JOB_DEFINITION_KEYS:
            issues.append(_issue("invalid_field", key, f"{key} is not a setting of a job"))

    def text(key: str, maximum: int) -> None:
        if key in d and (not isinstance(d[key], str) or utf16_length(d[key]) > maximum):
            issues.append(_issue("invalid_field", key, f"{key} must be text of at most {maximum} characters"))

    name = d.get("name")
    if not isinstance(name, str) or name == "":
        issues.append(_issue("missing_field", "name", "name is required"))
    elif not JOB_NAME_PATTERN.match(name) or name in RESERVED_JOB_NAMES:
        issues.append(_issue("invalid_field", "name", f"{name} is not a valid job name (lower case letters, digits and -, starting with a letter, at most 60; not {', '.join(RESERVED_JOB_NAMES)})"))
    text("title", 200)
    text("description", 2000)
    text("group", 64)
    if "enabled" in d and not isinstance(d["enabled"], bool):
        issues.append(_issue("invalid_field", "enabled", "enabled must be true or false"))
    if "notifyOnFailure" in d and not isinstance(d["notifyOnFailure"], bool):
        issues.append(_issue("invalid_field", "notifyOnFailure", "notifyOnFailure must be true or false"))

    # When it runs: one of schedule, interval, onEvent, or none
    whens = [k for k in ("schedule", "interval", "onEvent") if k in d]
    if len(whens) > 1:
        issues.append(_issue("invalid_field", whens[1], f"set only one of schedule, interval and on_event (not {' and '.join(whens)})"))
    if "timeZone" in d and "schedule" not in d:
        issues.append(_issue("invalid_field", "timeZone", "time_zone goes with schedule"))
    if "schedule" in d:
        if not isinstance(d["schedule"], str):
            issues.append(_issue("invalid_field", "schedule", "schedule must be a cron expression"))
        else:
            problem = cron_problem(d["schedule"])
            if problem:
                issues.append(_issue("invalid_field", "schedule", f"schedule must be a valid cron expression ({problem})"))
    if "timeZone" in d and not (isinstance(d["timeZone"], str) and is_valid_time_zone(d["timeZone"])):
        issues.append(_issue("invalid_field", "timeZone", "time_zone must be an IANA time zone such as Europe/Bucharest"))
    if "interval" in d:
        ms = parse_interval_ms(d["interval"])
        if ms is None:
            issues.append(_issue("invalid_field", "interval", f"interval must be {_DURATION_HELP}"))
        elif ms < MIN_INTERVAL_MS:
            issues.append(_issue("invalid_field", "interval", "interval must be at least 10s"))
    if "onEvent" in d and not (isinstance(d["onEvent"], str) and len(d["onEvent"]) <= 100 and _EVENT.match(d["onEvent"])):
        issues.append(_issue("invalid_field", "onEvent", "on_event must be an event type such as job:failed, or a namespace such as user:*"))
    if "filter" in d:
        if "onEvent" not in d:
            issues.append(_issue("invalid_field", "filter", "filter goes with on_event"))
        elif not isinstance(d["filter"], str):
            issues.append(_issue("invalid_field", "filter", "filter must be an expression"))
        elif flows is None:
            if not defer_flows:
                issues.append(_issue("flows_required", "filter", "a filter needs the flows plugin (it evaluates the expression)"))
        else:
            problem = flows.check_expression(d["filter"])
            if problem:
                issues.append(_issue("invalid_expression", "filter", f"filter: {problem}"))

    # permissions
    permissions: list[str] = []
    if "permissions" in d:
        p = d["permissions"]
        if not isinstance(p, list) or any(not isinstance(x, str) or not _PERMISSION.match(x) for x in p):
            issues.append(_issue("invalid_field", "permissions", "permissions must be a list of permission names"))
        else:
            permissions = p

    def needs(permission: str, why: str) -> None:
        if permission not in permissions:
            issues.append(_issue("missing_field", "permissions", f"{why} needs {permission} in permissions"))

    # params
    for p in validate_parameters(d.get("params"), "params", absent="params" not in d):
        issues.append(_issue(p["code"], p["field"], p["message"]))
    if isinstance(d.get("params"), list) and ("schedule" in d or "interval" in d or "onEvent" in d):
        for i, p in enumerate(d["params"]):
            if _is_object(p) and p.get("required") is True and p.get("default") is None:
                issues.append(_issue("invalid_field", f"params.{i}.required", f"{p.get('name')} is required and has no default, but a scheduled, interval or event run has no one to ask: give it a default"))

    # run
    run = d.get("run")
    if "run" not in d:
        issues.append(_issue("missing_field", "run", "run is required"))
    elif not _is_object(run):
        issues.append(_issue("invalid_field", "run", "run must be an object with a type"))
    else:
        _validate_run(run, issues, flows, defer_flows, needs)
        _check_templates(run, "run", _template_roots(d, flows), issues, flows, defer_flows)

    # retry, timeout, overlap, tags
    if "retry" in d:
        retry = d["retry"]
        if not _is_object(retry):
            issues.append(_issue("invalid_field", "retry", "retry must be an object { times, delay, strategy }"))
        else:
            for key in retry:
                if key not in ("times", "delay", "strategy"):
                    issues.append(_issue("invalid_field", f"retry.{key}", f"retry.{key} is not a setting of retry"))
            times = retry.get("times")
            if "times" in retry and not (isinstance(times, (int, float)) and not isinstance(times, bool) and float(times).is_integer() and 0 <= times <= 10):
                issues.append(_issue("invalid_field", "retry.times", "retry.times must be a whole number from 0 to 10"))
            if "delay" in retry and parse_interval_ms(retry["delay"]) is None:
                issues.append(_issue("invalid_field", "retry.delay", f"retry.delay must be {_DURATION_HELP}"))
            if "strategy" in retry and str(retry["strategy"]) not in ("fixed", "linear", "exponential"):
                issues.append(_issue("invalid_field", "retry.strategy", "retry.strategy must be fixed, linear or exponential"))
    if "timeout" in d:
        ms = parse_interval_ms(d["timeout"])
        if ms is None:
            issues.append(_issue("invalid_field", "timeout", f"timeout must be {_DURATION_HELP}"))
        elif ms > MAX_TIMEOUT_MS:
            issues.append(_issue("invalid_field", "timeout", "timeout is at most 24h"))
    if "overlap" in d and str(d["overlap"]) not in ("skip", "queue", "cancel"):
        issues.append(_issue("invalid_field", "overlap", "overlap must be skip, queue or cancel"))
    if "tags" in d:
        try:
            normalize_job_tags(d["tags"])
        except Exception as err:  # noqa: BLE001
            issues.append(_issue("invalid_field", "tags", str(err)))
    return issues


def _validate_run(run: dict[str, Any], issues: list[dict[str, Any]], flows: Any, defer_flows: bool, needs: Callable[[str, str], None]) -> None:
    run_type = run.get("type")
    if not isinstance(run_type, str) or run_type == "":
        issues.append(_issue("missing_field", "run.type", "run.type is required (command, http, flow or a step type)"))
        return
    keys = run_keys(run_type)
    for key in run:
        if key not in keys:
            issues.append(_issue("invalid_field", f"run.{key}", f"run.{key} is not a setting of a {run_type} job"))
    if run_type in BUILT_IN_KINDS:
        issues.extend(validate_run_kind(run, "run"))
        if run_type == "http":
            needs("http:request", "an HTTP job")
        if run_type == "flow":
            needs("flows:run", "a flow job")
            if flows is None and not defer_flows:
                issues.append(_issue("flows_required", "run.type", "a flow job needs the flows plugin"))
    elif "." in run_type:
        if flows is None:
            if not defer_flows:
                issues.append(_issue("flows_required", "run.type", f"{run_type} is a step of the flows plugin, which is not installed"))
            return
        kind = flows.step_kind(run_type)
        if kind is None or re.match(r"(trigger|control)\.", run_type) or run_type in ("action.command", "action.http"):
            issues.append(_issue("invalid_field", "run.type", f"{run_type} is not a step type a job may run"))
        elif not kind["available"]:
            issues.append(_issue("invalid_field", "run.type", f"the step type {run_type} is not available"))
        elif not is_action_kind(run_type, kind["ports"]):
            issues.append(_issue("invalid_field", "run.type", f"{run_type} branches on its ports: a job runs only actions (the port out, and error)"))
        else:
            for permission in kind.get("requiredPermissions") or []:
                needs(permission, run_type)
            with_ = run.get("with")
            if "with" in run and not _is_object(with_):
                issues.append(_issue("invalid_field", "run.with", "run.with must be an object"))
            else:
                for p in flows.check_step_config(run_type, with_ or {}):
                    issues.append(_issue("invalid_field", f"run.with{'.' + p['field'] if p.get('field') else ''}", p["message"]))
    else:
        issues.append(_issue("invalid_field", "run.type", f"{run_type} is not a kind of job (command, http, flow or a step type such as messaging.send)"))


def _template_roots(d: dict[str, Any], flows: Any) -> list[str]:
    """The names a template of this job may read: ``secrets`` only when the flows plugin is there, ``event`` only for an ``on_event`` job."""
    return ["params", "job", "run", *(["event"] if "onEvent" in d else []), *(["secrets"] if flows is not None and kind_of(d) in SECRET_KINDS else [])]


#: The kinds of job whose templates may read ``secrets`` (contract section 22.2): the two that send a value out of the process.
SECRET_KINDS = ("command", "http")


def _check_templates(value: Any, field: str, allowed: list[str], issues: list[dict[str, Any]], flows: Any, defer_flows: bool) -> None:
    """Checks every text below ``run`` as a template (it parses, reads only the allowed names); keys are not templates."""
    if isinstance(value, str):
        if "{{" not in value:
            return
        error = check_template(value)
        if error is not None:
            issues.append(_issue("invalid_expression", field, f"{field}: {error.message} (position {error.position})"))
            return
        roots: set[str] = set()
        for text_, node in parse_template(value)[0]:
            if node is not None:
                expression_roots(node, roots)
                if reads_secrets(node) and not is_bare_secret_reference(node):
                    issues.append(_issue("secret_expression", field, f"{field}: {SECRET_EXPRESSION_MESSAGE}"))
        for root in roots:
            if root in allowed:
                continue
            if root == "secrets" and flows is not None:
                issues.append(_issue("secret_not_allowed", field, f"{field}: only a command or an HTTP job can read secrets"))
            elif root == "secrets" and flows is None:
                if not defer_flows:
                    issues.append(_issue("flows_required", field, f"{field}: secrets need the flows plugin"))
            else:
                issues.append(_issue("invalid_expression", field, f"{field}: {root} is not available here (use {', '.join(allowed)})"))
    elif isinstance(value, list):
        for i, item in enumerate(value):
            _check_templates(item, f"{field}.{i}", allowed, issues, flows, defer_flows)
    elif _is_object(value):
        for key, item in value.items():
            _check_templates(item, f"{field}.{key}", allowed, issues, flows, defer_flows)
