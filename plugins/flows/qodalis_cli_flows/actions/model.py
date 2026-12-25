"""A custom action: a stored definition that becomes the step type ``custom.<name>`` (contract section 7a).  Definitions are plain dicts with the camelCase
keys of the API: ``name, title?, description?, icon?, group?, inputs? (the shared parameter list), run {type: command|http|flow, ...}, output?``."""

from __future__ import annotations

import re
from typing import Any

from qodalis_cli_server_abstractions.definitions import MAX_PARAMETERS, PARAMETER_NAME_PATTERN, canonicalize_parameters, parameters_to_schema, validate_parameters, validate_run_kind
from qodalis_cli_server_abstractions.expressions import (
    SECRET_EXPRESSION_MESSAGE, check_expression, check_template, expression_roots, is_bare_secret_reference, parse_expression, parse_template, reads_secrets)

__all__ = ["ACTION_NAME_PATTERN", "ACTION_PREFIX", "DEFAULT_ACTION_GROUP", "INPUT_NAME_PATTERN", "MAX_ACTION_INPUTS", "RUN_KINDS", "canonicalize_action", "config_schema_of", "required_permissions_of",
           "type_of_action", "validate_action"]

ACTION_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
INPUT_NAME_PATTERN = PARAMETER_NAME_PATTERN
MAX_ACTION_INPUTS = MAX_PARAMETERS
DEFAULT_ACTION_GROUP = "Custom"
ACTION_PREFIX = "custom."
RUN_KINDS = ("command", "http", "flow")
MAX_ACTION_PERMISSIONS = 50
_PERMISSION_PATTERN = re.compile(r"^(\*|[a-z][a-z0-9_.-]*(:([a-z0-9_.-]+|\*))*)\Z", re.IGNORECASE)

Issue = dict[str, Any]
RUN_ROOTS = ["input", "secrets", "run", "flow"]
OUTPUT_ROOTS = ["input", "result"]


def _issue(code: str, field: str, message: str) -> Issue:
    return {"code": code, "field": field, "message": message, "severity": "error"}


def _text(value: Any, maximum: int) -> bool:
    return isinstance(value, str) and len(value) <= maximum


def type_of_action(name: str) -> str:
    return f"{ACTION_PREFIX}{name}"


def canonicalize_action(definition: dict[str, Any]) -> dict[str, Any]:
    """The canonical form: empty members dropped, ``group`` and ``inputs`` left as written (defaults are applied when the type is built)."""
    out: dict[str, Any] = {"name": definition["name"]}
    for key in ("title", "description", "icon", "group"):
        if isinstance(definition.get(key), str) and definition[key] != "":
            out[key] = definition[key]
    if isinstance(definition.get("inputs"), list) and definition["inputs"]:
        out["inputs"] = canonicalize_parameters(definition["inputs"])
    if isinstance(definition.get("permissions"), list) and definition["permissions"]:
        out["permissions"] = list(definition["permissions"])
    run = definition.get("run") or {}
    out["run"] = {k: v for k, v in run.items() if v is not None and v != "" and not (isinstance(v, list) and len(v) == 0)}
    output = definition.get("output")
    if (isinstance(output, str) and output.strip()) or isinstance(output, (dict, list)):
        out["output"] = output
    return out


def _check_templates(value: Any, field: str, allowed: list[str], issues: list[Issue]) -> None:
    """Every template of a value parses and reads only the allowed roots."""
    if isinstance(value, str):
        error = check_template(value)
        if error:
            issues.append(_issue("invalid_expression", field, f"{field}: {error.message} (position {error.position})"))
            return
        if "{{" not in value:
            return
        roots: set[str] = set()
        parts, _whole = parse_template(value)
        for _text_part, node in parts:
            if node is not None:
                expression_roots(node, roots)
                if reads_secrets(node) and not is_bare_secret_reference(node):
                    issues.append(_issue("secret_expression", field, f"{field}: {SECRET_EXPRESSION_MESSAGE}"))
        for root in sorted(roots):
            if root not in allowed:
                issues.append(_issue("invalid_expression", field, f"{field}: {root} is not available here (use {', '.join(allowed)})"))
    elif isinstance(value, list):
        for i, item in enumerate(value):
            _check_templates(item, f"{field}.{i}", allowed, issues)
    elif isinstance(value, dict):
        for key, item in value.items():
            _check_templates(item, f"{field}.{key}", allowed, issues)


