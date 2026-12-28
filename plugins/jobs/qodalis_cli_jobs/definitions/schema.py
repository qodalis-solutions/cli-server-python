"""The JSON Schema of a job document and the kinds a job may run on this server (``GET /schema``)."""

from __future__ import annotations

from typing import Any, Optional

from qodalis_cli_server_abstractions.definitions.definition_yaml import camel_to_snake

from .model import is_action_kind

__all__ = ["job_kinds", "job_yaml_schema"]

_COMMAND_KIND: dict[str, Any] = {
    "type": "command", "title": "Command", "available": True, "requiredPermissions": [],
    "configSchema": {"type": "object", "required": ["commands"], "properties": {
        "commands": {"type": "array", "items": {"type": "string", "format": "command"}, "title": "Commands", "description": "Command lines, run one after the other"},
        "continueOnError": {"type": "boolean", "title": "Continue when a command fails"}}},
}
_HTTP_KIND: dict[str, Any] = {
    "type": "http", "title": "HTTP request", "available": True, "requiredPermissions": ["http:request"],
    "configSchema": {"type": "object", "required": ["url"], "properties": {
        "method": {"type": "string", "enum": ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"], "default": "GET", "title": "Method"},
        "url": {"type": "string", "title": "URL"},
        "headers": {"type": "object", "additionalProperties": {"type": "string"}, "title": "Headers"},
        "body": {"type": "string", "format": "multiline", "title": "Body"},
        "expectStatus": {"type": "array", "items": {"type": "string"}, "title": "Expected status", "description": "Statuses or classes such as 200 or 2xx (default 2xx)"}}},
}
_FLOW_KIND: dict[str, Any] = {
    "type": "flow", "title": "Flow", "available": False, "requiredPermissions": ["flows:run"],
    "configSchema": {"type": "object", "required": ["flow"], "properties": {
        "flow": {"type": "string", "title": "Flow", "description": "The name of a flow"},
        "input": {"type": "object", "title": "Input"},
        "wait": {"type": "boolean", "default": True, "title": "Wait for the run to end"}}},
}


def job_kinds(flows_installed: bool, steps: Optional[list[dict[str, Any]]] = None) -> list[dict[str, Any]]:
    """command, http, flow (``available`` only with the flows plugin) and, with it, every available step type of its registry that is an action: the port
    ``out`` (and ``error``), never a trigger or control step, and not ``action.command`` or ``action.http`` (they are the kinds ``command`` and ``http``)."""
    # The two kinds that send a value out of the process read ``secrets`` once the flows plugin is there
    secrets = {"secrets": True} if flows_installed else {}
    kinds = [{**_COMMAND_KIND, **secrets}, {**_HTTP_KIND, **secrets}, {**_FLOW_KIND, "available": flows_installed}]
    if flows_installed:
        for step in steps or []:
            if not step.get("available") or not is_action_kind(step["type"], step.get("ports") or []):
                continue
            kinds.append({"type": step["type"], "title": step["title"], "group": step.get("group"), "requiredPermissions": list(step.get("requiredPermissions") or []),
                          "configSchema": step["configSchema"], "available": True,
                          **({"secrets": True} if step.get("secrets") else {})})
    return kinds


def _snake_props(schema: dict[str, Any]) -> dict[str, Any]:
    return {camel_to_snake(k): v for k, v in (schema.get("properties") or {}).items()}


def job_yaml_schema(kinds: list[dict[str, Any]]) -> dict[str, Any]:
    """The JSON Schema (draft 2020-12) of one job document as YAML (snake_case keys): one ``run`` shape per kind."""
    runs = []
    for k in kinds:
        if not k["available"]:
            continue
        built_in = k["type"] in ("command", "http", "flow")
        required = [camel_to_snake(r) for r in k["configSchema"].get("required") or []]
        if built_in:
            properties = {"type": {"const": k["type"]}, **_snake_props(k["configSchema"])}
        else:
            with_schema: dict[str, Any] = {"type": "object", "properties": k["configSchema"].get("properties") or {}}
            if required:
                with_schema["required"] = list(k["configSchema"].get("required") or [])
            with_schema["additionalProperties"] = False
            properties = {"type": {"const": k["type"]}, "with": with_schema}
        runs.append({"title": k["title"], "type": "object", "properties": properties, "required": ["type", *(required if built_in else [])], "additionalProperties": False})
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "Qodalis job",
        "description": "A job defined at runtime: when it runs, what it runs and as whom",
        "type": "object",
        "required": ["name", "run"],
        "additionalProperties": False,
        "properties": {
            "name": {"type": "string", "pattern": "^[a-z][a-z0-9-]{0,59}$", "description": "Unique among runtime jobs"},
            "title": {"type": "string", "maxLength": 200},
            "description": {"type": "string", "maxLength": 2000},
            "enabled": {"type": "boolean", "default": True},
            "schedule": {"type": "string", "format": "cron", "description": "A 5-field cron expression"},
            "time_zone": {"type": "string", "description": "An IANA time zone, with schedule"},
            "interval": {"type": "string", "description": "A duration of at least 10s, such as 15m"},
            "on_event": {"type": "string", "description": "An event type, or a namespace such as user:*"},
            "filter": {"type": "string", "format": "expression", "description": "An expression over the event; needs the flows plugin"},
            "permissions": {"type": "array", "items": {"type": "string"}, "description": "What the job may do: it runs as job:<name>"},
            "params": {
                "type": "array", "maxItems": 30,
                "description": "What a trigger or test may give the job; every text of run is a template that reads them as params.<name>",
                "items": {"type": "object", "required": ["name", "type"], "additionalProperties": False, "properties": {
                    "name": {"type": "string", "pattern": "^[a-z][a-zA-Z0-9_]{0,39}$"}, "title": {"type": "string"}, "description": {"type": "string"},
                    "type": {"type": "string", "enum": ["string", "text", "number", "boolean", "select", "json"]}, "required": {"type": "boolean"}, "default": {},
                    "options": {"type": "array", "items": {"type": "string"}}}},
            },
            "run": {"oneOf": runs},
            "retry": {"type": "object", "additionalProperties": False, "properties": {
                "times": {"type": "integer", "minimum": 0, "maximum": 10}, "delay": {"type": "string"}, "strategy": {"type": "string", "enum": ["fixed", "linear", "exponential"]}}},
            "timeout": {"type": "string", "default": "5m", "description": "At most 24h"},
            "overlap": {"type": "string", "enum": ["skip", "queue", "cancel"], "default": "skip"},
            "notify_on_failure": {"type": "boolean", "default": False},
            "group": {"type": "string", "maxLength": 64},
            "tags": {"type": "array", "items": {"type": "string"}},
        },
    }
