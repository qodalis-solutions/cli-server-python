"""Names of the YAML format (contract section 8): short and full step types, snake_case and camelCase keys, the reserved step keys."""

from __future__ import annotations

import re
from typing import Any, Optional, Sequence

from qodalis_server_abstractions.definitions.definition_yaml import camel_to_snake, snake_to_camel  # noqa: F401

#: The built-in step types by their short name.
SHORT_STEP_TYPES = {
    "set": "control.set", "if": "control.if", "switch": "control.switch", "wait": "control.wait", "command": "action.command", "http": "action.http",
    "invalidate_cache": "cache.invalidate",
    "publish_event": "action.publishEvent", "notify": "action.notify", "end": "control.end", "fail": "control.fail",
    "task": "human.task", "log": "action.log", "check": "control.assert", "run_flow": "control.subflow", "loop": "control.loop", "wait_for_event": "control.waitForEvent",
}
SHORT_TRIGGER_TYPES = {"manual": "trigger.manual", "event": "trigger.event", "schedule": "trigger.schedule", "webhook": "trigger.webhook"}
_FULL_TO_SHORT = {full: short for short, full in [*SHORT_STEP_TYPES.items(), *SHORT_TRIGGER_TYPES.items()]}

#: The keys of a step that are not settings.
STEP_RESERVED_KEYS = ["id", "name", "lane", "type", "with", "next", "then", "else", "cases", "default", "retry", "timeout", "on_error"]
#: The keys of a document, in the order they are written.
DOCUMENT_KEYS = ["name", "title", "description", "enabled", "permissions", "runners", "scope", "variables", "limits", "trigger", "steps", "layout"]


def full_type_name(written: str, trigger: bool = False) -> str:
    """The type a written ``type`` value names: a short built-in name becomes the full one; anything else is taken as written."""
    table = SHORT_TRIGGER_TYPES if trigger else SHORT_STEP_TYPES
    return table.get(written, written)


def short_type_name(full: str) -> str:
    """What the writer writes for a type: the short name of a built-in one, else the full name."""
    return _FULL_TO_SHORT.get(full, full)


def is_built_in_type(full: str) -> bool:
    """True for the types whose settings are written on the step itself (the built-in ones)."""
    return full in _FULL_TO_SHORT


#: Steps whose ports are not the usual ``out``: the key that wires the primary port (the one that defaults to the following step in the list) and the keys
#: of the other ports (each written always, ``end`` when unwired).
PORT_KEYS = {
    "control.loop": {"primary": {"key": "done", "port": "done"}, "others": [{"key": "each", "port": "each"}]},
    "control.waitForEvent": {"primary": {"key": "next", "port": "out"}, "others": [{"key": "on_timeout", "port": "timeout"}]},
}


def port_keys_of(full: str, ports: Optional[Sequence[str]] = None) -> Optional[dict[str, Any]]:
    """The port keys of a step type: the built-in ones in :data:`PORT_KEYS`; for a type a plugin added that has ports besides ``out`` (and ``error``),
    the primary port is ``next`` and every other port is the key ``on_<port>`` (``tasks.wait``: ``on_timeout``, ``on_deleted``)."""
    if full in PORT_KEYS:
        return PORT_KEYS[full]
    if is_built_in_type(full) or not ports or "out" not in ports:
        return None
    others = [{"key": f"on_{camel_to_snake(p)}", "port": p} for p in ports if p not in ("out", "error")]
    return {"primary": {"key": "next", "port": "out"}, "others": others} if others else None


def wiring_keys(full: str, ports: Optional[Sequence[str]] = None) -> list[str]:
    """The wiring keys of a step type (``next`` unless the type has its own ports)."""
    # A task's wiring keys are its outcomes and ``timeout``, read from its settings
    if full == "human.task":
        return ["on_error"]
    if full in ("control.end", "control.fail"):
        return []
    if full == "control.if":
        return ["then", "else", "on_error"]
    keys = port_keys_of(full, ports)
    if keys:
        return [keys["primary"]["key"], *[o["key"] for o in keys["others"]], "on_error"]
    if full == "control.switch":
        return ["cases", "default", "on_error"]
    return ["next", "on_error"]
