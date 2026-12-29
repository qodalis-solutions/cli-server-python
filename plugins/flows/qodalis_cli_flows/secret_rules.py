"""The rules of contract section 22.2 on the settings of a step: an expression that reads ``secrets`` is a bare reference (``secret_expression`` otherwise), and
only a step type that sends a value out of the process may read it at all (``secret_not_allowed``); a webhook's ``secret`` is exactly ``{{ secrets.NAME }}``."""

from __future__ import annotations

from typing import Any, Optional

from qodalis_cli_server_abstractions.expressions import SECRET_EXPRESSION_MESSAGE, is_bare_secret_reference, parse_expression, parse_template, reads_secrets, secret_name_read

__all__ = ["secret_issues", "secret_names_of", "webhook_secret_issue"]

Schema = Optional[dict[str, Any]]


def _expressions_of(value: str, schema: Schema) -> list[Any]:
    """The expressions of a string setting: the whole text for a ``format: expression`` field, else one per ``{{ }}``.  Unparseable text has none (another
    check reports it)."""
    if schema and schema.get("verbatim") is True:
        return []
    try:
        if schema and schema.get("format") == "expression":
            return [] if value.strip() == "" else [parse_expression(value)]
        parts, _whole = parse_template(value)
        return [node for _text, node in parts if node is not None]
    except Exception:  # noqa: BLE001
        return []


def _issue(code: str, field: str, message: str) -> dict[str, Any]:
    return {"code": code, "field": field, "message": message, "severity": "error"}


def secret_issues(schema: Schema, config: Any, allowed: bool, skip: Optional[str] = None) -> list[dict[str, Any]]:
    """``skip`` names a top-level setting left out (a webhook's ``secret``, which has its own rule)."""
    out: list[dict[str, Any]] = []

    def walk(value: Any, at: Schema, path: str) -> None:
        if isinstance(value, str):
            for node in _expressions_of(value, at):
                if not reads_secrets(node):
                    continue
                if not is_bare_secret_reference(node):
                    out.append(_issue("secret_expression", path, f"{path}: {SECRET_EXPRESSION_MESSAGE}"))
                elif not allowed:
                    out.append(_issue("secret_not_allowed", path, f"{path}: this step cannot read secrets; only steps that send a value out (HTTP, command, message, database query, custom action) can"))
        elif isinstance(value, list):
            items = at.get("items") if isinstance(at, dict) and isinstance(at.get("items"), dict) else None
            for i, item in enumerate(value):
                walk(item, items, f"{path}.{i}" if path else str(i))
        elif isinstance(value, dict):
            properties = at.get("properties") if isinstance(at, dict) and isinstance(at.get("properties"), dict) else {}
            for key in value:
                if skip is not None and path == "" and key == skip:
                    continue
                walk(value[key], properties.get(key), f"{path}.{key}" if path else key)

    walk(config, schema, "")
    return out


def secret_names_of(schema: Schema, config: Any) -> list[str]:
    """The names of the secrets the settings of a step read (``secrets.NAME``, ``secrets["NAME"]``, one field of it), in order of appearance, without repeats."""
    names: dict[str, None] = {}

    def walk(value: Any, at: Schema) -> None:
        if isinstance(value, str):
            for node in _expressions_of(value, at):
                name = secret_name_read(node) if reads_secrets(node) else None
                if name is not None:
                    names[name] = None
        elif isinstance(value, list):
            items = at.get("items") if isinstance(at, dict) and isinstance(at.get("items"), dict) else None
            for item in value:
                walk(item, items)
        elif isinstance(value, dict):
            properties = at.get("properties") if isinstance(at, dict) and isinstance(at.get("properties"), dict) else {}
            for key in value:
                walk(value[key], properties.get(key))

    walk(config, schema)
    return list(names)


def webhook_secret_issue(secret: Any) -> Optional[dict[str, Any]]:
    """A webhook's ``secret``: empty, or exactly one ``{{ secrets.NAME }}`` (``secret_literal`` otherwise)."""
    # Anything but text is already ``invalid_field`` (the settings schema)
    if not isinstance(secret, str) or secret == "":
        return None
    try:
        parts, _whole = parse_template(secret)
        if len(parts) == 1 and parts[0][1] is not None:
            node = parts[0][1]
            if node[0] == "postfix" and node[2][0][0] == "member" and is_bare_secret_reference(node):
                return None
    except Exception:  # noqa: BLE001
        pass
    return _issue("secret_literal", "secret", "secret must be a reference to a server secret, exactly {{ secrets.NAME }}, never the secret itself")
