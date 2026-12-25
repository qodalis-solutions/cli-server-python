"""The three kinds of "what to run" a runtime job and a custom action share: ``command``, ``http`` and ``flow``.  One check of their fields, so a
job and an action accept exactly the same ``run``.  Texts may be templates (``{{ ... }}``): a URL or method with a template is checked after it is
rendered, not here."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

__all__ = ["MAX_RUN_COMMANDS", "RUN_HTTP_METHODS", "RUN_KIND_TYPES", "validate_run_kind"]

RUN_KIND_TYPES = ("command", "http", "flow")
RUN_HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD")
MAX_RUN_COMMANDS = 50
_STATUS = re.compile(r"([1-5]xx|[1-5][0-9]{2})\Z", re.IGNORECASE)


def _issue(code: str, field: str, message: str) -> dict:
    return {"code": code, "field": field, "message": message, "severity": "error"}


def _http_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return parts.scheme.lower() in ("http", "https") and bool(parts.netloc) and bool(parts.hostname)
    except ValueError:
        return False


def _status_ok(s: Any) -> bool:
    if isinstance(s, bool):
        return False
    if isinstance(s, (int, float)):
        return float(s).is_integer() and 100 <= s <= 599
    return isinstance(s, str) and bool(_STATUS.match(s))


def validate_run_kind(run: dict[str, Any], field: str = "run") -> list[dict]:
    """The problems of the fields of a ``command``, ``http`` or ``flow`` run (``run.type`` itself is the caller's to check).  ``field`` prefixes the paths."""
    out: list[dict] = []

    def at(key: str) -> str:
        return f"{field}.{key}"

    kind = run.get("type")
    if kind == "command":
        commands = run.get("commands")
        if not isinstance(commands, list) or not commands:
            out.append(_issue("missing_field", at("commands"), "run.commands needs at least one command"))
        elif len(commands) > MAX_RUN_COMMANDS or any(not isinstance(c, str) or c.strip() == "" or len(c) > 4000 for c in commands):
            out.append(_issue("invalid_field", at("commands"), f"run.commands must be a list of at most {MAX_RUN_COMMANDS} command lines"))
        if "continueOnError" in run and not isinstance(run["continueOnError"], bool):
            out.append(_issue("invalid_field", at("continueOnError"), "run.continue_on_error must be true or false"))
    elif kind == "http":
        url = run.get("url")
        if not isinstance(url, str) or url.strip() == "":
            out.append(_issue("missing_field", at("url"), "run.url is required"))
        elif "{{" not in url and not _http_url(url):
            out.append(_issue("invalid_field", at("url"), "run.url must be an http or https URL"))
        if "method" in run:
            m = run["method"]
            if not (isinstance(m, str) and ("{{" in m or m.upper() in RUN_HTTP_METHODS)):
                out.append(_issue("invalid_field", at("method"), f"run.method must be {', '.join(RUN_HTTP_METHODS)}"))
        if "headers" in run:
            h = run["headers"]
            if not (isinstance(h, dict) and all(isinstance(v, str) for v in h.values())):
                out.append(_issue("invalid_field", at("headers"), "run.headers must be an object of text values"))
        if "expectStatus" in run:
            e = run["expectStatus"]
            if not (isinstance(e, list) and all(_status_ok(s) for s in e)):
                out.append(_issue("invalid_field", at("expectStatus"), "run.expect_status must be a list of statuses such as 200 or 2xx"))
    elif kind == "flow":
        flow = run.get("flow")
        if not isinstance(flow, str) or flow.strip() == "":
            out.append(_issue("missing_field", at("flow"), "run.flow is required (the name of a flow)"))
        if "input" in run and not isinstance(run["input"], dict):
            out.append(_issue("invalid_field", at("input"), "run.input must be an object"))
        if "wait" in run and not isinstance(run["wait"], bool):
            out.append(_issue("invalid_field", at("wait"), "run.wait must be true or false"))
    return out