def validate_action(definition: Any) -> list[Issue]:
    """The problems of a definition (empty when it is fine).  ``field`` is a dotted path (``inputs.0.name``, ``run.url``)."""
    issues: list[Issue] = []
    if not isinstance(definition, dict):
        return [_issue("invalid_field", "", "the definition must be an object")]
    d = definition
    if not isinstance(d.get("name"), str) or not ACTION_NAME_PATTERN.match(d["name"]):
        issues.append(_issue("invalid_field", "name", "name must match ^[a-z][a-z0-9_]{0,39}$"))
    if d.get("title") is not None and not _text(d["title"], 200):
        issues.append(_issue("invalid_field", "title", "title must be text of at most 200 characters"))
    if d.get("description") is not None and not _text(d["description"], 2000):
        issues.append(_issue("invalid_field", "description", "description must be text of at most 2000 characters"))
    if d.get("icon") is not None and not _text(d["icon"], 16):
        issues.append(_issue("invalid_field", "icon", "icon must be text of at most 16 characters"))
    group = d.get("group")
    if group is not None and (not _text(group, 60) or group == "" or re.match(r"^(trigger|control|action)$", group, re.I)):
        issues.append(_issue("invalid_field", "group", "group must be text of at most 60 characters, not trigger, control or action"))

    permissions = d.get("permissions")
    if permissions is not None:
        if not isinstance(permissions, list) or len(permissions) > MAX_ACTION_PERMISSIONS or any(not isinstance(p, str) or not _PERMISSION_PATTERN.match(p) for p in permissions):
            issues.append(_issue("invalid_field", "permissions", f"permissions must be a list of at most {MAX_ACTION_PERMISSIONS} permission names such as http:request or users:*"))

    def on_default(value: Any, at: str) -> list:
        found: list[Issue] = []
        _check_templates(value, at, RUN_ROOTS, found)
        return found

    issues.extend(validate_parameters(d.get("inputs"), "inputs", on_default))

    run = d.get("run")
    if not isinstance(run, dict):
        issues.append(_issue("missing_field", "run", "run is required: what the action does"))
    else:
        kind = str(run.get("type"))
        if kind not in RUN_KINDS:
            issues.append(_issue("invalid_field", "run.type", f"run.type must be one of {', '.join(RUN_KINDS)}"))
        else:
            issues.extend(validate_run_kind(run, "run"))
        _check_templates({k: v for k, v in run.items() if k != "type"}, "run", RUN_ROOTS, issues)
    output = d.get("output")
    if output is not None:
        if isinstance(output, str):
            if len(output) > 2000:
                issues.append(_issue("invalid_field", "output", "output must be an expression of at most 2000 characters"))
            elif output.strip():
                error = check_expression(output)
                if error:
                    issues.append(_issue("invalid_expression", "output", f"output: {error.message} (position {error.position})"))
                else:
                    roots: set[str] = set()
                    expression_roots(parse_expression(output), roots)
                    for root in sorted(roots):
                        if root not in OUTPUT_ROOTS:
                            issues.append(_issue("invalid_expression", "output", f"output: {root} is not available here (use {', '.join(OUTPUT_ROOTS)})"))
        elif isinstance(output, (dict, list)):
            _check_templates(output, "output", OUTPUT_ROOTS, issues)
        else:
            issues.append(_issue("invalid_field", "output", "output must be an expression, or an object or list of templates"))
    return issues


def required_permissions_of(definition: dict[str, Any]) -> list[str]:
    """The permissions a flow using the action's step must grant."""
    kind = definition["run"].get("type")
    return ["http:request"] if kind == "http" else ["flows:run"] if kind == "flow" else []


def config_schema_of(definition: dict[str, Any]) -> dict[str, Any]:
    """The settings form of the step: one property per input."""
    return parameters_to_schema(definition.get("inputs"))
