"""Names of the YAML format (contract section 8): short and full step types, snake_case and camelCase keys, the reserved step keys."""

from __future__ import annotations

import re

#: The built-in step types by their short name.
SHORT_STEP_TYPES = {
    "set": "control.set", "if": "control.if", "switch": "control.switch", "wait": "control.wait", "command": "action.command", "http": "action.http",
    "publish_event": "action.publishEvent", "notify": "action.notify", "end": "control.end", "fail": "control.fail",
}
SHORT_TRIGGER_TYPES = {"manual": "trigger.manual", "event": "trigger.event", "schedule": "trigger.schedule"}
_FULL_TO_SHORT = {full: short for short, full in [*SHORT_STEP_TYPES.items(), *SHORT_TRIGGER_TYPES.items()]}

#: The keys of a step that are not settings.
STEP_RESERVED_KEYS = ["id", "name", "type", "with", "next", "then", "else", "cases", "default", "retry", "timeout", "on_error"]
#: The keys of a document, in the order they are written.
DOCUMENT_KEYS = ["name", "title", "description", "enabled", "permissions", "variables", "limits", "trigger", "steps", "layout"]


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


def camel_to_snake(name: str) -> str:
    """``expectStatus`` -> ``expect_status``."""
    return re.sub(r"[A-Z]", lambda m: "_" + m.group(0).lower(), name)


def snake_to_camel(name: str) -> str:
    """``expect_status`` -> ``expectStatus``."""
    return re.sub(r"_([a-z0-9])", lambda m: m.group(1).upper(), name)


def wiring_keys(full: str) -> list[str]:
    """The wiring keys of a step type (``next`` unless the type has its own ports)."""
    if full in ("control.end", "control.fail"):
        return []
    if full == "control.if":
        return ["then", "else", "on_error"]
    if full == "control.switch":
        return ["cases", "default", "on_error"]
    return ["next", "on_error"]
